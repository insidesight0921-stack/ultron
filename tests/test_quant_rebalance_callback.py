"""콴텍 승인 콜백 — **실행 경로**를 탄다 (`test_kium_rebalance_callback.py`의 짝).

**2026-11-12.** 키움 쪽 시험을 먼저 쓴 이유는 콴텍에서 고친 것이 키움 복제본에 안
들어가 있었기 때문이다. 이제 두 콜백은 같은 흐름(`rebalance_exec.run_approval`)을
타지만, **콜백에서 흐름까지의 배선**(어느 시세 함수를 청산에 쓰는가, 예산을 어느
스냅샷으로 잡는가, 실행 뒤 월 플래그를 남기는가)은 콜백마다 따로 확인해야 한다.
"""
from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace

import pytest

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test-token")
os.environ.setdefault("ALLOWED_TELEGRAM_USER_ID", "1")

import telegram_bot as tb  # noqa: E402

UID = 1
MONTH = "2026-11"


class _Message:
    def __init__(self):
        self.replies: list[str] = []

    async def reply_text(self, text, **kwargs):
        self.replies.append(text)


class _Query:
    def __init__(self, data: str):
        self.data = data
        self.message = _Message()

    async def answer(self, *args, **kwargs):
        return None

    async def edit_message_reply_markup(self, reply_markup=None):
        return None


def _update(action: str = "approve", period: str = MONTH):
    return SimpleNamespace(
        update_id=9001,
        callback_query=_Query(f"quant_paper:{action}:{UID}:{period}"),
        effective_user=SimpleNamespace(id=UID, username="u"),
    )


class _Rec:
    def __init__(self, ticker, name, price):
        self.ticker, self.name, self.current_price = ticker, name, price
        self.composite_score, self.raw_factors, self.z_factors = 1.0, {}, {}


@pytest.fixture
def harness(monkeypatch, tmp_path):
    """콴텍 슬롯 1개·보유 2종목. 쓰기는 가로채 기록만 한다."""
    state = {
        "cash": 1_000_000.0,
        "positions": [
            {"ticker": "000001", "name": "퇴출종목", "avg_price": 1000, "quantity": 100},
            {"ticker": "000002", "name": "유지종목", "avg_price": 2000, "quantity": 50},
        ],
        "prices": {"000001": 950.0, "000002": 2100.0},
        "writes": [], "budget_calls": [], "flags": {}, "price_calls": [],
    }

    def fake_write(fn, slot_id, ticker, *args, **kwargs):
        if fn is tb._pdb.record_sell:
            qty, price = args[0], args[1]
            state["writes"].append(("sell", ticker, qty, price, kwargs.get("notes", "")))
            state["cash"] += qty * price
            state["positions"] = [p for p in state["positions"] if p["ticker"] != ticker]
        else:
            state["writes"].append(("buy", ticker, *args))

    def fake_budget(cash, positions, new_names, *, source=""):
        state["budget_calls"].append(
            {"cash": cash, "tickers": sorted(p["ticker"] for p in positions)})
        return 0.0, {}

    def realtime(ticker):
        state["price_calls"].append(ticker)
        return state["prices"].get(ticker)

    monkeypatch.setattr(tb, "ALLOWED_IDS", {UID})
    monkeypatch.setattr(tb, "APPROVAL_PENDING_FILE", tmp_path / "approval_pending.json")
    monkeypatch.setattr(tb, "REBALANCE_PENDING_FILE", tmp_path / "quant_pending.json")
    monkeypatch.setattr(tb, "_PRIVATE_PAPER_WRITE_EXECUTOR", None)
    monkeypatch.setattr(tb, "_list_runtime_paper_slots", lambda: [
        {"id": 1, "name": "콴텍", "current_capital": state["cash"]},
        {"id": 2, "name": "키움", "current_capital": 9_999.0}])
    monkeypatch.setattr(
        tb, "_list_runtime_paper_positions",
        lambda slot=None: [dict(p) for p in state["positions"]])
    monkeypatch.setattr(
        tb, "_runtime_paper_slot_summary",
        lambda slot_id: {"id": slot_id, "current_capital": state["cash"]})
    monkeypatch.setattr(tb, "_get_realtime_price", realtime)
    monkeypatch.setattr(tb, "_direct_paper_write", fake_write)
    monkeypatch.setattr(tb, "_equity_budget", fake_budget)
    # 신규 진입은 이 시험의 대상이 아니다 — 청산·예산·플래그까지만 본다.
    monkeypatch.setattr(tb, "_slot_hard_stop_reason", lambda name: "시험용 차단")
    monkeypatch.setattr(tb, "_equity_block_line", lambda budget: None)
    monkeypatch.setattr(tb, "_load_rebalance_flag", lambda: state["flags"])
    monkeypatch.setattr(tb, "_save_rebalance_flag", lambda flag: None)
    tb._PENDING_APPROVALS.clear()
    # 새 추천: 000002는 유지, 000001은 빠졌다(=퇴출), 000003은 신규.
    tb._pending_put("quant", UID, MONTH, [
        _Rec("000002", "유지종목", 2050), _Rec("000003", "신규종목", 5000)])
    yield state
    tb._PENDING_APPROVALS.clear()


def _run(update):
    asyncio.run(tb.handle_quant_paper_callback(update, None))
    return "\n".join(update.callback_query.message.replies)


def test_an_exit_is_priced_at_the_market_not_at_cost(harness):
    """추천에서 빠진 종목은 실시세로 판다 — 평균단가(손익 0%)로 채우지 않는다."""
    text = _run(_update())

    sells = [w for w in harness["writes"] if w[0] == "sell"]
    assert [(w[1], w[2], w[3]) for w in sells] == [("000001", 100, 950.0)]
    assert sells[0][4] == f"[AUTO] {MONTH} 콴텍봇 퇴출청산"
    assert "@950원" in text and "pnl -5.0%" in text
    assert "pnl +0.0%" not in text


def test_a_position_without_a_quote_is_held_not_sold(harness):
    harness["prices"].pop("000001")

    text = _run(_update())

    assert not [w for w in harness["writes"] if w[0] == "sell"]
    assert "퇴출청산 보류" in text


def test_a_kept_position_is_reported_and_left_alone(harness):
    harness["prices"]["000002"] = 1.0             # 콴텍은 유지 종목을 승인 시점에 손절하지 않는다

    text = _run(_update())

    assert harness["price_calls"] == ["000001"]
    assert "♻️ 유지종목 50주 유지 (평균가 2,000원)" in text


def test_the_budget_sees_the_slot_after_the_exits(harness):
    """예산은 청산 **뒤** 현금·보유로 잡는다. 판 금액이 현금·보유에 두 번 잡히지 않는다."""
    _run(_update())

    call = harness["budget_calls"][-1]
    assert call["cash"] == 1_000_000.0 + 100 * 950.0
    assert call["tickers"] == ["000002"]


def test_the_trades_land_in_the_quant_slot_only(harness, monkeypatch):
    seen = []
    original = tb._direct_paper_write

    def spy(fn, slot_id, ticker, *args, **kwargs):
        seen.append(slot_id)
        return original(fn, slot_id, ticker, *args, **kwargs)

    monkeypatch.setattr(tb, "_direct_paper_write", spy)

    _run(_update())

    assert seen == [1]


def test_execution_is_recorded_so_the_month_is_not_pushed_again(harness):
    """실행됐다는 기록이 없어서 2026-07이 통째로 넘어갔다."""
    text = _run(_update())

    assert f"✅ {MONTH} 콴텍봇 paper 리밸런싱 완료" in text
    assert harness["flags"][MONTH]["executed"] == [UID]


def test_a_button_from_another_month_executes_nothing(harness):
    text = _run(_update(period="2026-10"))

    assert harness["writes"] == []
    assert "2026-10" in text and MONTH in text and "실행하지 않습니다" in text
    assert harness["flags"] == {}                 # 실행되지 않았으니 판단 기록도 없다


def test_a_missing_quant_slot_aborts_instead_of_using_the_first_slot(harness, monkeypatch):
    """예전에는 '콴텍'을 못 찾으면 `slots[0]`에 기록했다."""
    monkeypatch.setattr(tb, "_list_runtime_paper_slots", lambda: [
        {"id": 2, "name": "키움", "current_capital": 9_999.0}])

    text = _run(_update())

    assert harness["writes"] == []
    assert "'콴텍' 슬롯을 찾지 못해 실행하지 않았습니다" in text
    assert harness["flags"] == {}
