"""꺼져 있던 동안 밀린 반복 일정이 과거에 박히지 않는다 (임시 schedule DB).

**2026-11-12.** 반복 일정은 메인 알림을 보낸 직후에만 다음 회차로 넘어가고
(`advance_recurring`), 알림 스캔은 `when_at >= now − 12h`인 일정만 본다. 둘을 합치면
Mac이 12시간 넘게 꺼져 있을 때 "매일 7시" 일정은 `when_at`이 과거에 남은 채
**알림도 안 오고 넘어가지도 않는다.** 한 번 그렇게 되면 스스로는 못 돌아온다.
"""
from __future__ import annotations

import asyncio
import os
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

import schedule_bot as sb

GRACE = 12 * 60 * 60
NOW = datetime(2026, 11, 12, 10, 0, 0)          # 목요일 10:00


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "schedule.db"


def _when(db, eid):
    return sb.get_event(eid, db_path=db)["when_at"]


# ─── 계획 (순수) ─────────────────────────────────────


def _ev(**kw):
    base = {"id": 1, "title": "운동", "chat_id": "111", "completed": False,
            "rrule_freq": "daily", "rrule_byday": None, "rrule_until": None}
    return {**base, **kw}


def test_a_daily_event_stuck_three_days_ago_moves_to_the_occurrence_inside_grace():
    """오늘 07:00은 3시간 전 — 12시간 grace 안이라 늦게라도 알린다."""
    plan = sb.plan_recurring_catch_up([_ev(when_at="2026-11-09T07:00:00")], NOW, GRACE)
    assert plan == [{"id": 1, "title": "운동", "chat_id": "111",
                     "from": "2026-11-09T07:00:00", "to": "2026-11-12T07:00:00",
                     "late": True}]


def test_an_occurrence_older_than_grace_is_skipped_to_the_future():
    """어제 21:00은 13시간 전 — grace 밖이라 오늘 21:00으로 간다."""
    plan = sb.plan_recurring_catch_up([_ev(when_at="2026-11-08T21:00:00")], NOW, GRACE)
    assert plan[0]["to"] == "2026-11-12T21:00:00" and plan[0]["late"] is False


def test_an_event_inside_grace_is_left_to_the_normal_notifier():
    assert sb.plan_recurring_catch_up([_ev(when_at="2026-11-12T07:00:00")], NOW, GRACE) == []


def test_one_off_and_completed_events_are_never_moved():
    events = [_ev(when_at="2026-11-01T07:00:00", rrule_freq=None),
              _ev(when_at="2026-11-01T07:00:00", completed=True)]
    assert sb.plan_recurring_catch_up(events, NOW, GRACE) == []


def test_a_series_that_has_ended_is_not_revived():
    ev = _ev(when_at="2026-11-01T07:00:00", rrule_until="2026-11-05T23:59:59")
    assert sb.plan_recurring_catch_up([ev], NOW, GRACE) == []


def test_weekly_weekdays_are_respected_when_catching_up():
    """월·수·금 09:00 — 목요일 10시에는 다음 금요일로 간다(수요일 것은 grace 밖)."""
    ev = _ev(when_at="2026-11-02T09:00:00", rrule_freq="weekly", rrule_byday="MO,WE,FR")
    assert sb.plan_recurring_catch_up([ev], NOW, GRACE)[0]["to"] == "2026-11-13T09:00:00"


# ─── DB ──────────────────────────────────────────────


def test_a_stuck_event_rings_again_after_the_catch_up(db):
    """이 케이스가 통과하지 못하면 일정은 영영 조용하다."""
    eid = sb.add_event("운동", "2026-11-08T21:00:00", rrule_freq="daily",
                       chat_id="111", db_path=db)

    moved = sb.catch_up_recurring(now=NOW, db_path=db)

    assert [m["id"] for m in moved] == [eid]
    assert _when(db, eid) == "2026-11-12T21:00:00"
    assert sb.get_event(eid, db_path=db)["notified"] is False


def test_an_already_notified_occurrence_that_never_advanced_is_also_unstuck(db):
    """알림은 갔는데 다음 회차로 넘기기 전에 죽은 경우 — notified=1로 과거에 남는다."""
    eid = sb.add_event("운동", "2026-11-08T21:00:00", rrule_freq="daily",
                       chat_id="111", db_path=db)
    sb.mark_notified(eid, db_path=db)

    sb.catch_up_recurring(now=NOW, db_path=db)

    ev = sb.get_event(eid, db_path=db)
    assert ev["when_at"] == "2026-11-12T21:00:00" and ev["notified"] is False


def test_catching_up_twice_changes_nothing_the_second_time(db):
    sb.add_event("운동", "2026-11-08T21:00:00", rrule_freq="daily", chat_id="111", db_path=db)
    assert len(sb.catch_up_recurring(now=NOW, db_path=db)) == 1
    assert sb.catch_up_recurring(now=NOW, db_path=db) == []


def test_pre_alerts_are_rearmed_for_a_future_occurrence(db):
    eid = sb.add_event("회의", "2026-11-08T21:00:00", rrule_freq="daily",
                       pre_notify_minutes=10, chat_id="111", db_path=db)
    sb.mark_pre_notified(eid, db_path=db)

    sb.catch_up_recurring(now=NOW, db_path=db)

    assert sb.get_event(eid, db_path=db)["pre_notified"] is False


def test_a_late_occurrence_does_not_send_its_minutes_before_alert(db):
    """이미 지난 회차에 "10분 전" 알림을 보내는 것은 소음이다 — 메인만 늦게 간다."""
    eid = sb.add_event("운동", "2026-11-09T07:00:00", rrule_freq="daily",
                       pre_notify_minutes=10, chat_id="111", db_path=db)

    moved = sb.catch_up_recurring(now=NOW, db_path=db)

    assert moved[0]["late"] is True and _when(db, eid) == "2026-11-12T07:00:00"
    assert sb.get_event(eid, db_path=db)["pre_notified"] is True


def test_events_that_are_not_stuck_are_untouched(db):
    recent = sb.add_event("최근", "2026-11-12T07:00:00", rrule_freq="daily",
                          chat_id="111", db_path=db)
    once = sb.add_event("일회성", "2026-11-01T07:00:00", chat_id="111", db_path=db)

    assert sb.catch_up_recurring(now=NOW, db_path=db) == []
    assert _when(db, recent) == "2026-11-12T07:00:00"
    assert _when(db, once) == "2026-11-01T07:00:00"


# ─── 봇: 알림 잡이 따라잡기를 부른다 ─────────────────

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test-token")
os.environ.setdefault("ALLOWED_TELEGRAM_USER_ID", "1")

import telegram_bot as tb  # noqa: E402


class _Bot:
    def __init__(self):
        self.sent: list[dict] = []

    async def send_message(self, **kwargs):
        self.sent.append(kwargs)


@pytest.fixture
def notifier(monkeypatch):
    calls = {"catch_up": 0, "moved": [{
        "id": 3, "title": "운동", "chat_id": "111",
        "from": "2026-11-09T07:00:00", "to": "2026-11-13T07:00:00", "late": False}]}

    def catch_up():
        calls["catch_up"] += 1
        return calls["moved"]

    monkeypatch.setattr(sb, "catch_up_recurring", catch_up)
    monkeypatch.setattr(sb, "due_for_notification", lambda **kw: [])
    monkeypatch.setattr(tb, "_RECURRING_CATCHUP_AT", None)
    return calls


def test_the_first_scan_after_startup_catches_up_and_tells_the_owner(notifier):
    bot = _Bot()

    asyncio.run(tb.notify_due_events(SimpleNamespace(bot=bot)))

    assert notifier["catch_up"] == 1
    assert [m["chat_id"] for m in bot.sent] == [111]
    assert "#3 운동" in bot.sent[0]["text"] and "2026-11-13" in bot.sent[0]["text"]


def test_the_catch_up_runs_at_low_frequency_not_every_minute(notifier, monkeypatch):
    ctx = SimpleNamespace(bot=_Bot())
    asyncio.run(tb.notify_due_events(ctx))
    asyncio.run(tb.notify_due_events(ctx))                       # 1분 뒤 — 건너뛴다
    assert notifier["catch_up"] == 1

    monkeypatch.setattr(
        tb, "_RECURRING_CATCHUP_AT",
        tb._RECURRING_CATCHUP_AT - tb.RECURRING_CATCHUP_INTERVAL_SEC - 1)
    asyncio.run(tb.notify_due_events(ctx))                       # 간격이 지나면 다시
    assert notifier["catch_up"] == 2


def test_a_failing_catch_up_does_not_stop_the_notifications(notifier, monkeypatch):
    def boom():
        raise RuntimeError("DB 잠김")

    scanned = []
    monkeypatch.setattr(sb, "catch_up_recurring", boom)
    monkeypatch.setattr(sb, "due_for_notification",
                        lambda **kw: scanned.append(1) or [])

    asyncio.run(tb.notify_due_events(SimpleNamespace(bot=_Bot())))

    assert scanned == [1]
