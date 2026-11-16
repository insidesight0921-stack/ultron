"""승인 실행 흐름 한 벌(`rebalance_exec.run_approval`) — 가짜 `Deps`로 **실제로 돌린다.**

**2026-11-12.** 키움·콴텍 승인 콜백은 같은 흐름을 280줄씩 따로 들고 있었고, 고친 것이
한쪽에만 들어갔다(콴텍의 "청산가를 평균단가로 채우지 않는다"·"예산은 청산 뒤
스냅샷"이 키움 복제본에는 없었다). 흐름을 한 벌로 합쳤으므로, 여기 시험은 대부분
**두 전략 모두에** 건다 — 한쪽만 통과하는 일이 없게.
"""
from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace

import pytest

import pending_orders as po
import price_sanity as ps
import rebalance_exec as rx

SLOT = {"id": 2, "name": "시험슬롯", "current_capital": 1_000_000.0}
PERIODS = {"kium": "2026-W46", "quant": "2026-11"}
BOTH = [rx.KIUM, rx.QUANT]


class Rec:
    """콴텍 추천 객체 모양(StockRecommendation). 키움은 dict로 온다."""

    def __init__(self, ticker, name, price):
        self.ticker, self.name, self.current_price = ticker, name, price
        self.composite_score, self.raw_factors, self.z_factors = 1.0, {}, {}


@pytest.fixture
def world(monkeypatch):
    """보유 2종목(탈락·유지) + 새 추천(유지·신규). 바깥일은 전부 기록만 한다."""
    w = SimpleNamespace(
        positions=[
            {"ticker": "000001", "name": "탈락종목", "avg_price": 1000, "quantity": 100},
            {"ticker": "000002", "name": "유지종목", "avg_price": 2000, "quantity": 50},
        ],
        quotes={"000001": 950.0, "000002": 2100.0},      # 청산용 실시세
        live={"000003": 5100.0},                          # 매수용 실시세(폴백 없음)
        cash=1_000_000.0, alloc=1_000_000.0,
        market_open=True, hard_stop=None, over=None, scan_stale=False, fill_stale="",
        sells=[], buys=[], queued=[], quote_calls=[], budget_calls=[], notices=[],
        sell_error=None,
    )

    async def paper_sell(**kw):
        if w.sell_error and kw["ticker"] == w.sell_error:
            raise RuntimeError("원장 잠김")
        w.sells.append(kw)
        w.cash += kw["quantity"] * kw["price"]
        w.positions = [p for p in w.positions if p["ticker"] != kw["ticker"]]

    async def paper_buy(**kw):
        w.buys.append(kw)

    def realtime(ticker):
        w.quote_calls.append(ticker)
        return w.quotes.get(ticker)

    def budget(cash, positions, new, source):
        w.budget_calls.append({"cash": cash, "n": len(new), "source": source,
                               "held": sorted(p["ticker"] for p in positions)})
        return w.alloc, {"plan": {}}

    w.deps = rx.Deps(
        list_positions=lambda slot_id: [dict(p) for p in w.positions],
        realtime_price=realtime,
        execution_price=lambda ticker: w.live.get(ticker),
        post_exit_snapshot=lambda slot_id, cash, positions, sold: (
            w.cash, [dict(p) for p in w.positions]),
        equity_budget=budget,
        equity_block_line=lambda b: w.over,
        hard_stop_reason=lambda name: w.hard_stop,
        fill_stale_block=lambda resolved: w.fill_stale,
        apply_second_pass=lambda resolved, alloc, b, source: None,
        now_kst=lambda: datetime(2026, 11, 12, 10, 0),
        paper_sell=paper_sell, paper_buy=paper_buy,
    )
    # 운영 상태 파일·시세 캐시를 건드리지 않는다
    monkeypatch.setattr(po, "is_market_hours", lambda now: w.market_open)
    monkeypatch.setattr(po, "enqueue", lambda orders: w.queued.extend(orders))
    monkeypatch.setattr(ps, "check_batch", lambda items, today: {
        "stale": w.scan_stale, "warnings": [], "hits": []})
    monkeypatch.setattr(ps, "format_block", lambda verdict: "⛔ 스캔가가 오래됐습니다")
    try:
        import trade_analytics

        monkeypatch.setattr(trade_analytics, "load_phase_months",
                            lambda: {"2026-11": "Expansion"})
    except ImportError:
        pass
    return w


def _recs(spec):
    if spec.kind == "quant":
        return [Rec("000002", "유지종목", 2050), Rec("000003", "신규종목", 5000)]
    return [{"ticker": "000002", "name": "유지종목", "current_price": 2050},
            {"ticker": "000003", "name": "신규종목", "current_price": 5000}]


def _run(spec, w, recs=None):
    async def notify(text, **kwargs):
        w.notices.append(text)

    return asyncio.run(rx.run_approval(
        spec, w.deps, recs=recs if recs is not None else _recs(spec), slot=dict(SLOT),
        period=PERIODS[spec.kind], actor_id=1, source_event_id=9001, notify=notify))


# ─── 청산 ────────────────────────────────────────────


@pytest.mark.parametrize("spec", BOTH)
def test_a_dropped_position_is_sold_at_the_market_not_at_cost(world, spec):
    """평균단가로 채우면 손익 0%인 가짜 청산이 원장에 남는다."""
    out = _run(spec, world)

    assert [(s["ticker"], s["quantity"], s["price"]) for s in world.sells] == [
        ("000001", 100, 950.0)]
    assert world.sells[0]["caller"] == spec.caller
    assert world.sells[0]["user_approved"] is True and world.sells[0]["policy_approved"] is False
    assert "@950원" in out.message and "pnl -5.0%" in out.message
    assert out.sold == {"000001"}


@pytest.mark.parametrize("spec", BOTH)
def test_a_position_without_a_quote_is_held_not_sold_at_a_made_up_price(world, spec):
    world.quotes.pop("000001")

    out = _run(spec, world)

    assert world.sells == []
    assert f"{spec.exit_word}청산 보류" in out.message


@pytest.mark.parametrize("spec", BOTH)
def test_one_failed_sell_is_reported_and_the_rest_continue(world, spec):
    world.positions.append(
        {"ticker": "000009", "name": "또탈락", "avg_price": 100, "quantity": 10})
    world.quotes["000009"] = 110.0
    world.sell_error = "000001"

    out = _run(spec, world)

    assert [s["ticker"] for s in world.sells] == ["000009"]
    assert "⚠ 000001 매도 실패: 원장 잠김" in out.message


def test_kium_also_stops_out_a_kept_position_on_the_live_price(world):
    world.quotes["000002"] = 1800.0                    # 평균 2,000 대비 −10%

    out = _run(rx.KIUM, world)

    assert {s["ticker"]: s["price"] for s in world.sells} == {"000001": 950.0, "000002": 1800.0}
    assert "[손절(-10.0%)]" in out.message and "[교체]" in out.message
    assert world.buys and all(b["ticker"] != "000002" for b in world.buys)   # 방금 판 건 다시 안 산다


def test_quant_leaves_kept_positions_alone_and_does_not_even_fetch_their_price(world):
    world.quotes["000002"] = 1.0                       # 폭락처럼 보여도 콴텍은 손대지 않는다

    out = _run(rx.QUANT, world)

    assert world.quote_calls == ["000001"]
    assert [s["ticker"] for s in world.sells] == ["000001"]
    assert "♻️ 유지종목 50주 유지 (평균가 2,000원)" in out.message


def test_exit_item_keys_are_distinct_within_one_approval(world):
    world.positions.append(
        {"ticker": "000009", "name": "또탈락", "avg_price": 100, "quantity": 10})
    world.quotes["000009"] = 110.0

    _run(rx.QUANT, world)

    keys = [s["item_key"] for s in world.sells]
    assert len(keys) == 2 and len(set(keys)) == 2
    assert {s["source_event_id"] for s in world.sells} == {9001}


# ─── 예산 ────────────────────────────────────────────


@pytest.mark.parametrize("spec", BOTH)
def test_the_budget_sees_the_slot_after_the_exits(world, spec):
    """판 금액은 현금에 들어와 있고, 판 종목은 보유에서 빠져 있어야 한다."""
    _run(spec, world)

    call = world.budget_calls[-1]
    assert call["cash"] == 1_000_000.0 + 100 * 950.0
    assert call["held"] == ["000002"]
    assert call["n"] == 1                               # 신규 후보 수(유지 종목은 세지 않는다)
    assert call["source"] == f"{PERIODS[spec.kind]} {spec.label}"


@pytest.mark.parametrize("spec", BOTH)
def test_no_new_names_means_no_budget_and_no_buy(world, spec):
    recs = [r for r in _recs(spec) if rx.attr(r, "ticker") == "000002"]

    _run(spec, world, recs)

    assert world.budget_calls == [] and world.buys == []


# ─── 매수 ────────────────────────────────────────────


@pytest.mark.parametrize("spec", BOTH)
def test_a_new_name_is_bought_at_the_live_price_not_the_scan_price(world, spec):
    out = _run(spec, world)

    buy = world.buys[0]
    assert (buy["ticker"], buy["name"], buy["price"]) == ("000003", "신규종목", 5100.0)
    assert buy["quantity"] == int(1_000_000 // 5100)
    assert buy["item_key"] == "buy-0" and buy["caller"] == spec.caller
    assert buy["notes"].startswith(spec.buy_notes(PERIODS[spec.kind]))
    assert "📥 신규종목(000003)" in out.message and "@5,100원" in out.message
    assert out.bought == ["000003"]


@pytest.mark.parametrize("spec", BOTH)
def test_off_hours_the_order_waits_in_the_queue_instead_of_filling(world, spec):
    world.market_open = False

    _run(spec, world)

    assert world.buys == []
    order = world.queued[0]
    assert (order["ticker"], order["slot"]) == ("000003", "시험슬롯")
    assert order["signal_price"] == 5000.0 and order["alloc"] == 1_000_000.0
    assert order["source"] == f"{PERIODS[spec.kind]} {spec.label}"


@pytest.mark.parametrize("spec", BOTH)
def test_without_a_live_price_the_buy_is_deferred_not_filled_at_the_scan_price(world, spec):
    world.live.clear()

    _run(spec, world)

    assert world.buys == []
    assert [o["ticker"] for o in world.queued] == ["000003"]


@pytest.mark.parametrize("spec", BOTH)
@pytest.mark.parametrize("gate,value,shown", [
    ("hard_stop", "오늘 손실 한도 도달", "🛑 오늘 손실 한도 도달"),
    ("over", "⚖️ 주식 비중 초과", "⚖️ 주식 비중 초과"),
    ("scan_stale", True, "⛔ 스캔가가 오래됐습니다"),
    ("fill_stale", "⛔ 체결가가 오래됐습니다", "⛔ 체결가가 오래됐습니다"),
])
def test_every_gate_blocks_new_buys_but_never_the_exits(world, spec, gate, value, shown):
    setattr(world, gate, value)

    out = _run(spec, world)

    assert world.buys == [] and world.queued == []
    assert [s["ticker"] for s in world.sells] == ["000001"]      # 매도는 그대로 나갔다
    assert shown in out.message


@pytest.mark.parametrize("spec", BOTH)
def test_a_tagging_failure_does_not_block_the_buy(world, spec, monkeypatch):
    """태그는 부가 정보다."""
    import entry_tags

    def boom(*args, **kwargs):
        raise RuntimeError("태그 계산 실패")

    monkeypatch.setattr(entry_tags, "kium_tags", boom)
    monkeypatch.setattr(entry_tags, "quant_tags", boom)

    _run(spec, world)

    assert [b["ticker"] for b in world.buys] == ["000003"]
    assert world.buys[0]["notes"] == spec.buy_notes(PERIODS[spec.kind])


def test_a_failed_buy_is_reported_per_name(world):
    async def refuse(**kw):
        raise RuntimeError("Private write 잠금 — 신규 매수 거부")

    world.deps = rx.Deps(**{**world.deps.__dict__, "paper_buy": refuse})

    out = _run(rx.KIUM, world)

    assert "⚠ 신규종목 매수 실패: Private write 잠금" in out.message


# ─── 보고 ────────────────────────────────────────────


def test_each_strategy_keeps_its_own_wording(world):
    kium = _run(rx.KIUM, world)
    assert world.notices[0] == "⏳ 2026-W46 키움봇 실행 중... (2종목, 자본 1,000,000원)"
    assert kium.message.startswith(
        "✅ 2026-W46 키움봇 paper 완료\n슬롯: 시험슬롯 (1,000,000원 / 2종목)\n\n")
    assert kium.message.endswith("\n\n📊 http://localhost:8080 → 📊 키움봇 신호 탭")
    assert world.sells[0]["notes"] == "[AUTO] 2026-W46 키움봇 청산 (pnl -5.0%)"


def test_quant_wording(world):
    quant = _run(rx.QUANT, world)
    assert world.notices[0] == "⏳ 2026-11 리밸런싱 실행 중... (2종목)"
    assert quant.message.startswith(
        "✅ 2026-11 콴텍봇 paper 리밸런싱 완료\n슬롯: 시험슬롯 (1,000,000원 / 2종목)\n\n")
    assert quant.message.endswith("\n\n📊 http://localhost:8080 → 🌐 콴텍봇 탭")
    assert world.sells[0]["notes"] == "[AUTO] 2026-11 콴텍봇 퇴출청산"


def test_recommendations_restored_from_disk_as_dicts_run_the_same(world):
    """재시작 뒤에는 추천이 객체가 아니라 dict로 돌아온다."""
    recs = [{"ticker": "000002", "name": "유지종목", "current_price": 2050},
            {"ticker": "000003", "name": "신규종목", "current_price": 5000,
             "z_factors": {"momentum": 1.2}}]

    _run(rx.QUANT, world, recs)

    assert [s["ticker"] for s in world.sells] == ["000001"]
    assert [b["ticker"] for b in world.buys] == ["000003"]


def test_a_failed_position_lookup_sells_nothing_and_still_reports(world):
    def down(slot_id):
        raise RuntimeError("API down")

    world.deps = rx.Deps(**{**world.deps.__dict__, "list_positions": down})

    out = _run(rx.QUANT, world)

    assert world.sells == [] and "완료" in out.message
