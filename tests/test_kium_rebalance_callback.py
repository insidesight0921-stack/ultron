"""키움 승인 콜백의 청산가·예산 — **실행 경로**를 탄다.

**2026-11-12.** 콴텍 콜백에서 고친 두 가지가 키움 복제본에 그대로 남아 있었다.

1. 교체 청산가. 스캔 Top N에서 빠진 보유 종목은 스캔 결과에 가격이 없어
   `cur_price = ... or avg`가 평균단가가 됐다 — 교체 매도가 전부 손익 0%로 기록됐다.
2. 신규 매수 예산. 청산 **전** 현금·포지션으로 예산을 잡아, 방금 판 금액이 보유에
   남고 현금에는 안 잡혔다. 목표 비중에 맞춰진 슬롯은 예산이 0이 됐다.

소스 문자열 검사(`"_get_pykrx_price, ticker) or avg" not in src`)는 표기가 달라
이걸 잡지 못했다. 그래서 여기서는 콜백을 실제로 부른다.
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
WEEK = "2026-W46"


class _Message:
    def __init__(self):
        self.replies: list[str] = []

    async def reply_text(self, text, **kwargs):
        self.replies.append(text)


class _Query:
    def __init__(self, data: str):
        self.data = data
        self.message = _Message()

    async def answer(self):
        return None

    async def edit_message_reply_markup(self, reply_markup=None):
        return None


def _update(action: str = "ok"):
    query = _Query(f"kium_paper:{action}:{UID}:{WEEK}")
    return SimpleNamespace(
        update_id=9001,
        callback_query=query,
        effective_user=SimpleNamespace(id=UID),
    )


@pytest.fixture
def harness(monkeypatch, tmp_path):
    """슬롯 1개·보유 2종목. 쓰기는 가로채 기록만 한다."""
    state = {
        "cash": 1_000_000.0,
        "positions": [
            {"ticker": "000001", "name": "탈락종목", "avg_price": 1000, "quantity": 100},
            {"ticker": "000002", "name": "유지종목", "avg_price": 2000, "quantity": 50},
        ],
        "prices": {"000001": 950.0, "000002": 2100.0},
        "writes": [],
        "budget_calls": [],
    }

    def fake_write(fn, slot_id, ticker, *args, **kwargs):
        if fn is tb._pdb.record_sell:
            qty, price = args[0], args[1]
            state["writes"].append(("sell", ticker, qty, price, kwargs.get("notes", "")))
            state["cash"] += qty * price
            state["positions"] = [
                p for p in state["positions"] if p["ticker"] != ticker]
        else:
            state["writes"].append(("buy", ticker, *args))

    def fake_budget(cash, positions, new_names, *, source=""):
        state["budget_calls"].append(
            {"cash": cash, "tickers": sorted(p["ticker"] for p in positions)})
        return 0.0, {}

    monkeypatch.setattr(tb, "_PRIVATE_PAPER_WRITE_EXECUTOR", None)
    monkeypatch.setattr(tb, "ALLOWED_IDS", {UID})
    # 승인 대기는 디스크에도 남는다(2026-11-12) — 운영 상태 파일을 건드리지 않게 돌린다.
    monkeypatch.setattr(tb, "APPROVAL_PENDING_FILE", tmp_path / "approval_pending.json")
    monkeypatch.setattr(tb, "REBALANCE_PENDING_FILE", tmp_path / "quant_pending.json")
    monkeypatch.setattr(tb, "_list_runtime_paper_slots", lambda: [
        {"id": 2, "name": "키움", "current_capital": state["cash"]}])
    monkeypatch.setattr(
        tb, "_list_runtime_paper_positions",
        lambda slot=None: [dict(p) for p in state["positions"]])
    monkeypatch.setattr(
        tb, "_runtime_paper_slot_summary",
        lambda slot_id: {"id": slot_id, "current_capital": state["cash"]})
    monkeypatch.setattr(
        tb, "_get_realtime_price", lambda ticker: state["prices"].get(ticker))
    monkeypatch.setattr(tb, "_direct_paper_write", fake_write)
    monkeypatch.setattr(tb, "_equity_budget", fake_budget)
    # 신규 진입은 이 시험의 대상이 아니다 — 청산·예산까지만 본다.
    monkeypatch.setattr(tb, "_slot_hard_stop_reason", lambda name: "시험용 차단")
    monkeypatch.setattr(tb, "_equity_block_line", lambda budget: None)
    # 새 Top N: 000002는 유지, 000001은 빠졌다(=교체 대상), 000003은 신규.
    tb._PENDING_APPROVALS.clear()
    tb._pending_put("kium", UID, WEEK, [
        {"ticker": "000002", "name": "유지종목", "current_price": 2050},
        {"ticker": "000003", "name": "신규종목", "current_price": 5000},
    ])
    yield state
    tb._PENDING_APPROVALS.clear()


def _run(update):
    asyncio.run(tb.handle_kium_paper_callback(update, None))
    return "\n".join(update.callback_query.message.replies)


def test_replacement_exit_is_priced_at_the_market_not_at_cost(harness):
    """스캔에서 빠진 종목은 실시세로 판다 — 평균단가(손익 0%)로 채우지 않는다."""
    text = _run(_update())

    sells = [w for w in harness["writes"] if w[0] == "sell"]
    assert [(w[1], w[2], w[3]) for w in sells] == [("000001", 100, 950.0)]
    assert "pnl -5.0%" in sells[0][4]           # 평균 1,000 → 950
    assert "pnl 0.0%" not in sells[0][4]
    assert "@950원" in text and "[교체]" in text


def test_a_position_without_a_quote_is_held_not_sold_at_cost(harness):
    """시세를 못 얻으면 팔지 않는다. 지어낸 가격으로 원장을 채우지 않는다."""
    harness["prices"].pop("000001")

    text = _run(_update())

    assert not [w for w in harness["writes"] if w[0] == "sell"]
    assert "교체청산 보류" in text


def test_a_kept_position_is_stopped_out_on_the_live_price(harness):
    """스캔에 남은 종목의 −7% 손절도 스캔 종가가 아니라 실시세로 본다."""
    harness["prices"]["000002"] = 1800.0        # 평균 2,000 대비 −10%

    _run(_update())

    sold = {w[1]: w[3] for w in harness["writes"] if w[0] == "sell"}
    assert sold == {"000001": 950.0, "000002": 1800.0}


def test_the_budget_sees_the_slot_after_the_exits(harness):
    """예산은 청산 **뒤** 현금·보유로 잡는다. 판 금액이 현금에 들어와 있어야 한다."""
    _run(_update())

    call = harness["budget_calls"][-1]
    assert call["cash"] == 1_000_000.0 + 100 * 950.0
    assert call["tickers"] == ["000002"]         # 판 종목은 보유에서 빠졌다


def test_post_exit_snapshot_degrades_towards_a_smaller_budget(monkeypatch):
    """재조회가 실패해도 예산이 늘어나는 쪽으로는 물러나지 않는다."""
    before = [{"ticker": "A", "quantity": 1}, {"ticker": "B", "quantity": 1}]

    def boom(*args, **kwargs):
        raise RuntimeError("API down")

    monkeypatch.setattr(tb, "_runtime_paper_slot_summary", boom)
    monkeypatch.setattr(tb, "_list_runtime_paper_positions", boom)

    cash, positions = tb._post_exit_snapshot(2, 500.0, before, {"A"})

    assert cash == 500.0                          # 청산 전 현금 — 판 금액은 안 더한다
    assert [p["ticker"] for p in positions] == ["B"]
