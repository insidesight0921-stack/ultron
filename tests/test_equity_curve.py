"""test_equity_curve.py — 일간 자산곡선(순수) 검증 (hermetic)."""
from __future__ import annotations

import math

import pytest

import equity_curve as ec

CAL = ["20260601", "20260602", "20260603", "20260604", "20260605"]
SEEDS = {"키움": 10_000_000.0, "콴텍": 10_000_000.0}


def _t(side, day, qty=10, price=100_000, ticker="005930", slot="키움", fees=0, tid=1):
    return {"id": tid, "slot_name": slot, "ticker": ticker, "side": side,
            "quantity": qty, "price": price, "fees": fees,
            "executed_at": f"{day[:4]}-{day[4:6]}-{day[6:]} 10:00:00"}


# ─── 재생 ────────────────────────────────────────────


def test_replay_starts_at_the_first_trade_day():
    """거래 전 구간은 수익률 0인 날만 늘려 변동성을 낮추고 샤프를 부풀린다."""
    frames = ec.replay([_t("buy", "20260603")], CAL, SEEDS)
    assert [f["date"] for f in frames] == ["20260603", "20260604", "20260605"]


def test_buy_moves_cash_into_holdings():
    f = ec.replay([_t("buy", "20260601", qty=10, price=100_000, fees=300)],
                  CAL, SEEDS)[0]
    assert f["slots"]["키움"]["cash"] == 10_000_000 - 1_000_300
    assert f["slots"]["키움"]["holdings"] == {"005930": 10}


def test_sell_returns_cash_and_clears_position():
    trades = [_t("buy", "20260601", tid=1), _t("sell", "20260602", price=110_000, tid=2)]
    frames = ec.replay(trades, CAL, SEEDS)
    last = frames[1]["slots"]["키움"]
    assert last["holdings"] == {} and last["cash"] == 10_000_000 - 1_000_000 + 1_100_000


def test_partial_sell_keeps_the_remainder():
    trades = [_t("buy", "20260601", qty=10, tid=1), _t("sell", "20260602", qty=4, tid=2)]
    assert ec.replay(trades, CAL, SEEDS)[1]["slots"]["키움"]["holdings"] == {"005930": 6}


def test_slots_are_independent():
    trades = [_t("buy", "20260601", slot="키움", tid=1),
              _t("buy", "20260601", slot="콴텍", ticker="000660", tid=2)]
    f = ec.replay(trades, CAL, SEEDS)[0]
    assert f["slots"]["키움"]["holdings"] == {"005930": 10}
    assert f["slots"]["콴텍"]["holdings"] == {"000660": 10}


def test_replay_empty_is_safe():
    assert ec.replay([], CAL, SEEDS) == [] and ec.replay([_t("buy", "20260601")], [], SEEDS) == []


# ─── 평가 ────────────────────────────────────────────


def test_mark_adds_cash_and_market_value():
    state = {"cash": 1_000_000, "holdings": {"005930": 10}}
    assert ec.mark(state, {"005930": 120_000}) == (2_200_000, [])


def test_mark_refuses_to_guess_a_missing_price():
    """직전 값으로 메우면 변동성이 줄어 샤프가 부풀고 MDD가 얕아진다."""
    state = {"cash": 0, "holdings": {"005930": 10, "000660": 5}}
    value, missing = ec.mark(state, {"005930": 100_000})
    assert value is None and missing == ["000660"]


def test_mark_ignores_zero_quantity_holdings():
    state = {"cash": 100, "holdings": {"005930": 0}}
    assert ec.mark(state, {}) == (100, [])


# ─── 곡선 ────────────────────────────────────────────


def _series(prices, ticker="005930"):
    return {ticker: dict(zip(CAL, prices))}


def test_build_marks_every_day_when_prices_exist():
    curve = ec.build([_t("buy", "20260601")], CAL, SEEDS,
                     _series([100_000, 110_000, 120_000, 130_000, 140_000]))
    assert curve["n_days"] == 5 and curve["coverage"] == 1.0
    first, last = curve["days"][0], curve["days"][-1]
    assert first["total"] == 20_000_000                      # 시드 그대로
    assert last["total"] == 20_000_000 + 10 * 40_000         # +40,000 × 10주


def test_build_skips_days_without_prices():
    prices = {"005930": {"20260601": 100_000, "20260603": 120_000}}
    curve = ec.build([_t("buy", "20260601")], CAL, SEEDS, prices)
    assert [d["date"] for d in curve["days"]] == ["20260601", "20260603"]
    assert curve["missing_days"] == ["20260602", "20260604", "20260605"]
    assert curve["coverage"] == 0.4


def test_build_reports_which_ticker_is_missing():
    curve = ec.build([_t("buy", "20260601", ticker="999999")], CAL, SEEDS, {})
    assert curve["missing_tickers"] == {"999999": 5} and curve["n_days"] == 0


def test_cash_only_days_need_no_prices():
    """보유가 없으면 가격을 몰라도 자산을 셀 수 있다."""
    trades = [_t("buy", "20260601", tid=1), _t("sell", "20260601", tid=2)]
    curve = ec.build(trades, CAL, SEEDS, {})
    assert curve["n_days"] == 5


# ─── 지표 ────────────────────────────────────────────


def test_daily_returns_skips_zero_denominator():
    assert ec.daily_returns([100, 110]) == [pytest.approx(0.1)]
    assert ec.daily_returns([0, 110]) == []
    assert ec.daily_returns([100]) == []


def test_max_drawdown_sees_intramonth_decline():
    """보유 중 평가손실 — 거래 순서 곡선에서는 보이지 않던 값."""
    assert ec.max_drawdown([100, 120, 90, 130]) == 25.0
    assert ec.max_drawdown([100]) is None


def test_sharpe_annualizes_daily_returns():
    rets = [0.01, -0.005, 0.008, 0.002, -0.003]
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
    expected = round(mean / math.sqrt(var) * math.sqrt(252), 2)
    assert ec.sharpe(rets) == expected


def test_sharpe_subtracts_risk_free_when_given():
    rets = [0.01, -0.005, 0.008, 0.002, -0.003]
    assert ec.sharpe(rets, rf_annual=0.03) < ec.sharpe(rets)


def test_sharpe_none_for_flat_or_short_series():
    assert ec.sharpe([0.01, 0.01, 0.01]) is None      # 표준편차 0
    assert ec.sharpe([0.01]) is None


def test_total_return():
    assert ec.total_return([100, 150]) == 50.0
    assert ec.total_return([0, 150]) is None and ec.total_return([100]) is None


def test_beta_alpha_recovers_a_known_relationship():
    bench = [0.01 * (1 if i % 2 else -1) + 0.001 * i for i in range(40)]
    port = [2 * b for b in bench]                       # 베타 2, 알파 0
    beta, alpha = ec.beta_alpha(port, bench)
    assert beta == 2.0 and abs(alpha) < 1e-6


def test_beta_alpha_needs_enough_days():
    assert ec.beta_alpha([0.01] * 5, [0.01] * 5) == (None, None)


def test_align_matches_dates_not_positions():
    """날짜를 맞추지 않으면 휴장·결측 구간에서 서로 다른 날을 비교하게 된다."""
    days = [{"date": "20260601", "total": 100}, {"date": "20260603", "total": 120}]
    port, marks, dates = ec.align(days, {"20260601": 2000, "20260603": 2100})
    assert dates == ["20260601", "20260603"] and port == [100, 120] and marks == [2000, 2100]


def test_align_drops_days_the_benchmark_lacks():
    days = [{"date": "20260601", "total": 100}, {"date": "20260602", "total": 110}]
    port, marks, dates = ec.align(days, {"20260601": 2000})
    assert dates == ["20260601"] and len(port) == len(marks) == 1


# ─── 종합 판정 ───────────────────────────────────────


def _curve(n=40, growth=0.002):
    days = [{"date": f"d{i:03d}", "total": 100.0 * (1 + growth) ** i} for i in range(n)]
    return {"days": days, "n_days": n, "coverage": 1.0,
            "missing_days": [], "missing_tickers": {}}


def _bench(n=40, growth=0.001):
    return {f"d{i:03d}": 2000.0 * (1 + growth) ** i for i in range(n)}


def test_evaluate_produces_excess_return_and_beta():
    ev = ec.evaluate(_curve(), _bench())
    assert ev["usable"] and ev["n_days"] == 40
    assert ev["port_return"] > ev["bench_return"] > 0
    assert ev["excess_return"] == round(ev["port_return"] - ev["bench_return"], 2)


def test_evaluate_holds_when_too_few_days():
    ev = ec.evaluate(_curve(n=10), _bench(n=10))
    assert not ev["usable"] and "거래일" in ev["reasons"][0]


def test_evaluate_holds_when_coverage_is_thin():
    curve = _curve()
    curve["coverage"] = 0.4
    ev = ec.evaluate(curve, _bench())
    assert not ev["usable"] and any("커버리지" in r for r in ev["reasons"])


def test_evaluate_empty_is_safe():
    ev = ec.evaluate({"days": [], "n_days": 0, "coverage": None,
                      "missing_days": [], "missing_tickers": {}}, {})
    assert ev["n_days"] == 0 and ev["sharpe"] is None


def test_verdict_marks_unusable_as_undecided():
    """표본이 모자라면 '미충족'이 아니라 '판정 불가'다."""
    v = ec.verdict(ec.evaluate(_curve(n=10), _bench(n=10)))
    assert all(c["passed"] is None for c in v)


def test_verdict_checks_direction_per_metric():
    ev = ec.evaluate(_curve(), _bench())
    ev["sharpe"], ev["mdd"], ev["excess_return"], ev["alpha"] = 1.5, 10.0, 5.0, 4.0
    assert all(c["passed"] for c in ec.verdict(ev))
    ev["mdd"] = 20.0                                    # MDD는 작아야 통과
    assert [c["passed"] for c in ec.verdict(ev)] == [True, False, True, True]


def test_verdict_requires_both_alpha_definitions():
    """현금 비중이 높으면 하락장에서 초과수익은 저절로 양수가 된다.

    한쪽만 보면 '시장을 이겼다'는 착시를 통과시킨다. 위험 대비로도 앞섰는지를 함께 본다.
    """
    ev = ec.evaluate(_curve(), _bench())
    ev["sharpe"], ev["mdd"] = 1.5, 10.0
    ev["excess_return"], ev["alpha"] = 5.0, -18.59      # 총액은 앞섰지만 위험 대비 뒤짐
    by_name = {c["name"]: c["passed"] for c in ec.verdict(ev)}
    assert by_name["코스피 대비 초과수익"] is True
    assert by_name["젠센 알파(연환산)"] is False
    assert not all(c["passed"] for c in ec.verdict(ev))


def test_alpha_exactly_zero_does_not_pass():
    ev = ec.evaluate(_curve(), _bench())
    ev["alpha"] = 0.0
    assert {c["name"]: c["passed"] for c in ec.verdict(ev)}["젠센 알파(연환산)"] is False


# ─── 표시 ────────────────────────────────────────────


def test_report_says_when_risk_free_was_not_subtracted():
    text = ec.format_report(ec.evaluate(_curve(), _bench()))
    assert "무위험수익률 미차감" in text


def test_report_names_skipped_days():
    curve = _curve()
    curve["missing_days"] = ["d100", "d101"]
    curve["missing_tickers"] = {"000660": 2}
    text = ec.format_report(ec.evaluate(curve, _bench()))
    assert "건너뛴 날 2일" in text and "직전 값으로 메우지 않았습니다" in text


def test_report_empty_state():
    ev = ec.evaluate({"days": [], "n_days": 0, "coverage": None,
                      "missing_days": [], "missing_tickers": {}}, {})
    assert "평가할 거래일이 없습니다" in ec.format_report(ev)


# ─── 달력 밖 거래 · 시드 기준점 (2026-11-12) ─────────

WEEK = ["20260605", "20260608", "20260609"]          # 금 · (주말) · 월 · 화


def test_a_weekend_trade_lands_on_the_next_trading_day():
    """달력에 없는 날의 거래를 버리면 매수 원가만큼 자산이 부풀어 오른다.

    토요일 매수 20만 → 월요일 매도 18만. 실제 결과는 −2만이다. 예전 재생은 매수를
    버리고 매도 대금만 더해 +18만으로 냈다.
    """
    trades = [_t("buy", "20260605", qty=1, price=50_000, tid=1),
              _t("buy", "20260606", qty=2, price=100_000, ticker="000660", tid=2),
              _t("sell", "20260608", qty=2, price=90_000, ticker="000660", tid=3)]
    frames = ec.replay(trades, WEEK, SEEDS)

    monday = next(f for f in frames if f["date"] == "20260608")["slots"]["키움"]
    assert monday["cash"] == 10_000_000 - 50_000 - 200_000 + 180_000
    assert "000660" not in monday["holdings"]


def test_replay_cash_matches_seed_plus_trades():
    """재생이 끝난 현금 = 시드 + 거래 합. 어긋나면 어떤 거래가 빠진 것이다."""
    import migrate_slot_cash as msc

    trades = [_t("buy", "20260605", qty=3, price=70_000, fees=100, tid=1),
              _t("buy", "20260606", qty=1, price=90_000, fees=50, tid=2),
              _t("sell", "20260607", qty=2, price=80_000, fees=70, tid=3),
              _t("sell", "20260609", qty=1, price=75_000, fees=30, tid=4)]
    final = ec.replay(trades, WEEK, SEEDS)[-1]["slots"]["키움"]["cash"]

    assert final == pytest.approx(msc.expected_cash(SEEDS["키움"], trades))


def test_trades_after_the_calendar_ends_are_counted_not_hidden():
    trades = [_t("buy", "20260605", tid=1), _t("buy", "20260612", tid=2)]
    assert ec.unapplied_trades(trades, WEEK) == 1
    curve = ec.build(trades, WEEK, SEEDS, {"005930": {d: 100_000.0 for d in WEEK}})
    assert curve["unapplied_trades"] == 1


def test_the_curve_is_anchored_at_the_seed():
    """기준점은 시드다 — 첫 거래일 종가가 아니다.

    첫날 100,000원에 10주를 사고 그날 종가가 95,000원이면, 수익률은 시드 대비
    −0.25%다(2천만 중 −5만). 예전에는 첫날 종가에서 시작해 이 손실이 0으로 보였다.
    """
    cal = ["20260601", "20260602", "20260603"]
    series = {"005930": {"20260602": 95_000.0, "20260603": 95_000.0}}
    curve = ec.build([_t("buy", "20260602")], cal, SEEDS, series)

    assert curve["anchored"] is True
    assert curve["days"][0] == {
        "date": "20260601", "slots": dict(SEEDS), "total": sum(SEEDS.values())}
    values = [d["total"] for d in curve["days"]]
    assert ec.total_return(values) == -0.25
    assert ec.max_drawdown(values) == 0.25


def test_no_anchor_when_the_calendar_starts_on_the_first_trade_day():
    curve = ec.build([_t("buy", "20260601")], CAL, SEEDS,
                     {"005930": {d: 100_000.0 for d in CAL}})
    assert curve["anchored"] is False
    assert curve["days"][0]["date"] == "20260601"
