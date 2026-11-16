"""활성화 검사는 **디스크에서 확인되는 것만** 본다 (2026-11-12 정리).

이전 검사 50여 개 중 실제 파일을 보는 것은 6개였고 나머지는 번들이 스스로 적은 값을
비교했다. 여기서는 남긴 검사(권한·quick_check·스키마)와, 기동 조건에서 경고로 내려간
백업 신선도를 확인한다.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone

import pytest

from private_write_readiness import (
    PrivateWriteActivationError,
    PrivateWriteActivationPermit,
    PrivateWriteReadinessError,
    PrivateWriteReadinessEvidence,
    assess_private_database,
    backup_freshness_status,
    issue_private_write_activation_permit,
    newest_backup_age,
    require_private_write_activation_permit,
)


NOW = datetime(2026, 11, 12, 9, 0, tzinfo=timezone(timedelta(hours=9)))


def _database(tmp_path, name="assistant.db", *, tables=("watchlist",), directory="private"):
    path = (tmp_path / directory / name).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as con, con:
        for table in tables:
            con.execute(f'CREATE TABLE "{table}" (id INTEGER PRIMARY KEY, body TEXT)')
    path.chmod(0o600)
    return path


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns


def test_a_private_healthy_database_passes_and_is_not_modified(tmp_path):
    db = _database(tmp_path, tables=("watchlist", "events"))
    before = _digest(db)

    assert assess_private_database(db, required_tables={"watchlist", "events"}) == ()
    assert _digest(db) == before
    # 읽기 전용 검사가 사이드카를 남기지 않는다(rollback journal 모드의 새 DB)
    assert sorted(p.name for p in db.parent.iterdir()) == ["assistant.db"]


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o660, 0o644])
def test_group_or_other_permission_fails_before_the_file_is_opened(tmp_path, mode):
    db = _database(tmp_path)
    db.chmod(mode)
    assert assess_private_database(db) == ("assistant_database_not_private",)


def test_a_world_readable_wal_sidecar_fails_even_if_the_database_is_private(tmp_path):
    """WAL에는 아직 체크포인트되지 않은 같은 행이 들어 있다."""
    db = _database(tmp_path)
    sidecar = db.with_name("assistant.db-wal")
    sidecar.write_bytes(b"")
    sidecar.chmod(0o644)
    assert assess_private_database(db) == ("assistant_database_not_private",)
    sidecar.chmod(0o600)
    assert assess_private_database(db) == ()


def test_missing_symlinked_or_relative_database_fails(tmp_path):
    db = _database(tmp_path)
    missing = db.with_name("paper.db")
    assert assess_private_database(missing) == ("paper_database_not_private",)
    assert not missing.exists()  # 검사가 빈 DB를 만들어서는 안 된다
    missing.symlink_to(db)
    assert assess_private_database(missing) == ("paper_database_not_private",)


def test_unrecognized_database_name_fails_closed(tmp_path):
    db = _database(tmp_path, name="other.db")
    assert assess_private_database(db) == ("database_name_unsupported",)
    assert assess_private_database(str(db)) == ("database_name_unsupported",)


def test_corrupt_database_fails_quick_check(tmp_path):
    db = _database(tmp_path)
    db.write_bytes(b"this is not a sqlite database" * 64)
    db.chmod(0o600)
    assert assess_private_database(db) == ("assistant_database_quick_check_failed",)


def test_missing_required_table_fails_instead_of_letting_the_store_create_it(tmp_path):
    """store는 CREATE TABLE IF NOT EXISTS다 — 엉뚱한 빈 파일에 조용히 쓰게 된다."""
    db = _database(tmp_path, tables=("watchlist",))
    assert assess_private_database(db, required_tables={"watchlist", "events"}) == (
        "assistant_database_schema_missing",
    )


def test_required_non_empty_table_must_have_a_row(tmp_path):
    db = _database(tmp_path, name="paper.db", tables=("slots",))
    assert assess_private_database(db, non_empty_tables=("slots",)) == (
        "paper_database_table_empty",
    )
    with closing(sqlite3.connect(db)) as con, con:
        con.execute("INSERT INTO slots(body) VALUES ('x')")
    assert assess_private_database(db, non_empty_tables=("slots",)) == ()


def test_failure_codes_contain_no_paths_or_contents(tmp_path):
    db = _database(tmp_path)
    db.chmod(0o644)
    with pytest.raises(PrivateWriteReadinessError) as exc:
        issue_private_write_activation_permit(db)
    assert exc.value.failed_codes == ("assistant_database_not_private",)
    assert str(tmp_path) not in str(exc.value)


def test_permit_is_issued_only_after_the_database_check_passes(tmp_path):
    db = _database(tmp_path)
    permit = issue_private_write_activation_permit(db, required_tables={"watchlist"})
    assert require_private_write_activation_permit(permit, database_path=db) is permit
    assert str(db) not in repr(permit)

    with pytest.raises(PrivateWriteReadinessError):
        issue_private_write_activation_permit(db, required_tables={"missing"})
    with pytest.raises(TypeError):
        issue_private_write_activation_permit(str(db))


def test_permit_cannot_be_constructed_or_faked(tmp_path):
    db = _database(tmp_path)
    with pytest.raises(PrivateWriteActivationError, match="cannot be constructed"):
        PrivateWriteActivationPermit(db, "0" * 64, object())
    for fake in (None, object(), "permit", True):
        with pytest.raises(PrivateWriteActivationError, match="required"):
            require_private_write_activation_permit(fake)


def test_permit_is_bound_to_its_database_and_matches_only_the_same_database(tmp_path):
    assistant = _database(tmp_path)
    paper = _database(tmp_path, name="paper.db", tables=("slots",))
    first = issue_private_write_activation_permit(assistant)
    again = issue_private_write_activation_permit(assistant)
    other = issue_private_write_activation_permit(paper)

    with pytest.raises(PrivateWriteActivationError, match="scope mismatch"):
        require_private_write_activation_permit(first, database_path=paper)
    # 같은 DB를 검사해 얻은 permit끼리는 맞는다(API·client·executor가 각자 발급받는다)
    assert require_private_write_activation_permit(first, matching_permit=again) is first
    assert first.fingerprint != other.fingerprint
    with pytest.raises(PrivateWriteActivationError, match="do not match"):
        require_private_write_activation_permit(first, matching_permit=other)


def test_legacy_evidence_keywords_are_accepted_but_only_the_path_is_used(tmp_path):
    """tests/conftest.py fixture가 예전 키워드로 만든다. 자기 증명 값은 읽지 않는다."""
    db = _database(tmp_path)
    evidence = PrivateWriteReadinessEvidence(
        api_writer_enabled=False,
        rollback_verified=False,
        writer_owners=("someone-else",),
        database_path=db,
        backup_manifest_path=tmp_path / "pruned" / "manifest.json",
    )
    permit = issue_private_write_activation_permit(evidence)
    assert require_private_write_activation_permit(permit, database_path=db) is permit
    assert not hasattr(evidence, "rollback_verified")


# ─── 백업 신선도: 기동 조건이 아니라 경고 ──────────────
#
# 2026-08-28: 신선도가 기동 조건이라 주 1회 백업 + 24시간 한도에서 텔레그램 봇과
# Private API가 재시작 순간 함께 죽었다. 2026-11-12: 조건에서 빼고 경고로 내렸다.


def _snapshot(root, name, created_at, *, databases=("assistant.db", "paper.db"),
              verified=True, mode=0o600):
    snapshot = root / name
    snapshot.mkdir(parents=True, mode=0o700)
    manifest = snapshot / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "created_at": created_at.isoformat(),
                "all_restore_verified": verified,
                "databases": [
                    {"database": db, "restore_verified": verified, "integrity": "ok"}
                    for db in databases
                ],
            }
        ),
        encoding="utf-8",
    )
    manifest.chmod(mode)
    return manifest


def test_freshness_takes_the_newest_verified_backup_in_the_root(tmp_path):
    root = tmp_path / "backups"
    _snapshot(root, "old", NOW - timedelta(days=30))
    _snapshot(root, "recent", NOW - timedelta(hours=2))
    _snapshot(root, "middle", NOW - timedelta(days=3))
    assert newest_backup_age(root, NOW, database_name="paper.db") == timedelta(hours=2)


def test_unverified_foreign_or_non_private_snapshots_do_not_count(tmp_path):
    root = tmp_path / "backups"
    _snapshot(root, "unverified", NOW - timedelta(hours=1), verified=False)
    _snapshot(root, "other-db", NOW - timedelta(hours=1), databases=("assistant.db",))
    _snapshot(root, "world-readable", NOW - timedelta(hours=1), mode=0o644)
    (root / "garbage").mkdir()
    (root / "garbage" / "manifest.json").write_text("{not json", encoding="utf-8")
    assert newest_backup_age(root, NOW, database_name="paper.db") is None
    assert newest_backup_age(tmp_path / "no-such-root", NOW, database_name="paper.db") is None


def test_a_future_dated_backup_is_ignored_without_hiding_a_good_one(tmp_path):
    root = tmp_path / "backups"
    _snapshot(root, "future", NOW + timedelta(days=2))
    assert newest_backup_age(root, NOW, database_name="paper.db") is None
    _snapshot(root, "good", NOW - timedelta(hours=5))
    assert newest_backup_age(root, NOW, database_name="paper.db") == timedelta(hours=5)


def test_status_is_ok_with_a_recent_backup_for_every_database(tmp_path):
    root = tmp_path / "backups"
    created = NOW - timedelta(hours=3)
    _snapshot(root, "recent", created)
    status = backup_freshness_status(root, now=NOW)
    assert status["ok"] is True
    assert status["age_hours"] == 3.0
    assert status["newest_at"] == created.isoformat()
    assert status["max_age_hours"] == 24.0
    assert set(status["databases"]) == {"assistant.db", "paper.db"}


def test_status_reports_the_most_stale_database_and_how_to_recover(tmp_path):
    root = tmp_path / "backups"
    _snapshot(root, "assistant-only", NOW - timedelta(hours=1), databases=("assistant.db",))
    _snapshot(root, "both-old", NOW - timedelta(hours=50))
    status = backup_freshness_status(root, now=NOW)
    assert status["ok"] is False
    assert status["age_hours"] == 50.0  # 가장 뒤처진 DB(paper.db) 기준
    assert status["databases"]["assistant.db"]["ok"] is True
    assert status["databases"]["paper.db"] == {
        "ok": False,
        "newest_at": (NOW - timedelta(hours=50)).isoformat(),
        "age_hours": 50.0,
    }
    assert "paper.db=50h" in status["detail"]
    assert "private_data_security.py all" in status["detail"]
    assert str(tmp_path) not in status["detail"]


def test_status_with_no_backup_at_all_answers_instead_of_raising(tmp_path):
    status = backup_freshness_status(tmp_path / "never-created", now=NOW)
    assert status["ok"] is False
    assert status["age_hours"] is None and status["newest_at"] is None
    assert "assistant.db=없음" in status["detail"]
    with pytest.raises(ValueError):
        backup_freshness_status(tmp_path, now=datetime(2026, 11, 12))
    with pytest.raises(ValueError):
        backup_freshness_status(tmp_path, now=NOW, max_age=timedelta(0))


def test_a_stale_backup_does_not_block_permit_issuance(tmp_path):
    """신선도는 더 이상 쓰기를 잠그지 않는다 — 경고만 한다."""
    db = _database(tmp_path)
    assert backup_freshness_status(tmp_path / "backups", now=NOW)["ok"] is False
    assert issue_private_write_activation_permit(db) is not None
