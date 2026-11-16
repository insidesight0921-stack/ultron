"""test_condition_review.py — 조건 심사 결과가 화면까지 가는지 (hermetic).

2026-11-12 재측정: **전체 기간을 통과한 조건이 없다.** 관찰·보류 등급이 모두 비어 있다.

직전 표(08-31)는 신고가돌파·역추세를 백분위 100으로 "보류"에 뒀는데, 그 백분위를 낸
검사가 고장나 있었다 — 엣지가 없는 합성 시세에서도 58~67%가 유의로 나왔다
(`test_entry_stability.py`). 고친 검사로 다시 재니 신고가돌파 70, 역추세 8이다.

조건 이름만 화면에 보이면 "검증된 전략"으로 읽히므로, 근거의 얇음이 같이 따라가야 한다.
"""
from __future__ import annotations

from pathlib import Path

import entry_backtest as eb


# ─── 심사 상태 ───────────────────────────────────────


def test_nothing_is_under_observation_or_on_hold_right_now():
    """빈 등급을 그대로 두는 것이 요점이다.

    전체 기간(백분위 95 이상)을 통과한 조건이 없다. 통과하지 못한 조건을
    '보류'로 올리면 등급이 근거처럼 굳는다.
    """
    live = [k for k, v in eb.CONDITION_REVIEW.items() if v["status"] != "기각"]
    assert live == []


def test_the_two_conditions_the_broken_test_passed_are_no_longer_held():
    """08-31 표가 백분위 100으로 남긴 두 조건은 고친 검사에서 우연 범위다."""
    for name in ("신고가돌파", "역추세"):
        r = eb.CONDITION_REVIEW[name]
        assert r["percentile"] < 95 and r["status"] == "기각"


def test_the_baseline_differs_by_condition():
    """기준선은 "그 조건이 정보 없는 세계에서 내는 성적"이라 조건마다 다르다.

    역추세는 정보가 없어도 건당 +0.88%다(오르면 신호가 꺼지고 내리면 계속 켜져
    있어 진입당 평균이 저절로 오른다). 조건과 무관한 하나의 기준선으로 재면 이
    편향을 조건의 실력으로 읽는다.
    """
    baselines = {v["baseline"] for v in eb.CONDITION_REVIEW.values()}
    assert len(baselines) > 3
    assert eb.CONDITION_REVIEW["역추세"]["baseline"] > eb.CONDITION_REVIEW["정배열"]["baseline"]


def test_the_half_split_gate_requires_both_sides():
    ok = {"halves": (0.01, 0.01), "half_pct": (99, 99)}
    assert eb.half_split_holds(ok) is True
    for bad in ({"halves": (-0.01, 0.01), "half_pct": (99, 99)},
                {"halves": (0.01, 0.01), "half_pct": (94, 99)},
                {"halves": (0.01, 0.01), "half_pct": (99, 94)}):
        assert eb.half_split_holds(bad) is False


def test_halves_are_excess_over_a_period_matched_baseline():
    """원수익을 그대로 담으면 시장 드리프트를 조건의 성적으로 읽는다.

    무작위 기준선이 전반 +2.87% → 후반 +0.67%로 떨어진 구간이라, 원수익끼리
    비교하면 어떤 조건이든 '후반에 약해졌다'로 보인다. 초과수익은 그렇지 않다 —
    부호가 양쪽으로 갈린다.
    """
    halves = [v["halves"] for v in eb.CONDITION_REVIEW.values()]
    assert any(h1 < 0 for h1, _ in halves) and any(h1 > 0 for h1, _ in halves)
    assert all(abs(h) < 0.05 for pair in halves for h in pair)


def test_a_condition_worse_than_random_is_rejected():
    r = eb.CONDITION_REVIEW["과낙폭반등"]
    assert r["status"] == "기각" and r["actual"] < r["baseline"]


def test_a_condition_inside_the_chance_range_is_rejected():
    """백분위가 95 미만이면 우연 범위다."""
    for name in ("정배열", "추세위+눌림", "신고가돌파"):
        r = eb.CONDITION_REVIEW[name]
        assert r["percentile"] < 95 and r["status"] == "기각"


def test_no_condition_passes_both_halves():
    assert not [k for k, v in eb.CONDITION_REVIEW.items() if eb.half_split_holds(v)]


def test_an_unreviewed_condition_says_so():
    assert eb.condition_status("듣도보도못한조건") == "미심사"


# ─── 표시 순서 ───────────────────────────────────────


_HELD = {"status": "보류", "percentile": 100, "bootstrap": 59.0,
         "actual": 0.0179, "baseline": 0.0125,
         "halves": (-0.0046, 0.0069), "half_pct": (0, 100)}


def test_hold_sorts_before_unreviewed_before_rejected(monkeypatch):
    monkeypatch.setitem(eb.CONDITION_REVIEW, "가상보류", dict(_HELD))
    ranks = [eb.condition_rank(c)
             for c in ("가상보류", "듣도보도못한조건", "과낙폭반등")]
    assert ranks == sorted(ranks) and len(set(ranks)) == 3


def test_scan_puts_the_best_surviving_condition_first(monkeypatch):
    """화면에서 기각된 조건이 앞에 오면 안 된다."""
    monkeypatch.setitem(eb.CONDITION_REVIEW, "가상보류", dict(_HELD))
    matched = sorted(["과낙폭반등", "가상보류", "정배열"],
                     key=lambda c: (eb.condition_rank(c), c))
    assert matched[0] == "가상보류" and eb.condition_status(matched[-1]) == "기각"


# ─── 근거 문구 ───────────────────────────────────────


def test_the_note_states_the_thin_edge(monkeypatch):
    """효과 크기를 숨기면 '백분위 100'만 남아 강해 보인다."""
    monkeypatch.setitem(eb.CONDITION_REVIEW, "가상보류", dict(_HELD))
    note = eb.review_note("가상보류")
    assert "+0.54%p" in note and "백분위 100" in note and "1위유지 59%" in note


def test_the_note_flags_the_half_split_flip_with_numbers(monkeypatch):
    """'뒤집힘'만 적으면 얼마나 뒤집혔는지 알 수 없다."""
    monkeypatch.setitem(eb.CONDITION_REVIEW, "가상보류", dict(_HELD))
    note = eb.review_note("가상보류")
    assert "전후반 뒤집힘" in note and "0/100" in note


def test_a_rejected_condition_says_it_lost_to_random():
    assert "무작위보다 나쁨" in eb.review_note("과낙폭반등")
    assert "무작위보다 나쁨" in eb.review_note("하락나이프")


def test_a_condition_rejected_for_being_ordinary_does_not_claim_it_lost():
    """평균이 기준선보다 조금 낮은 것만으로는 '나쁨'이 아니다 — 백분위로 말한다."""
    for name in ("정배열", "추세위+눌림", "역추세"):
        note = eb.review_note(name)
        assert "우연 범위" in note and "무작위보다 나쁨" not in note


# ─── 화면 배선 ───────────────────────────────────────


def _ui():
    from _paper_ui_source import ui_source  # 화면은 paper_ui_static/으로 나왔다(2026-11-12)
    return ui_source()


def test_the_scan_result_carries_the_review():
    src = (Path(__file__).resolve().parents[1] / "scripts"
           / "entry_backtest.py").read_text(encoding="utf-8")
    body = src[src.index("def scan_signals("):]
    body = body[:body.index("\ndef ", 10)]
    assert '"review":' in body and '"best_status":' in body


def test_the_screen_shows_the_status_per_condition():
    assert "it.review" in _ui()


def test_the_screen_says_it_is_observation_not_adoption():
    ui = _ui()
    assert "채택이 아니라 관찰" in ui


def test_the_screen_says_the_observation_grade_is_empty():
    """'관찰 등급이 있다'로 읽히면 비어 있다는 사실이 사라진다."""
    ui = _ui()
    assert "관찰·보류 등급이 모두 비어 있습니다" in ui
    assert "전체 기간을 통과한 조건이" in ui


def test_the_screen_admits_the_previous_table_was_misread():
    """틀린 표를 조용히 갈아치우면 같은 오독이 다시 나온다.

    2026-11-12: 직전 표의 백분위 100은 고장난 검사가 낸 값이었다 — 그 사실을 적는다.
    """
    ui = _ui()
    assert "검사가 고장나 있었습니다" in ui and "58~67%" in ui


def test_the_screen_states_how_much_evidence_would_be_needed():
    """'언제쯤 알 수 있나'를 안 적으면 보류가 무기한 근거처럼 굳는다."""
    ui = _ui()
    assert "809건" in ui and "3.7년" in ui
