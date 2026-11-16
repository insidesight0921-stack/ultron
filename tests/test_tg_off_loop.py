"""막힐 수 있는 동기 호출이 이벤트 루프를 세우지 않는다 — **실행 경로**를 탄다.

**2026-11-12.** pykrx는 내부 HTTP 호출에 타임아웃이 없다. 월간 리밸런싱 잡이 첫
영업일 판정(`get_previous_business_days`)을 이벤트 루프 위에서 직접 불렀고, 장중
모니터는 급변 틱 교차확인을 같은 식으로 불렀다. KRX가 응답을 안 주면 프로세스는
살아 있는데 봇 전체가 멈춘다 — 손절 감시까지 같이 선다.

여기서는 "멈춘 호출"을 실제로 만들어 놓고, 그 사이에도 루프가 도는지 본다.
"""
from __future__ import annotations

import asyncio
import os
import threading
from datetime import datetime
from types import SimpleNamespace

import pytest

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test-token")
os.environ.setdefault("ALLOWED_TELEGRAM_USER_ID", "1")

import telegram_bot as tb  # noqa: E402


@pytest.fixture
def hang():
    """풀어 줄 때까지 안 끝나는 호출. 끝나면 스레드를 놓아준다."""
    release = threading.Event()
    yield lambda *a, **k: release.wait(30)
    release.set()


@pytest.fixture(autouse=True)
def _fresh_inflight():
    tb._OFF_LOOP_INFLIGHT.clear()
    yield
    tb._OFF_LOOP_INFLIGHT.clear()


# ─── _run_off_loop ───────────────────────────────────


def test_a_hung_call_times_out_and_the_loop_keeps_running(hang):
    ticks = []

    async def scenario():
        async def heartbeat():
            for _ in range(5):
                ticks.append(1)
                await asyncio.sleep(0.01)

        beat = asyncio.create_task(heartbeat())
        with pytest.raises(TimeoutError):
            await tb._run_off_loop("k", hang, timeout=0.1)
        await beat

    asyncio.run(scenario())
    assert len(ticks) == 5          # 멈춘 호출을 기다리는 동안에도 루프가 돌았다


def test_a_second_call_is_refused_while_the_first_is_still_stuck(hang):
    """멈춘 스레드 위에 또 쌓지 않는다 — 하루 하나씩 쌓이면 결국 다 막힌다."""
    async def scenario():
        with pytest.raises(TimeoutError):
            await tb._run_off_loop("k", hang, timeout=0.05)
        with pytest.raises(tb.OffLoopBusy):
            await tb._run_off_loop("k", lambda: 1, timeout=0.05)
        # 다른 종류의 호출은 막지 않는다
        assert await tb._run_off_loop("other", lambda x: x + 1, 1, timeout=1) == 2

    asyncio.run(scenario())


def test_the_call_runs_outside_the_event_loop_thread():
    async def scenario():
        return await tb._run_off_loop(
            "k", lambda: threading.current_thread().name, timeout=1)

    assert asyncio.run(scenario()) != threading.current_thread().name


# ─── 첫 영업일 판정 ──────────────────────────────────

NOV = ["20261030", "20261102", "20261103", "20261104"]


def test_the_cached_calendar_answers_after_the_first_business_day():
    assert tb.first_business_day_status(datetime(2026, 11, 2, 10), NOV) == (True, False)
    assert tb.first_business_day_status(datetime(2026, 11, 4, 10), NOV) == (False, True)


def test_a_calendar_without_this_month_is_unknown_not_a_guess():
    """첫 영업일 당일 아침에는 달력에 아직 이번 달이 없다 — 그때는 모른다."""
    assert tb.first_business_day_status(datetime(2026, 11, 2, 9, 30), ["20261030"]) is None
    assert tb.first_business_day_status(datetime(2026, 11, 2, 9, 30), []) is None


def test_dashed_dates_in_the_calendar_are_read_too():
    assert tb.first_business_day_status(
        datetime(2026, 11, 3), ["2026-11-02", "2026-11-03"]) == (False, True)


def test_krx_is_not_asked_when_the_calendar_knows(monkeypatch):
    import price_sanity

    monkeypatch.setattr(price_sanity, "trading_calendar", lambda: NOV)
    monkeypatch.setattr(
        tb, "_business_day_state_pykrx",
        lambda today: (_ for _ in ()).throw(AssertionError("KRX를 불렀다")))

    state = asyncio.run(tb._first_business_day_state(datetime(2026, 11, 4, 10)))

    assert state == (False, True)


def test_a_hung_krx_lookup_is_unknown_not_a_freeze(monkeypatch, hang):
    import price_sanity

    monkeypatch.setattr(price_sanity, "trading_calendar", lambda: [])
    monkeypatch.setattr(tb, "_business_day_state_pykrx", hang)
    monkeypatch.setattr(tb, "BUSINESS_DAY_TIMEOUT", 0.1)

    assert asyncio.run(tb._first_business_day_state(datetime(2026, 11, 2, 9, 31))) is None


def test_the_monthly_job_skips_the_tick_when_the_day_is_unknown(monkeypatch):
    """모르면 보내지 않는다 — 근사값으로 추천을 내보내지 않는다."""
    async def unknown(today):
        return None

    async def must_not_run(*args, **kwargs):
        raise AssertionError("첫 영업일을 모르는데 콴텍 계산을 시작했다")

    monkeypatch.setattr(tb, "ALLOWED_IDS", {1})
    monkeypatch.setattr(tb, "_load_rebalance_flag", lambda: {})
    monkeypatch.setattr(tb, "_first_business_day_state", unknown)
    monkeypatch.setattr(tb, "_run_quant", must_not_run)

    asyncio.run(tb.quant_monthly_rebalance(SimpleNamespace(bot=None)))


# ─── 장중 모니터의 교차확인 ──────────────────────────


def test_an_ordinary_tick_needs_no_second_source(monkeypatch):
    monkeypatch.setattr(
        tb, "_get_pykrx_price",
        lambda t: (_ for _ in ()).throw(AssertionError("2차 시세를 불렀다")))

    assert asyncio.run(tb._confirm_price_off_loop(101.0, 100.0, "005930")) == 101.0


def test_a_jump_is_confirmed_off_the_event_loop(monkeypatch):
    seen = {}

    def second(ticker):
        seen["thread"] = threading.current_thread().name
        return 70.5

    monkeypatch.setattr(tb, "_get_pykrx_price", second)

    price = asyncio.run(tb._confirm_price_off_loop(70.0, 100.0, "005930"))

    assert price == 70.0                                   # 2차 시세가 급락을 확인했다
    assert seen["thread"] != threading.current_thread().name


def test_a_jump_nobody_confirms_is_skipped(monkeypatch):
    monkeypatch.setattr(tb, "_get_pykrx_price", lambda t: 100.0)

    assert asyncio.run(tb._confirm_price_off_loop(70.0, 100.0, "005930")) is None


def test_a_hung_second_source_skips_the_tick_instead_of_freezing(monkeypatch, hang):
    monkeypatch.setattr(tb, "_get_pykrx_price", hang)
    monkeypatch.setattr(tb, "PYKRX_PRICE_TIMEOUT", 0.1)

    assert asyncio.run(tb._confirm_price_off_loop(70.0, 100.0, "005930")) is None


def test_a_missing_tick_stays_missing():
    assert asyncio.run(tb._confirm_price_off_loop(None, 100.0, "005930")) is None


# ─── system_info ─────────────────────────────────────


class _Notice:
    def __init__(self):
        self.edits: list[str] = []

    async def edit_text(self, text, **kwargs):
        self.edits.append(text)


class _Message:
    message_id = 1

    def __init__(self, text):
        self.text = text
        self.notice = _Notice()

    async def reply_text(self, text, **kwargs):
        return self.notice


def test_system_info_is_answered_off_the_event_loop(monkeypatch):
    """주제에 따라 LLM(120초 제한)까지 타는 동기 호출이다."""
    seen = {}

    def answer(topic):
        seen["thread"] = threading.current_thread().name
        return "상태 양호"

    update = SimpleNamespace(
        update_id=1, effective_user=SimpleNamespace(id=1),
        effective_chat=SimpleNamespace(id=99), message=_Message("봇 상태 어때"))
    monkeypatch.setattr(tb, "is_authorized", lambda update: True)
    monkeypatch.setattr(tb.agent_bot, "is_compound_command", lambda text: False)
    monkeypatch.setattr(tb, "route", lambda text, history: {
        "tool": "system_info", "args": {"topic": "status"}, "mode": "fast"})
    monkeypatch.setattr(tb._sysinfo, "answer", answer)

    asyncio.run(tb.handle_text(update, None))

    assert update.message.notice.edits[-1] == "상태 양호"
    assert seen["thread"] != threading.current_thread().name
    tb.memory.clear("99")
