"""exit_policy_compare — 정책 시뮬레이션·국면 판정·경로 구성 (순수)."""
from __future__ import annotations

import exit_policy_compare as epc

E = 100.0


def path(*pcts):
    return [E * (1 + p / 100) for p in pcts]


def test_current_policy_takes_profit_at_20_before_trailing():
    r = epc.simulate(path(5, 12, 21, 40, 30), E, take=0.20)
    assert r["reason"] == "익절선" and round(r["ret"], 4) == 0.21 and r["day"] == 2


def test_trail_only_rides_trend_then_exits_on_7pp_giveback():
    # 최고 +40% → +33%에서 7%p 반납
    r = epc.simulate(path(5, 12, 21, 40, 33), E, take=None)
    assert r["reason"] == "트레일링" and round(r["ret"], 4) == 0.33


def test_trailing_needs_arm_10pct():
    # 최고 +8%(arm 미도달) → 반납해도 트레일링 아님, 만기
    r = epc.simulate(path(8, 1, 2), E, take=None)
    assert r["reason"] == "만기"


def test_stop_and_hard_stop_unchanged_across_policies():
    for take in (0.20, None):
        assert epc.simulate(path(-3, -7.5), E, take=take)["reason"] == "손절선"
        assert epc.simulate(path(-13), E, take=take)["reason"] == "급락"


def test_partial_take_half_then_trail_rest():
    # +21%에 절반 확정, 나머지는 +40% 고점 후 +33%에 트레일링 → 0.5*0.21 + 0.5*0.33
    r = epc.simulate(path(5, 21, 40, 33), E, take=None, partial_at=0.20)
    assert r["reason"] == "트레일링+분할" and round(r["ret"], 4) == 0.27


def test_partial_not_reached_behaves_like_trail_only():
    p = path(5, 12, 4)
    assert epc.simulate(p, E, take=None, partial_at=0.20) == epc.simulate(p, E, take=None)


def test_above_ma_uses_only_days_before_entry():
    pairs = [(f"2026{i:04d}", 100.0) for i in range(1, 201)] + [("20260300", 999.0)]
    # 진입일 당일(999)은 보지 않는다 → 200일 모두 100, 마지막=평균 → 위 아님
    assert epc.above_ma(pairs, "20260300") is False
    assert epc.above_ma(pairs[:50], "20260300") is None


def test_policy_selectors():
    base = {"path": path(5, 21, 40, 33), "entry": E}
    kium = dict(base, slot="키움", above_ma=False)
    quantec = dict(base, slot="콴텍", above_ma=True)
    P = epc.POLICIES
    assert P["A_슬롯별"](kium)["reason"] == "트레일링"
    assert P["A_슬롯별"](quantec)["reason"] == "익절선"
    assert P["B_국면별"](quantec)["reason"] == "트레일링"
    assert P["B_국면별"](kium)["reason"] == "익절선"
    assert P["B_국면별"](dict(base, above_ma=None))["reason"] == "익절선"  # 판정불가 → 현행


def test_build_trade_extends_rule_exits_and_caps_rebalance():
    series = [(f"202611{d:02d}", 100.0 + d) for d in range(1, 31)]
    rt = {"buy_at": "2026-11-03 09:30", "sell_at": "2026-11-05 10:00", "cost": 1000.0,
          "qty": 10, "ticker": "X", "slot": "키움", "reason": "익절"}
    t = epc.build_trade(rt, series, [], horizon=10)
    assert len(t["path"]) == 10 and not t["capped"] and t["entry"] == 100.0
    t2 = epc.build_trade(dict(rt, reason="리밸런싱"), series, [], horizon=10)
    assert t2["capped"] and len(t2["path"]) == 3      # 11-03 ~ 11-05
    assert epc.build_trade(dict(rt, cost=0), series, []) is None


def test_matrix_summary_and_stability_shapes():
    trades = [{"path": path(5, 21, 40, 33), "entry": E, "slot": "키움", "above_ma": True},
              {"path": path(-8), "entry": E, "slot": "콴텍", "above_ma": False}] * 3
    m = epc.run_matrix(trades)
    assert set(m) == set(epc.POLICIES)
    s = epc.summarize(m["현행"])
    assert s["n"] == 6 and s["reasons"] == {"익절선": 3, "손절선": 3}
    d = epc.paired_diff(m)["트레일링만"]
    assert d["better"] == 3 and d["same"] == 3
    assert epc.split_halves(trades, m)["usable"]
    wins = epc.bootstrap_wins(m, rounds=50)
    assert abs(sum(wins.values()) - 100) < 0.5
    out = epc.render(trades, m, {"paths": 6, "excluded": 0, "no_price": 0, "capped": 0,
                                 "short": 0, "horizon": 60})
    assert "현행 대비" in out and "200일선" in out


def _verdict_fixture(n_diff, cand_win=True):
    """후보만 갈리는 거래 n_diff건 + 동일 거래 몇 건."""
    up = {"path": path(5, 21, 40, 33), "entry": E, "slot": "키움",
          "above_ma": True if cand_win else False}
    same = {"path": path(-8), "entry": E, "slot": "콴텍", "above_ma": False}
    return [up] * n_diff + [same] * 4


def test_adoption_not_met_with_few_differing_trades():
    trades = _verdict_fixture(3)
    v = epc.adoption_verdict(trades, epc.run_matrix(trades), rounds=50)
    assert not v["met"]
    assert v["checks"][0][3] is False          # 갈린 거래 3건 < 20


def test_adoption_met_only_when_all_checks_pass():
    # 후보가 이기는 거래를 앞뒤에 고르게 → 전·후반 모두 후보, 재표집도 후보 우세
    up = {"path": path(5, 21, 40, 33), "entry": E, "slot": "콴텍", "above_ma": True}
    same = {"path": path(-8), "entry": E, "slot": "콴텍", "above_ma": False}
    trades = [up, same] * 25
    m = epc.run_matrix(trades, {k: epc.POLICIES[k] for k in ("현행", "B_국면별")})
    v = epc.adoption_verdict(trades, m, rounds=200)
    assert v["met"], v["checks"]
    assert "기준 충족" in epc.render_verdict(v)
    assert "자동 적용 안 함" in epc.telegram_summary(v, {"paths": 50, "horizon": 60}, "2026-07-23")


def test_adoption_criteria_are_pre_registered_constants():
    assert (epc.ADOPTION_CANDIDATE, epc.ADOPTION_MIN_DIFF_TRADES, epc.ADOPTION_MIN_BOOT_PCT) == \
        ("B_국면별", 20, 70.0)
