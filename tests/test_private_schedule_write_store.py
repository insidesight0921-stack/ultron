from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from private_schedule_write_contract import validate_schedule_write_intent
from private_schedule_write_store import ScheduleWriteStore
from private_write_contract import WriteContractError, validate_write_intent


CHAT_A = "111"
CHAT_B = "222"


def _intent(
    store: ScheduleWriteStore,
    *,
    chat_id: str = CHAT_A,
    operation: str = "schedule.add",
    payload: dict[str, object] | None = None,
    expected_version: int | None = None,
    request_id: str | None = None,
    approval_id: str | None = None,
    idempotency_key: str | None = None,
):
    if payload is None:
        payload = {"title": "격리 일정", "when_at": "2026-09-01T10:00:00"}
    return validate_schedule_write_intent(
        operation=operation,
        chat_id=chat_id,
        request_id=request_id or str(uuid4()),
        approval_id=approval_id or str(uuid4()),
        idempotency_key=idempotency_key or f"schedule-store-{uuid4().hex}",
        expected_version=(
            store.current_version(chat_id) if expected_version is None else expected_version
        ),
        payload=payload,
    )


def _events(db, chat_id):
    with sqlite3.connect(db) as con:
        con.row_factory = sqlite3.Row
        return con.execute(
            "SELECT id,title,completed,chat_id FROM events WHERE chat_id=? ORDER BY id",
            (chat_id,),
        ).fetchall()


def test_disabled_store_creates_no_database(tmp_path):
    db = tmp_path / "disabled.db"
    store = ScheduleWriteStore(db)
    with pytest.raises(WriteContractError) as exc:
        store.current_version(CHAT_A)
    assert exc.value.code == "writes_disabled"
    assert not db.exists()


def test_add_mutates_only_after_approval_and_increments_chat_version(tmp_path):
    db = tmp_path / "schedule.db"
    store = ScheduleWriteStore(db, writes_enabled=True)
    intent = _intent(
        store,
        payload={
            "title": "주간 회의",
            "when_at": "2026-09-01T10:00:00",
            "rrule_freq": "weekly",
            "rrule_byday": "MO,WE",
            "pre_notify_minutes": [30, 5],
        },
    )

    pending = store.submit(intent)
    assert pending.state == "pending"
    assert _events(db, CHAT_A) == []
    approved = store.approve(
        intent.intent.approval_id,
        request_id=intent.intent.request_id,
        scope_value=CHAT_A,
    )
    assert approved.state == "approved"
    assert _events(db, CHAT_A) == []
    applied = store.apply(
        intent.intent.approval_id,
        request_id=intent.intent.request_id,
        scope_value=CHAT_A,
    )

    assert applied.state == "applied"
    assert applied.result["created"] is True
    assert applied.result["pre_notify_minutes_list"] == [30, 5]
    assert len(_events(db, CHAT_A)) == 1
    assert store.current_version(CHAT_A) == 1
    assert store.current_version(CHAT_B) == 0


def test_submit_and_apply_replay_do_not_duplicate_event_or_version(tmp_path):
    db = tmp_path / "schedule.db"
    store = ScheduleWriteStore(db, writes_enabled=True)
    intent = _intent(store)
    store.submit(intent)
    store.approve(intent.intent.approval_id, scope_value=CHAT_A)
    first = store.apply(intent.intent.approval_id, scope_value=CHAT_A)
    apply_replay = store.apply(intent.intent.approval_id, scope_value=CHAT_A)
    submit_replay = store.submit(intent)

    assert first.replayed is False
    assert apply_replay.replayed is True
    assert submit_replay.replayed is True
    assert len(_events(db, CHAT_A)) == 1
    assert store.current_version(CHAT_A) == 1


def test_cross_chat_cannot_preflight_approve_or_apply_intent(tmp_path):
    store = ScheduleWriteStore(tmp_path / "schedule.db", writes_enabled=True)
    intent = _intent(store, chat_id=CHAT_A)
    store.submit(intent)

    with pytest.raises(WriteContractError) as preflight:
        store.preflight(
            operation="schedule.add",
            scope_value=CHAT_B,
            request_id=intent.intent.request_id,
            approval_id=intent.intent.approval_id,
            idempotency_key=intent.intent.idempotency_key,
        )
    assert preflight.value.code == "scope_conflict"
    with pytest.raises(WriteContractError) as approve:
        store.approve(intent.intent.approval_id, scope_value=CHAT_B)
    assert approve.value.code == "scope_conflict"
    with pytest.raises(WriteContractError) as apply:
        store.apply(intent.intent.approval_id, scope_value=CHAT_B)
    assert apply.value.code == "scope_conflict"
    assert store.get_record(intent.intent.approval_id, scope_value=CHAT_A).state == "pending"


def test_same_idempotency_key_in_another_chat_is_conflict(tmp_path):
    store = ScheduleWriteStore(tmp_path / "schedule.db", writes_enabled=True)
    key = f"schedule-store-{uuid4().hex}"
    first = _intent(store, chat_id=CHAT_A, idempotency_key=key)
    second = _intent(store, chat_id=CHAT_B, idempotency_key=key)
    store.submit(first)

    with pytest.raises(WriteContractError) as exc:
        store.submit(second)
    assert exc.value.code == "idempotency_conflict"


def test_delete_is_scoped_and_noop_does_not_increment_other_chat(tmp_path):
    db = tmp_path / "schedule.db"
    store = ScheduleWriteStore(db, writes_enabled=True)
    add = _intent(store, chat_id=CHAT_A)
    store.submit(add)
    store.approve(add.intent.approval_id, scope_value=CHAT_A)
    event_id = store.apply(add.intent.approval_id, scope_value=CHAT_A).result["id"]

    wrong = _intent(
        store,
        chat_id=CHAT_B,
        operation="schedule.delete",
        payload={"event_id": event_id},
    )
    store.submit(wrong)
    store.approve(wrong.intent.approval_id, scope_value=CHAT_B)
    wrong_result = store.apply(wrong.intent.approval_id, scope_value=CHAT_B)
    assert wrong_result.result == {"event_id": event_id, "deleted": False}
    assert store.current_version(CHAT_B) == 0
    assert len(_events(db, CHAT_A)) == 1

    delete = _intent(
        store,
        chat_id=CHAT_A,
        operation="schedule.delete",
        payload={"event_id": event_id},
    )
    store.submit(delete)
    store.approve(delete.intent.approval_id, scope_value=CHAT_A)
    deleted = store.apply(delete.intent.approval_id, scope_value=CHAT_A)
    assert deleted.result == {"event_id": event_id, "deleted": True}
    assert store.current_version(CHAT_A) == 2
    assert _events(db, CHAT_A) == []


def test_complete_is_scoped_and_second_completion_is_noop(tmp_path):
    db = tmp_path / "schedule.db"
    store = ScheduleWriteStore(db, writes_enabled=True)
    add = _intent(store)
    store.submit(add)
    store.approve(add.intent.approval_id, scope_value=CHAT_A)
    event_id = store.apply(add.intent.approval_id, scope_value=CHAT_A).result["id"]

    complete = _intent(
        store,
        operation="schedule.complete",
        payload={"event_id": event_id},
    )
    store.submit(complete)
    store.approve(complete.intent.approval_id, scope_value=CHAT_A)
    result = store.apply(complete.intent.approval_id, scope_value=CHAT_A)
    assert result.result == {"event_id": event_id, "completed": True}
    assert store.current_version(CHAT_A) == 2

    again = _intent(
        store,
        operation="schedule.complete",
        payload={"event_id": event_id},
    )
    store.submit(again)
    store.approve(again.intent.approval_id, scope_value=CHAT_A)
    noop = store.apply(again.intent.approval_id, scope_value=CHAT_A)
    assert noop.result == {"event_id": event_id, "completed": False}
    assert store.current_version(CHAT_A) == 2


def test_stale_intent_expires_without_mutating(tmp_path):
    db = tmp_path / "schedule.db"
    store = ScheduleWriteStore(db, writes_enabled=True)
    first = _intent(store)
    stale = _intent(store)
    store.submit(first)
    store.submit(stale)
    store.approve(first.intent.approval_id, scope_value=CHAT_A)
    store.approve(stale.intent.approval_id, scope_value=CHAT_A)
    store.apply(first.intent.approval_id, scope_value=CHAT_A)

    with pytest.raises(WriteContractError) as exc:
        store.apply(stale.intent.approval_id, scope_value=CHAT_A)
    assert exc.value.code == "version_conflict"
    assert store.get_record(stale.intent.approval_id, scope_value=CHAT_A).state == "expired"
    assert len(_events(db, CHAT_A)) == 1


def test_rejected_intent_never_mutates(tmp_path):
    db = tmp_path / "schedule.db"
    store = ScheduleWriteStore(db, writes_enabled=True)
    intent = _intent(store)
    store.submit(intent)
    rejected = store.reject(intent.intent.approval_id, scope_value=CHAT_A)
    assert rejected.state == "rejected"
    with pytest.raises(WriteContractError) as exc:
        store.apply(intent.intent.approval_id, scope_value=CHAT_A)
    assert exc.value.code == "approval_required"
    assert _events(db, CHAT_A) == []
    assert store.current_version(CHAT_A) == 0


def test_audit_exposes_hashes_but_not_chat_or_schedule_payload(tmp_path):
    store = ScheduleWriteStore(tmp_path / "schedule.db", writes_enabled=True)
    intent = _intent(
        store,
        chat_id="7004216259",
        payload={"title": "비공개 회의", "when_at": "2026-09-01T10:00:00"},
    )
    store.submit(intent)
    events = store.list_audit_events()
    rendered = str(events)

    assert "7004216259" not in rendered
    assert "비공개 회의" not in rendered
    assert intent.intent.idempotency_key not in rendered
    assert events[0]["domain"] == "schedule"
    assert len(events[0]["scope_hash"]) == 64


def test_store_rejects_unscoped_generic_intent(tmp_path):
    store = ScheduleWriteStore(tmp_path / "schedule.db", writes_enabled=True)
    generic = validate_write_intent(
        operation="schedule.delete",
        request_id=str(uuid4()),
        approval_id=str(uuid4()),
        idempotency_key=f"schedule-store-{uuid4().hex}",
        expected_version=0,
        payload={"event_id": 1},
    )
    with pytest.raises(WriteContractError) as exc:
        store.submit(generic)
    assert exc.value.code == "invalid_schedule_intent"


# ─── 끝난 intent의 본문 비우기 (2026-11-12) ────────────
#
# 일정을 `schedule.delete`로 지워도 제목·메모가 intent 테이블에 영구히 남았다.


def _intent_bodies(db):
    with sqlite3.connect(db) as con:
        con.row_factory = sqlite3.Row
        rows = con.execute(
            "SELECT state,payload_json,result_json FROM private_scoped_write_intents "
            "ORDER BY created_at"
        ).fetchall()
    con.close()
    return [(row["state"], row["payload_json"], row["result_json"]) for row in rows]


def _applied(store, **kwargs):
    intent = _intent(store, **kwargs)
    store.submit(intent)
    store.approve(intent.intent.approval_id, scope_value=intent.chat_id)
    store.apply(intent.intent.approval_id, scope_value=intent.chat_id)
    return intent


def test_purge_empties_old_terminal_bodies_but_keeps_pending_and_recent(tmp_path):
    db = tmp_path / "schedule.db"
    store = ScheduleWriteStore(db, writes_enabled=True)
    secret = {"title": "비밀 일정", "when_at": "2026-09-01T10:00:00", "notes": "비밀 메모"}
    applied = _applied(store, payload=secret)
    rejected = _intent(store, payload=secret)
    store.submit(rejected)
    store.reject(rejected.intent.approval_id, scope_value=CHAT_A)
    pending = _intent(store, payload=secret)
    store.submit(pending)
    later = datetime.now(timezone.utc) + timedelta(days=31)

    # 아직 30일이 안 지났으면 아무것도 비우지 않는다
    assert store.purge_terminal_intent_bodies(older_than_days=30) == 0
    assert all("비밀" in payload for _, payload, _ in _intent_bodies(db))

    assert store.purge_terminal_intent_bodies(older_than_days=30, now=later) == 2
    bodies = {state: (payload, result) for state, payload, result in _intent_bodies(db)}
    assert bodies["applied"] == ("{}", None)
    assert bodies["rejected"] == ("{}", None)
    # 승인 대기 중인 요청은 아직 적용될 수 있으므로 본문을 지우면 안 된다
    assert "비밀 메모" in bodies["pending"][0]
    # 일정 자체(운영 데이터)는 건드리지 않는다
    assert [row["title"] for row in _events(db, CHAT_A)] == ["비밀 일정"]
    # 두 번째 실행은 할 일이 없다
    assert store.purge_terminal_intent_bodies(older_than_days=30, now=later) == 0
    assert applied.intent.approval_id != rejected.intent.approval_id


def test_purged_intent_still_blocks_replay_and_key_reuse(tmp_path):
    """본문을 비워도 같은 키로 **두 번 적용되면 안 된다.**"""
    db = tmp_path / "schedule.db"
    store = ScheduleWriteStore(db, writes_enabled=True)
    intent = _applied(store)
    later = datetime.now(timezone.utc) + timedelta(days=8)
    assert store.purge_terminal_intent_bodies(older_than_days=7, now=later) == 1

    replay = store.apply(intent.intent.approval_id, scope_value=CHAT_A)
    assert (replay.state, replay.replayed, replay.result) == ("applied", True, None)
    assert store.submit(intent).replayed is True
    other = _intent(
        store,
        idempotency_key=intent.intent.idempotency_key,
        payload={"title": "다른 일정", "when_at": "2026-09-02T10:00:00"},
    )
    with pytest.raises(WriteContractError) as exc:
        store.submit(other)
    assert exc.value.code == "idempotency_conflict"
    assert len(_events(db, CHAT_A)) == 1


def test_purge_is_limited_to_its_own_domain_and_validates_days(tmp_path):
    db = tmp_path / "assistant.db"
    store = ScheduleWriteStore(db, writes_enabled=True)
    _applied(store)
    with sqlite3.connect(db) as con:
        con.execute(
            "UPDATE private_scoped_write_intents SET resource_name='other-domain'"
        )
    con.close()
    later = datetime.now(timezone.utc) + timedelta(days=400)
    assert store.purge_terminal_intent_bodies(older_than_days=1, now=later) == 0
    for bad in (0, -1, True, 1.5, None):
        with pytest.raises(ValueError):
            store.purge_terminal_intent_bodies(older_than_days=bad)
    with pytest.raises(WriteContractError):
        ScheduleWriteStore(db).purge_terminal_intent_bodies(older_than_days=1)


def test_schema_ddl_runs_once_per_database_file_not_per_connection(tmp_path, monkeypatch):
    calls = []
    original = ScheduleWriteStore._ensure_schema

    def counting(self, con):
        calls.append(str(self.db_path))
        return original(self, con)

    monkeypatch.setattr(ScheduleWriteStore, "_ensure_schema", counting)
    first = tmp_path / "a" / "assistant.db"
    store = ScheduleWriteStore(first, writes_enabled=True)
    _applied(store)  # preflight 없이도 연결 4개 이상을 연다
    assert calls == [str(first)]
    # 같은 파일을 가리키는 다른 인스턴스도 다시 돌리지 않는다
    ScheduleWriteStore(first, writes_enabled=True).current_version(CHAT_A)
    assert calls == [str(first)]

    # 같은 경로에 **새 파일**이 놓이면 다시 돌린다(inode가 다르다)
    for path in first.parent.iterdir():
        path.unlink()
    assert ScheduleWriteStore(first, writes_enabled=True).current_version(CHAT_A) == 0
    assert calls == [str(first), str(first)]

    second = tmp_path / "b" / "assistant.db"
    ScheduleWriteStore(second, writes_enabled=True).current_version(CHAT_A)
    assert calls == [str(first), str(first), str(second)]
