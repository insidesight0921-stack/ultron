"""test_entry_stability.py — 진입 조건 안정성 검사 (hermetic, 합성 시계열).

2026-08-29: 실거래 56건을 **아무 의미 없이** 무작위 4분할하니 "최고 그룹"이
절반의 확률로 승률 50%·평균 +17.6%였다(전체 39.3%·+4.5%). 조건이 아무 정보를
담지 않아도 그 정도는 나온다. 그래서 조건 성적을 혼자 보면 안 되고
"같은 개수를 아무 때나 샀으면 얼마였나"와 나란히 놓아야 한다.
"""
from __future__ import annotations

import random

import entry_backtest as eb


def _series(count=6, bars=300, drift=0.0005, vol=0.02, seed=1):
    rng = random.Random(seed)
    out = []
    for _ in range(count):
        px, closes = 10000.0, []
        for _ in range(bars):
            px *= 1 + rng.gauss(drift, vol)
            closes.append(px)
        out.append({"closes": closes, "volumes": None})
    return out


# ─── 음성 대조 ───────────────────────────────────────


def test_the_unconditional_condition_lands_in_the_chance_range():
    """'무조건 진입'은 정의상 시점을 고르지 않는다 — 순열과 같아야 한다.

    이 검사가 여기서 통과를 내면 검사 자체가 고장난 것이다.
    """
    series = _series()
    fn = eb.CONDITIONS["베이스라인(무조건)"]
    b = eb.permuted_baseline(series, fn, trials=60)
    assert b["n"] > 0
    assert b["percentile_of_actual"] < 95


def test_the_baseline_average_is_close_to_the_actual_for_that_condition():
    series = _series()
    fn = eb.CONDITIONS["베이스라인(무조건)"]
    b = eb.permuted_baseline(series, fn, trials=60)
    assert abs(b["actual"] - b["avg_of_avgs"]) < 0.05


# ─── 경계 ────────────────────────────────────────────


def test_no_entries_is_undecidable_not_zero():
    """진입이 없으면 '성적 0'이 아니라 '판정 불가'다."""
    b = eb.permuted_baseline(_series(), lambda f: False, trials=10)
    assert b["n"] == 0 and b["percentile_of_actual"] is None


def test_a_short_series_does_not_crash():
    short = [{"closes": [10000.0] * (eb.MIN_HISTORY + 2), "volumes": None}]
    b = eb.permuted_baseline(short, eb.CONDITIONS["베이스라인(무조건)"], trials=5)
    assert b["trials"] >= 0


def test_the_same_seed_gives_the_same_answer():
    """무작위 검사가 실행마다 결론을 바꾸면 판단 근거가 될 수 없다."""
    series = _series()
    fn = eb.CONDITIONS["베이스라인(무조건)"]
    a = eb.permuted_baseline(series, fn, trials=30, seed=7)
    b = eb.permuted_baseline(series, fn, trials=30, seed=7)
    assert a == b


def test_entry_indices_respect_the_no_reentry_rule():
    """event_study와 같은 규칙이어야 기준선이 같은 조건에서 비교된다."""
    series = _series(count=1)
    closes = series[0]["closes"]
    fn = eb.CONDITIONS["베이스라인(무조건)"]
    idx = eb._entry_indices(closes, None, fn, eb.DEFAULT_HORIZON,
                            eb.DEFAULT_ARM, eb.DEFAULT_DROP)
    stat = eb.event_study(series, fn, eb.DEFAULT_HORIZON)
    assert len(idx) == stat["n"]
    assert idx == sorted(set(idx))          # 중복·역순 없음


# ─── 부트스트랩 ──────────────────────────────────────


def test_bootstrap_win_rates_sum_to_about_one_hundred():
    boot = eb.bootstrap_conditions(_series(), trials=20)
    assert abs(sum(r["win_rate"] for r in boot) - 100.0) < 1.5


def test_bootstrap_is_sorted_by_win_rate():
    boot = eb.bootstrap_conditions(_series(), trials=20)
    assert [r["win_rate"] for r in boot] == sorted(
        (r["win_rate"] for r in boot), reverse=True)


# ─── 표시 ────────────────────────────────────────────


def test_the_report_calls_the_chance_range_what_it_is():
    text = eb.format_stability(
        {"조건A": {"actual": 0.05, "avg_of_avgs": 0.048, "p95": 0.09,
                   "percentile_of_actual": 60.0, "n": 40}}, [])
    assert "우연 범위" in text and "백분위 60" in text


def test_the_report_marks_a_condition_that_clears_the_baseline():
    text = eb.format_stability(
        {"조건B": {"actual": 0.20, "avg_of_avgs": 0.02, "p95": 0.09,
                   "percentile_of_actual": 99.0, "n": 40}}, [])
    assert "기준선 초과" in text


def test_a_condition_without_a_sample_says_so():
    text = eb.format_stability({"조건C": {"n": 0, "percentile_of_actual": None}}, [])
    assert "판정 불가" in text


# ─── 음성 대조가 검사의 결함을 잡아낸 사례 (2026-08-29) ─
#
# 첫 구현은 무작위 시점 k개를 뽑아 **독립적으로** 시뮬레이션했다. 실제 조건은
# 청산할 때까지 다시 사지 않는데 무작위 쪽은 상승 구간의 여러 시점을 겹쳐 담을
# 수 있어 기준선이 유리해졌다. 실데이터에서 `베이스라인(무조건)`이 백분위 0으로
# 나와 들켰다 — 정의상 기준선과 같아야 하는 조건이었다.


def test_ties_are_counted_as_half():
    """기준선과 **정확히 같은 값**이면 백분위 50이다(mid-p).

    동률을 절반으로 세지 않으면 0이 되어 '우연보다 나쁨'으로 읽힌다. 가격이 전혀
    움직이지 않는 시세는 날짜를 어떻게 섞어도 같은 시세라, 모든 시행이 동률이다.
    """
    flat = [{"closes": [10000.0] * 200, "volumes": None} for _ in range(3)]
    b = eb.permuted_baseline(flat, eb.CONDITIONS["베이스라인(무조건)"], trials=20)
    assert b["percentile_of_actual"] == 50.0


def test_the_baseline_uses_the_same_no_reentry_rule():
    """양쪽에 같은 규칙이 적용돼야 공정한 비교다 — 기준선도 `event_study`를 탄다."""
    import inspect
    src = inspect.getsource(eb.permuted_baselines)
    assert "event_study(" in src
    assert "_returns_at" not in src


def test_the_baseline_enters_about_as_often_as_the_condition():
    """기준선이 실제보다 훨씬 자주 진입하면 평균의 분산이 줄어 귀무분포가 좁아진다.

    2026-11-12 이전 구현은 1.7~4.6배 자주 진입했다.
    """
    series = _series(count=12)
    b = eb.permuted_baseline(series, eb.CONDITIONS["신고가돌파"], trials=20)
    assert 0.7 <= b["entry_ratio"] <= 1.3
    assert b["method"] == "shuffled_days"


# ─── 검사 자체의 오탐률 (2026-11-12) ─────────────────
#
# 음성 대조(`베이스라인(무조건)`)는 통과하는데 검사는 고장나 있었다. 무조건 진입은
# 시점을 고르지 않으므로, **시점을 고르는 조건에서만 생기는 결함**을 못 잡는다.
# 그래서 "정보가 없는 시세에 실제 조건을 돌렸을 때 유의로 나오는 비율"을 직접 잰다.


def _market_world(seed, stocks=24, bars=200):
    """공통 시장 요인 + 종목 잡음. 과거가 미래를 말해 주지 않는다(엣지 0)."""
    rng = random.Random(seed)
    market = [rng.gauss(0.0004, 0.010) for _ in range(bars)]
    out = []
    for _ in range(stocks):
        beta, px, closes = rng.uniform(0.6, 1.4), 10000.0, []
        for day in range(bars):
            px *= 1 + beta * market[day] + rng.gauss(0, 0.018)
            closes.append(px)
        out.append({"closes": closes, "volumes": None})
    return out


def test_a_condition_with_no_information_is_rarely_called_significant():
    """**엣지가 없는데 백분위가 양 극단으로 가는 비율**이 우연 수준이어야 한다.

    정상이면 ≥95와 ≤5를 합쳐 약 10%다. 예전 구현은 같은 설정에서 58~67%였다 —
    `CONDITION_REVIEW`의 0/100 백분위가 판정이 아니었다는 뜻이다.
    상태에 따라 켜지는 조건(역추세·정배열)이 가장 까다롭다: 진입 수가 결과에
    달려 있어, 신호만 옮기는 기준선으로는 한쪽으로 쏠린다.
    """
    conds = {k: eb.CONDITIONS[k] for k in ("신고가돌파", "역추세", "정배열")}
    worlds, extreme, total = 20, 0, 0
    for seed in range(worlds):
        result = eb.permuted_baselines(_market_world(4000 + seed), conds, trials=40)
        for b in result.values():
            if b["percentile_of_actual"] is None:
                continue
            total += 1
            extreme += b["percentile_of_actual"] >= 95 or b["percentile_of_actual"] <= 5
    assert total >= 50
    assert extreme / total <= 0.25          # 기대 약 0.10 — 표본 60개의 여유


def test_shuffling_days_keeps_each_stock_and_the_cross_section():
    """섞는 것은 시간 순서뿐이다 — 종목별 수익률 집합과 같은 날의 짝은 그대로다."""
    world = _market_world(1, stocks=3, bars=80)
    shuffled = eb.shuffled_days(world, random.Random(7))

    def rets(closes):
        return [round(b / a - 1, 10) for a, b in zip(closes, closes[1:])]

    for before, after in zip(world, shuffled):
        assert sorted(rets(before["closes"])) == sorted(rets(after["closes"]))
        assert after["closes"][0] == before["closes"][0]
    # 같은 날의 수익률이 종목들 사이에서 같은 자리에 온다
    pairs_before = set(zip(rets(world[0]["closes"]), rets(world[1]["closes"])))
    pairs_after = set(zip(rets(shuffled[0]["closes"]), rets(shuffled[1]["closes"])))
    assert pairs_before == pairs_after


def test_shuffling_handles_stocks_of_different_lengths():
    world = _market_world(2, stocks=2, bars=120)
    world[1]["closes"] = world[1]["closes"][-70:]          # 늦게 상장한 종목
    shuffled = eb.shuffled_days(world, random.Random(3))
    assert [len(s["closes"]) for s in shuffled] == [120, 70]
