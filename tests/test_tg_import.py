"""`import telegram_bot`은 환경이 없어도 죽지 않는다.

**2026-11-12.** 모듈 최상단이 토큰·허용 ID가 없으면 `sys.exit`했다. import만 해도
프로세스가 끝나므로 테스트마다 가짜 환경변수를 먼저 심어야 했고, 심는 것을 잊은
도구는 이유 없이 종료됐다. 검증과 종료는 `main()`의 일이다.

실제 `.env`가 저장소에 있으므로, 같은 프로세스에서 환경변수를 지우는 것만으로는
"환경 없음"이 되지 않는다(모듈이 `.env`를 다시 읽는다). 그래서 **깨끗한 환경의
하위 프로세스**에서 `.env` 로딩까지 끄고 import한다.
"""
from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test-token")
os.environ.setdefault("ALLOWED_TELEGRAM_USER_ID", "1")

import telegram_bot as tb  # noqa: E402

_PROBE = """
import json, logging, sys
sys.path.insert(0, {scripts!r})
import telegram_bot as tb
from types import SimpleNamespace
print(json.dumps({{
    "token": tb.TOKEN,
    "allowed": sorted(tb.ALLOWED_IDS),
    "authorized": tb.is_authorized(SimpleNamespace(effective_user=SimpleNamespace(id=1))),
    "root_handlers": len(logging.getLogger().handlers),
    "has_names": all(hasattr(tb, n) for n in (
        "MODE_LOG_FILE", "REBALANCE_FLAG_FILE", "KIUM_FLAG_FILE", "RAW_INBOX", "memory")),
}}))
"""


def _import_in_clean_process(tmp_path, **extra_env):
    env = {"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", ""),
           "ULTRON_SKIP_DOTENV": "1", **extra_env}
    return subprocess.run(
        [sys.executable, "-c", _PROBE.format(scripts=str(SCRIPTS))],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120)


def test_importing_without_any_environment_does_not_exit(tmp_path):
    done = _import_in_clean_process(tmp_path)

    assert done.returncode == 0, done.stderr[-2000:]
    probe = json.loads(done.stdout.strip().splitlines()[-1])
    assert probe["token"] == "" and probe["allowed"] == []
    assert probe["authorized"] is False        # 허용 목록이 비면 아무도 통과하지 못한다
    assert probe["root_handlers"] == 0         # import만으로 로깅 설정을 바꾸지 않는다
    assert probe["has_names"] is True


def test_importing_with_a_malformed_whitelist_stays_closed_instead_of_exiting(tmp_path):
    done = _import_in_clean_process(
        tmp_path, TELEGRAM_BOT_TOKEN="t", ALLOWED_TELEGRAM_USER_ID="12a,34")

    assert done.returncode == 0, done.stderr[-2000:]
    assert json.loads(done.stdout.strip().splitlines()[-1])["allowed"] == []


def test_the_module_top_level_never_calls_sys_exit():
    """함수 밖에서 `sys.exit`을 부르면 import가 곧 종료다."""
    tree = ast.parse((SCRIPTS / "telegram_bot.py").read_text(encoding="utf-8"))

    def exits(node):
        return any(
            isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            and n.func.attr == "exit" and isinstance(n.func.value, ast.Name)
            and n.func.value.id == "sys"
            for n in ast.walk(node))

    top_level = [n for n in tree.body
                 if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
    assert not any(exits(n) for n in top_level)


# ─── load_config (순수에 가까운 검증) ────────────────


def test_a_complete_environment_yields_the_token_and_whitelist():
    env = {"TELEGRAM_BOT_TOKEN": " abc ", "ALLOWED_TELEGRAM_USER_ID": "7, 8,9,"}
    assert tb.load_config(env) == ("abc", {7, 8, 9})


@pytest.mark.parametrize("env,needle", [
    ({}, "TELEGRAM_BOT_TOKEN 미설정"),
    ({"TELEGRAM_BOT_TOKEN": "t"}, "ALLOWED_TELEGRAM_USER_ID 미설정"),
    ({"TELEGRAM_BOT_TOKEN": "t", "ALLOWED_TELEGRAM_USER_ID": "12a"}, "파싱 실패"),
    ({"TELEGRAM_BOT_TOKEN": "t", "ALLOWED_TELEGRAM_USER_ID": " , ,"}, "유효한 ID 없음"),
])
def test_each_missing_piece_is_named(env, needle):
    with pytest.raises(tb.ConfigError, match=needle):
        tb.load_config(env)


def test_main_is_where_a_bad_configuration_stops_the_bot(monkeypatch):
    """종료는 main()이 한다 — 그리고 Private write 런타임을 건드리기 **전에** 한다."""
    def bad_config(environ=None):
        raise tb.ConfigError("TELEGRAM_BOT_TOKEN 미설정. .env 확인.")

    monkeypatch.setattr(tb, "_configure_logging", lambda: None)
    monkeypatch.setattr(tb, "load_config", bad_config)
    monkeypatch.setattr(
        tb, "_start_private_write_runtime",
        lambda: (_ for _ in ()).throw(AssertionError("설정이 틀렸는데 기동을 계속했다")))

    with pytest.raises(SystemExit) as stop:
        tb.main()

    assert "TELEGRAM_BOT_TOKEN 미설정" in str(stop.value)
