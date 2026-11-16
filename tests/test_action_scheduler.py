"""action_scheduler 단위 테스트 — CRUD·영속·is_due 멱등 (tmp store)."""
from __future__ import annotations
from datetime import datetime
import pytest

import action_scheduler as sch


@pytest.fixture
def store(tmp_path):
    return tmp_path / "sched.json"


# ─── CRUD ───────────────────────────────────────────


def test_add_and_list(store):
    s = sch.add_schedule("news", "daily", "08:00", until="2026-06-11", path=store)
    assert s.id == 1 and s.action == "news"
    items = sch.load_schedules(store)
    assert len(items) == 1 and items[0].time == "08:00"


def test_add_increments_id(store):
    sch.add_schedule("news", "daily", "08:00", path=store)
    s2 = sch.add_schedule("signal", "daily", "15:40", path=store)
    assert s2.id == 2


def test_add_invalid_action(store):
    with pytest.raises(ValueError):
        sch.add_schedule("없는것", "daily", "08:00", path=store)


def test_delete(store):
    sch.add_schedule("news", "daily", "08:00", path=store)
    assert sch.delete_schedule(1, path=store) is True
    assert sch.load_schedules(store) == []


def test_delete_missing(store):
    assert sch.delete_schedule(99, path=store) is False


def test_set_enabled(store):
    sch.add_schedule("news", "daily", "08:00", path=store)
    assert sch.set_enabled(1, False, path=store) is True
    assert sch.load_schedules(store)[0].enabled is False


def test_format_list_empty(store):
    assert "없습니다" in sch.format_list(store)


def test_describe_weekly(store):
    s = sch.add_schedule("ipo", "weekly", "09:10", weekday=0, path=store)
    assert "매주 월 09:10" in s.describe()


def test_describe_daily_until(store):
    s = sch.add_schedule("news", "daily", "08:00", until="2026-06-11", path=store)
    d = s.describe()
    assert "매일 08:00" in d and "~2026-06-11" in d


# ─── is_due ─────────────────────────────────────────


def _sched(**kw):
    base = dict(id=1, action="news", freq="daily", time="08:00")
    base.update(kw)
    return sch.ActionSchedule(**base)


def test_is_due_daily_match():
    now = datetime(2026, 6, 9, 8, 0)
    assert sch.is_due(_sched(), now) is True


def test_is_due_before_time():
    now = datetime(2026, 6, 9, 7, 59)
    assert sch.is_due(_sched(), now) is False


def test_is_due_catches_up_after_a_missed_tick():
    """**2026-11-12.** 정확한 분에만 발화해, 틱이 한 번 밀리면 그날은 끝이었다."""
    assert sch.is_due(_sched(), datetime(2026, 6, 9, 8, 1)) is True
    assert sch.is_due(_sched(), datetime(2026, 6, 9, 10, 59)) is True
    # 이미 돈 날은 뒤늦은 틱에도 다시 돌지 않는다
    assert sch.is_due(_sched(last_fired="2026-06-09"),
                      datetime(2026, 6, 9, 8, 1)) is False


def test_is_due_gives_up_past_the_catchup_window():
    edge = datetime(2026, 6, 9, 8, 0)
    from datetime import timedelta
    assert sch.is_due(_sched(), edge + timedelta(minutes=sch.CATCHUP_MINUTES)) is True
    assert sch.is_due(_sched(), edge + timedelta(minutes=sch.CATCHUP_MINUTES + 1)) is False


def test_is_due_registered_after_todays_time_starts_tomorrow():
    """8시 작업을 14시에 등록했다고 바로 보내지 않는다."""
    late = _sched(time="08:00", created="2026-06-09 08:30")
    assert sch.is_due(late, datetime(2026, 6, 9, 8, 31)) is False
    assert sch.is_due(late, datetime(2026, 6, 10, 8, 0)) is True
    # 지정 시각 전에 등록했으면 오늘 놓친 틱도 따라잡는다
    early = _sched(time="08:00", created="2026-06-09 07:00")
    assert sch.is_due(early, datetime(2026, 6, 9, 8, 5)) is True


def test_is_due_rejects_impossible_times():
    for bad in ("25:00", "12:60", "8시", "", None):
        assert sch.is_due(_sched(time=bad), datetime(2026, 6, 9, 8, 0)) is False
    assert sch.parse_hhmm("23:59") == 23 * 60 + 59


def test_is_due_disabled():
    now = datetime(2026, 6, 9, 8, 0)
    assert sch.is_due(_sched(enabled=False), now) is False


def test_is_due_past_until():
    now = datetime(2026, 6, 12, 8, 0)
    assert sch.is_due(_sched(until="2026-06-11"), now) is False


def test_is_due_until_inclusive():
    now = datetime(2026, 6, 11, 8, 0)
    assert sch.is_due(_sched(until="2026-06-11"), now) is True


def test_is_due_already_fired_today():
    now = datetime(2026, 6, 9, 8, 0)
    assert sch.is_due(_sched(last_fired="2026-06-09"), now) is False


def test_is_due_weekly_weekday_match():
    # 2026-06-08은 월요일(weekday 0)
    now = datetime(2026, 6, 8, 9, 10)
    assert sch.is_due(_sched(freq="weekly", time="09:10", weekday=0), now) is True


def test_is_due_weekly_wrong_weekday():
    now = datetime(2026, 6, 9, 9, 10)  # 화요일
    assert sch.is_due(_sched(freq="weekly", time="09:10", weekday=0), now) is False


# ─── due_now / mark_fired 통합 ──────────────────────


def test_due_now_and_mark_fired(store):
    sch.add_schedule("news", "daily", "08:00", path=store)
    now = datetime(2026, 6, 9, 8, 0)
    due = sch.due_now(now, path=store)
    assert len(due) == 1
    sch.mark_fired(due[0].id, now, path=store)
    # 같은 날 재검사 → 멱등으로 0건
    assert sch.due_now(now, path=store) == []


# ─── 월간 리밸런싱 catch-up (콴텍 정상화, v3.46) ──────
from datetime import datetime as _dt
import action_scheduler as _a


def test_monthly_due_skips_when_already_pushed():
    assert _a.monthly_rebalance_due(_dt(2026, 7, 1, 10, 0), True, True, False) is False


def test_monthly_due_first_biz_before_time():
    assert _a.monthly_rebalance_due(_dt(2026, 7, 1, 9, 0), False, True, False) is False


def test_monthly_due_first_biz_at_time():
    assert _a.monthly_rebalance_due(_dt(2026, 7, 1, 9, 30), False, True, False) is True


def test_monthly_due_catch_up_after_first_biz():
    # 첫 영업일 당일이 아니어도 이미 지났으면 봇 켜진 즉시 발화(catch-up)
    assert _a.monthly_rebalance_due(_dt(2026, 7, 6, 7, 0), False, False, True) is True


def test_monthly_due_before_first_biz():
    assert _a.monthly_rebalance_due(_dt(2026, 7, 1, 8, 0), False, False, False) is False
