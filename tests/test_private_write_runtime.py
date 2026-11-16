"""쓰기 런타임은 활성화 파일 하나와 디스크에서 확인되는 조건만 본다 (2026-11-12).

이전에는 기동할 때마다 dry-run cutover를 다시 돌려 번들 지문을 재계산했다. 지문에 고정
백업 manifest 해시와 코드 상수가 들어가 있어서, 백업 스냅샷 하나를 지우거나 Paper
정책표를 고치면 번들을 재발급해야 서비스가 떴다. 여기서는 **운영 중인 v3 번들 모양
그대로** 재발급 없이 실리는지, 그리고 남긴 검사가 실제로 잠그는지를 본다.
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

import paper_db
from private_data_api import _create_runtime_app, create_app, load_runtime_bundle_or_lock
from private_write_readiness import PrivateWriteReadinessError
from private_write_runtime import (
    BUNDLE_FILENAME,
    BUNDLE_PATH_ENV,
    PrivateWriteRuntimeError,
    load_private_write_runtime_bundle,
)
from telegram_write_identity import build_watchlist_write_identity


TOKEN = "private-runtime-test-token-32-characters-minimum"
TOKEN_ENV = "AI_AGENT_PRIVATE_API_TOKEN"


def _legacy_v3_payload(tmp_path):
    """2026-08-27에 발급돼 운영 중인 번들과 **같은 키 구성**.

    bundle_id는 어떤 지문과도 맞지 않고 backup_manifest는 지워진 스냅샷을 가리킨다 —
    예전 런타임이라면 `invalid_backup_location`/`bundle_fingerprint_mismatch`로 거부했다.
    """
    return {
        "version": 3,
        "enabled": True,
        "bundle_id": "0" * 64,
        "api_writer_enabled": True,
        "client_writes_enabled": True,
        "consumer_executor_enabled": True,
        "writer_owner": "private-data-api",
        "current_writer_owner": "telegram-direct",
        "backup_manifest": str(tmp_path / "pruned-backups" / "20260827T000000" / "manifest.json"),
        "user_approval_required": True,
        "direct_db_fallback_disabled": True,
        "rollback_verified": True,
        "automatic_backup_restore": False,
        "schedule": {
            "enabled": True,
            "api_writer_enabled": True,
            "client_writes_enabled": True,
            "consumer_executor_enabled": True,
            "user_writer_owner": "private-data-api",
            "current_user_writer_owner": "telegram-schedule-direct",
            "notifier_enabled": True,
            "notifier_writer_owner": "telegram-schedule-notifier",
            "notifier_operations": ["schedule.mark_notified"],
            "notifier_uses_same_database": True,
            "telegram_direct_user_mutations_disabled": True,
            "notifier_user_mutations_disabled": True,
        },
        "paper": {
            "enabled": True,
            "api_writer_enabled": True,
            "client_writes_enabled": True,
            "consumer_executor_enabled": True,
            "writer_owner": "private-data-api",
            "current_runtime_writer_owners": ["paper-ui"],
            "current_operator_cli_rollback_only": True,
            # 코드의 정책표와 **다르다**. 사본 대조가 없으므로 기동을 막지 않는다.
            "caller_policies": [
                {"caller": "paper-ui", "operations": ["paper.buy"], "approval_mode": "explicit-user"}
            ],
            "consumers_use_private_api": True,
            "consumers_use_same_database": True,
            "paper_ui_direct_writes_disabled": True,
            "telegram_direct_writes_disabled": True,
            "operator_cli_rollback_only": True,
        },
    }


class Runtime:
    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self.private_root = (tmp_path / "private").resolve()
        self.private_root.mkdir(mode=0o700)
        self.private_root.chmod(0o700)
        self.assistant = self.private_root / "assistant.db"
        self.paper = self.private_root / "paper.db"
        with closing(sqlite3.connect(self.assistant)) as con, con:
            con.execute(
                "CREATE TABLE watchlist (ticker TEXT PRIMARY KEY, name TEXT NOT NULL, "
                "source TEXT NOT NULL DEFAULT 'x', "
                "created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')))"
            )
            con.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, title TEXT)")
        paper_db.ensure_seed(db_path=self.paper, seed_capital=100_000_000)
        for path in self.private_root.iterdir():
            path.chmod(0o600)
        self.bundle = self.private_root / BUNDLE_FILENAME
        self.environ = {BUNDLE_PATH_ENV: str(self.bundle), TOKEN_ENV: TOKEN}

    def write(self, payload, *, raw=None):
        self.bundle.write_text(raw if raw is not None else json.dumps(payload), encoding="utf-8")
        self.bundle.chmod(0o600)
        return self

    def load(self, environ=None):
        return load_private_write_runtime_bundle(
            self.environ if environ is None else environ,
            database_path=self.assistant,
            paper_database_path=self.paper,
            private_root=self.private_root,
        )


@pytest.fixture
def runtime(tmp_path):
    return Runtime(tmp_path).write(_legacy_v3_payload(tmp_path))


def _mutation_routes(app):
    return {
        (route.path, method)
        for route in app.routes
        for method in (route.methods or set())
        if method in {"POST", "PUT", "PATCH", "DELETE"}
    }


def test_absent_bundle_key_is_default_disabled_without_reading_files(tmp_path):
    missing_root = tmp_path / "never-read"
    assert load_private_write_runtime_bundle(
        {},
        database_path=missing_root / "assistant.db",
        paper_database_path=missing_root / "paper.db",
        private_root=missing_root,
    ) is None
    assert not missing_root.exists()


def test_existing_v3_bundle_loads_unchanged_without_reissue(runtime):
    """지워진 백업 스냅샷·맞지 않는 bundle_id·낡은 정책표 사본이 있어도 실린다."""
    before = runtime.bundle.read_bytes()
    bundle = runtime.load()

    assert (bundle.version, bundle.schedule_writes_enabled, bundle.paper_writes_enabled) == (
        3, True, True,
    )
    assert runtime.bundle.read_bytes() == before
    assert not (runtime.tmp_path / "pruned-backups").exists()
    assert str(runtime.private_root) not in repr(bundle)

    app = _create_runtime_app(TOKEN, bundle)
    assert len(app.routes) == 28
    assert len(_mutation_routes(app)) == 15


def test_bundle_builds_matching_api_client_and_executor_stacks(runtime):
    api_bundle = runtime.load()
    consumer_bundle = runtime.load()  # 다른 프로세스가 같은 파일을 따로 읽는 상황

    client = consumer_bundle.build_client(token=TOKEN)
    executor = consumer_bundle.build_executor(client)
    schedule_executor = consumer_bundle.build_schedule_executor(client)
    paper_client = consumer_bundle.build_paper_client(token=TOKEN)
    paper_executor = consumer_bundle.build_paper_executor(paper_client)
    assert client.writes_enabled and executor.enabled and schedule_executor.enabled
    assert paper_client.paper_writes_enabled and paper_executor.enabled
    assert paper_client.writes_enabled is False  # Paper client는 공통 쓰기를 켜지 않는다

    create_app(
        TOKEN,
        watchlist_writer=api_bundle.build_api_writer(),
        enable_watchlist_writes=True,
        schedule_writer=api_bundle.build_schedule_api_writer(),
        enable_schedule_writes=True,
        paper_trade_writer=api_bundle.build_paper_api_writer(),
        enable_paper_trade_writes=True,
        write_activation_permit=api_bundle.activation_permit,
        paper_write_activation_permit=api_bundle.paper_activation_permit,
    )
    # assistant permit으로 Paper를 켤 수는 없다
    with pytest.raises(ValueError):
        create_app(
            TOKEN,
            paper_trade_writer=api_bundle.build_paper_api_writer(),
            enable_paper_trade_writes=True,
            paper_write_activation_permit=api_bundle.activation_permit,
        )


def test_loaded_bundle_drives_a_real_watchlist_write_end_to_end(runtime):
    from fastapi.testclient import TestClient
    from urllib.error import HTTPError
    import io

    bundle = runtime.load()
    http = TestClient(_create_runtime_app(TOKEN, bundle))

    class Response(io.BytesIO):
        def __init__(self, response):
            super().__init__(response.content)
            self.headers = response.headers

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def opener(request, timeout):
        response = http.request(
            request.get_method(),
            request.full_url.replace("http://127.0.0.1:8091", ""),
            headers=dict(request.header_items()),
            content=request.data,
        )
        if response.status_code >= 400:
            raise HTTPError(
                request.full_url, response.status_code, "error",
                response.headers, io.BytesIO(response.content),
            )
        return Response(response)

    client = bundle.build_client(token=TOKEN, opener=opener)
    result = bundle.build_executor(client).execute(
        action="add",
        ticker="005930",
        name="삼성전자",
        identity=build_watchlist_write_identity(
            update_id=1, chat_id=1, user_id=1, message_id=1, action="add"
        ),
        user_approved=True,
    )
    assert result.result["created"] is True
    with closing(sqlite3.connect(runtime.assistant)) as con:
        assert con.execute("SELECT ticker FROM watchlist").fetchall() == [("005930",)]


@pytest.mark.parametrize(
    "version,sections,expected",
    [
        (1, {}, (False, False)),
        (2, {"schedule": {"enabled": False}}, (False, False)),
        (2, {"schedule": {"enabled": True}}, (True, False)),
        (3, {"schedule": {"enabled": True}, "paper": {"enabled": False}}, (True, False)),
        (3, {"schedule": {"enabled": False}, "paper": {"enabled": True}}, (False, True)),
    ],
)
def test_minimal_bundle_enables_exactly_the_declared_domains(
    runtime, version, sections, expected
):
    bundle = runtime.write({"version": version, "enabled": True, **sections}).load()
    assert (bundle.schedule_writes_enabled, bundle.paper_writes_enabled) == expected
    app = _create_runtime_app(TOKEN, bundle)
    assert len(_mutation_routes(app)) == 5 * (1 + sum(expected))
    if not expected[0]:
        with pytest.raises(PrivateWriteRuntimeError, match="schedule_capability_disabled"):
            bundle.build_schedule_api_writer()
    if not expected[1]:
        with pytest.raises(PrivateWriteRuntimeError, match="paper_capability_disabled"):
            bundle.build_paper_api_writer()


def test_sections_of_a_newer_version_are_ignored_by_an_older_version(runtime):
    """v1 파일에 paper 구획을 끼워 넣어도 Paper가 켜지지 않는다."""
    bundle = runtime.write(
        {"version": 1, "enabled": True, "paper": {"enabled": True}}
    ).load()
    assert bundle.paper_writes_enabled is False


@pytest.mark.parametrize(
    "mutate,code",
    [
        (lambda p: p.update(enabled=False), "activation_disabled"),
        (lambda p: p.update(enabled="true"), "invalid_bundle_flags"),
        (lambda p: p.pop("enabled"), "invalid_bundle_flags"),
        (lambda p: p.update(version=4), "unsupported_bundle_version"),
        (lambda p: p.update(version=True), "unsupported_bundle_version"),
        (lambda p: p.update(version="3"), "unsupported_bundle_version"),
        (lambda p: p.pop("schedule"), "invalid_schedule_bundle_schema"),
        (lambda p: p["schedule"].update(enabled=1), "invalid_schedule_bundle_schema"),
        (lambda p: p.update(paper=[]), "invalid_paper_bundle_schema"),
        (lambda p: p["paper"].pop("enabled"), "invalid_paper_bundle_schema"),
    ],
)
def test_malformed_activation_flag_locks_instead_of_guessing(runtime, tmp_path, mutate, code):
    payload = _legacy_v3_payload(tmp_path)
    mutate(payload)
    with pytest.raises(PrivateWriteRuntimeError) as exc:
        runtime.write(payload).load()
    assert exc.value.code == code


def test_disabled_flag_is_a_lock_not_the_legacy_direct_write_mode(runtime, tmp_path):
    """None을 돌려주면 소비자가 예전 직접 DB 쓰기 경로로 내려간다."""
    payload = {**_legacy_v3_payload(tmp_path), "enabled": False}
    with pytest.raises(PrivateWriteRuntimeError, match="activation_disabled"):
        runtime.write(payload).load()


@pytest.mark.parametrize(
    "raw,code",
    [
        ("{not json", "invalid_bundle_json"),
        ("[]", "invalid_bundle_schema"),
        ('{"version": 1, "enabled": false, "enabled": true}', "duplicate_bundle_key"),
    ],
)
def test_unreadable_or_ambiguous_json_is_rejected(runtime, raw, code):
    with pytest.raises(PrivateWriteRuntimeError) as exc:
        runtime.write(None, raw=raw).load()
    assert exc.value.code == code


def test_bundle_requires_exact_private_path_and_permissions(runtime, tmp_path):
    runtime.bundle.chmod(0o644)
    with pytest.raises(PrivateWriteRuntimeError, match="invalid_bundle_file"):
        runtime.load()
    runtime.bundle.chmod(0o600)

    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_text(runtime.bundle.read_text(encoding="utf-8"), encoding="utf-8")
    elsewhere.chmod(0o600)
    with pytest.raises(PrivateWriteRuntimeError, match="invalid_bundle_file"):
        runtime.load({**runtime.environ, BUNDLE_PATH_ENV: str(elsewhere)})
    with pytest.raises(PrivateWriteRuntimeError, match="invalid_bundle_file"):
        runtime.load({**runtime.environ, BUNDLE_PATH_ENV: "relative/" + BUNDLE_FILENAME})

    runtime.private_root.chmod(0o755)
    try:
        with pytest.raises(PrivateWriteRuntimeError, match="invalid_bundle_file"):
            runtime.load()
    finally:
        runtime.private_root.chmod(0o700)
    assert runtime.load() is not None


@pytest.mark.parametrize("token", ["", "short", "has space " + "x" * 40])
def test_missing_or_malformed_token_locks_with_a_reason(runtime, token):
    """예전에는 client 생성에서 ValueError로 봇 프로세스가 죽었다."""
    with pytest.raises(PrivateWriteRuntimeError) as exc:
        runtime.load({**runtime.environ, TOKEN_ENV: token})
    assert exc.value.code == "invalid_private_api_token"
    assert token == "" or token not in str(exc.value)


def test_database_problems_lock_everything_and_name_every_failure(runtime):
    runtime.assistant.chmod(0o644)
    with closing(sqlite3.connect(runtime.paper)) as con, con:
        con.execute("DELETE FROM positions")
        con.execute("DELETE FROM trades")
        con.execute("DELETE FROM slots")
    with pytest.raises(PrivateWriteReadinessError) as exc:
        runtime.load()
    assert exc.value.failed_codes == (
        "assistant_database_not_private",
        "paper_database_table_empty",
    )
    assert str(runtime.private_root) not in str(exc.value)


def test_schedule_table_is_required_only_when_schedule_is_enabled(runtime, tmp_path):
    with closing(sqlite3.connect(runtime.assistant)) as con, con:
        con.execute("DROP TABLE events")
    with pytest.raises(PrivateWriteReadinessError) as exc:
        runtime.load()
    assert exc.value.failed_codes == ("assistant_database_schema_missing",)
    payload = _legacy_v3_payload(tmp_path)
    payload["schedule"] = {"enabled": False}
    assert runtime.write(payload).load().schedule_writes_enabled is False


def test_one_startup_checks_each_database_exactly_once(runtime, monkeypatch):
    """v3 번들 하나에 readiness가 8번 돌던 것(프로세스 3개 × 8)을 DB당 1번으로."""
    import private_write_readiness

    seen = []
    original = private_write_readiness.assess_private_database

    def counting(path, **kwargs):
        seen.append(Path(path).name)
        return original(path, **kwargs)

    monkeypatch.setattr(private_write_readiness, "assess_private_database", counting)
    runtime.load()
    assert seen == ["assistant.db", "paper.db"]


def test_startup_check_does_not_modify_the_databases(runtime):
    """읽기 전용으로 연다. WAL 모드 DB는 읽기 연결도 -shm/-wal 사이드카를 만들 수 있어
    (운영에서는 이미 있다) 본체 파일과 활성화 파일만 비교한다."""

    def snapshot():
        return {
            path.name: (path.read_bytes(), path.stat().st_mtime_ns)
            for path in sorted(runtime.private_root.iterdir())
            if not path.name.endswith(("-wal", "-shm"))
        }

    before = snapshot()
    runtime.load()
    assert snapshot() == before


def test_api_starts_read_only_with_a_reason_when_the_check_fails(runtime):
    runtime.paper.chmod(0o640)
    bundle, reason = load_runtime_bundle_or_lock(runtime.load)
    assert bundle is None
    assert reason.startswith("PrivateWriteReadinessError")
    assert "paper_database_not_private" in reason
    app = _create_runtime_app(TOKEN, bundle)
    assert _mutation_routes(app) == set()
    assert len(app.routes) == 13


def test_runtime_has_no_backup_or_migration_tool_dependency():
    """백업 스냅샷 정리·정책표 수정이 다시 기동을 막지 않게, 의존 자체를 금지한다."""
    source = (
        Path(__file__).resolve().parents[1] / "scripts" / "private_write_runtime.py"
    ).read_text(encoding="utf-8")
    imports = [line for line in source.splitlines() if line.startswith(("from ", "import "))]
    for forbidden in ("cutover", "candidate", "rollback", "reissue", "private_data_security"):
        assert not any(forbidden in line for line in imports), forbidden
    assert "backup_manifest" not in source.replace("bundle_id, backup_manifest", "")
