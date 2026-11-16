"""test_proxy_indicators.py — 실시간 대리 지표(순수) 검증 (hermetic, 네트워크 없음)."""
from __future__ import annotations

import proxy_indicators as pi


def _series(n, start=2500.0, step=1.0):
    return [start + step * i for i in range(n)]


# ─── 이동평균·기울기 ─────────────────────────────────


def test_moving_average_needs_a_full_window():
    assert pi.moving_average([1, 2, 3], 5) is None
    assert pi.moving_average([1, 2, 3, 4], 4) == 2.5


def test_slope_needs_window_plus_lookback():
    """200일선의 20일 전 값을 알려면 220일이 있어야 한다."""
    assert pi.ma_slope_pct(_series(219)) is None
    assert pi.ma_slope_pct(_series(220)) is not None


def test_rising_market_gives_a_positive_slope():
    assert pi.ma_slope_pct(_series(300, step=2.0)) > 0


def test_falling_market_gives_a_negative_slope():
    assert pi.ma_slope_pct(_series(300, step=-2.0)) < 0


def test_flat_market_slope_is_zero():
    assert pi.ma_slope_pct([2500.0] * 300) == 0.0


def test_slope_is_far_slower_than_price():
    """200일선은 가격보다 훨씬 느리다 — 그래서 잡음이 아니라 추세를 본다.

    (처음엔 '급락해도 200일선은 오를 수 있다'로 썼다가 실측에서 틀린 것을 확인했다.
     20일치가 평균 안으로 들어오면 200일선도 실제로 꺾인다. 성질은 '느리다'이지
     '안 꺾인다'가 아니다.)
    """
    closes = _series(280, step=2.0) + [2000.0] * 20
    price_drop = (closes[-1] / closes[-21] - 1) * 100
    slope = pi.ma_slope_pct(closes)
    assert slope < 0
    assert abs(slope) < abs(price_drop) / 5


def test_pct_change():
    assert pi.pct_change([100, 110], 1) == 10.0
    assert pi.pct_change([100], 1) is None
    assert pi.pct_change([0, 110], 1) is None


# ─── 방향 판정 ───────────────────────────────────────


def test_slope_states():
    assert pi.slope_state(1.0) == "risk_on"
    assert pi.slope_state(-1.0) == "risk_off"
    assert pi.slope_state(0.1) == "neutral"
    assert pi.slope_state(None) == "unknown"


def test_weak_won_is_risk_off_not_risk_on():
    """환율은 부호가 뒤집힌다 — 여기서 자주 틀린다."""
    # 여기도 임계값을 박지 않는다(위 test_vix_direction_is_inverted 주석 참조).
    move = pi._param("fx.move", pi.FX_MOVE_PCT)
    assert pi.fx_state(move + 1) == "risk_off"   # 환율 상승 = 원화 약세
    assert pi.fx_state(-(move + 1)) == "risk_on"
    assert pi.fx_state(move / 2) == "neutral"
    assert pi.fx_state(None) == "unknown"


def test_foreign_flow_direction():
    assert pi.flow_state(1000) == "risk_on"
    assert pi.flow_state(-1000) == "risk_off"
    assert pi.flow_state(0) == "neutral"
    assert pi.flow_state(None) == "unknown"


def test_vix_direction_is_inverted():
    """**임계값을 박아두지 않는다.**

    2026-09-01에 이 테스트가 `vix_state(22.0) == "neutral"`로 실패했다.
    승인 원장에서 임계값이 18/28 → 15.7/20.6으로 바뀌었기 때문인데, 검사하려던
    것은 '방향이 뒤집혀 있는가'이지 22가 어느 밴드인가가 아니었다. 숫자를
    박아두면 값이 바뀔 때마다 **멀쩡한 코드가 실패**하고, 그걸 몇 번 겪으면
    숫자를 고쳐서 넘기게 된다 — 그때부터 이 테스트는 아무것도 안 지킨다.
    """
    calm, stress = pi._param("vix.calm", pi.VIX_CALM), pi._param(
        "vix.stress", pi.VIX_STRESS)
    assert calm < stress, "임계값 순서가 뒤집혔다"
    assert pi.vix_state(calm - 1) == "risk_on"       # 낮으면 위험선호
    assert pi.vix_state(stress + 1) == "risk_off"    # 높으면 위험회피
    assert pi.vix_state((calm + stress) / 2) == "neutral"
    assert pi.vix_state(None) == "unknown"


# ─── 지표 항목 ───────────────────────────────────────


def test_indicator_marks_availability():
    assert pi.indicator("x", 1.0, "risk_on")["available"] is True
    assert pi.indicator("x", None, "unknown")["available"] is False


# ─── 집계 ────────────────────────────────────────────


def _items(*states):
    return [pi.indicator(f"i{n}", None if s == "unknown" else 1.0, s)
            for n, s in enumerate(states)]


def test_summary_counts_directions():
    s = pi.summarize(_items("risk_on", "risk_on", "risk_off"))
    assert s["counts"]["risk_on"] == 2 and s["lean"] == "위험선호 우세"


def test_summary_reports_a_tie_as_mixed():
    assert pi.summarize(_items("risk_on", "risk_off"))["lean"] == "혼조"


def test_summary_without_any_data_refuses_to_lean():
    s = pi.summarize(_items("unknown", "unknown"))
    assert s["lean"] == "판정 불가" and s["n_available"] == 0


def test_summary_lists_missing_indicators():
    items = [pi.indicator("환율", None, "unknown"), pi.indicator("VIX", 20.0, "neutral")]
    assert pi.summarize(items)["missing"] == ["환율"]


def test_summary_does_not_produce_a_single_blended_number():
    """단위도 신뢰도도 다른 값을 하나로 합치면 어디서 왔는지 알 수 없게 된다."""
    s = pi.summarize(_items("risk_on", "risk_off", "neutral"))
    assert "score" not in s and "weighted" not in s


# ─── 표시 ────────────────────────────────────────────


def test_format_shows_missing_and_says_it_does_not_fill_them():
    snap = {"indicators": [pi.indicator("환율", None, "unknown"),
                           pi.indicator("VIX", 20.0, "neutral", unit="pt")],
            "summary": pi.summarize([pi.indicator("환율", None, "unknown"),
                                     pi.indicator("VIX", 20.0, "neutral")])}
    text = pi.format_snapshot(snap)
    assert "미확보: 환율" in text and "만들어 채우지 않습니다" in text


def test_format_shows_a_dash_for_missing_values():
    snap = {"indicators": [pi.indicator("환율", None, "unknown", unit="원")],
            "summary": pi.summarize([pi.indicator("환율", None, "unknown")])}
    assert "환율: —" in pi.format_snapshot(snap)


def test_format_carries_the_note_about_thresholds_being_hypotheses():
    snap = {"indicators": [], "summary": pi.summarize([])}
    assert "가설" in pi.format_snapshot(snap)


def test_format_marks_vix_as_a_stand_in():
    item = pi.indicator("VIX", 20.0, "neutral", unit="pt",
                        note="VKOSPI 대용. 같은 지표가 아님")
    text = pi.format_snapshot({"indicators": [item], "summary": pi.summarize([item])})
    assert "같은 지표가 아님" in text


# ─── 자격 정보·실패 처리 (2026-08-28) ────────────────
#
# 첫 실행에서 4개 중 1개만 나왔다. ECOS·FRED·KRX 셋 다 ".env에 키가 있는데"
# 미설정으로 실패했다 — launchd·CLI 프로세스가 .env를 읽지 않았기 때문이다.
# 그 위에 float(None) TypeError가 겹쳐 진짜 원인이 가려졌다.

import sys
import types


def _fake_finance(payload):
    mod = types.ModuleType("finance_bot")
    mod.fetch_indicator = lambda name: payload
    return mod


def test_finance_value_reads_the_asof_key(monkeypatch):
    """키 이름은 `asof`다. `date`/`as_of`를 찾다가 기준일이 늘 비어 있었다."""
    monkeypatch.setitem(sys.modules, "finance_bot",
                        _fake_finance({"value": 1385.5, "asof": "2026-08-27"}))
    assert pi._finance_value("USD/KRW") == (1385.5, "2026-08-27")


def test_finance_value_survives_an_error_payload(monkeypatch):
    """fetch_indicator는 실패 시 값 없이 {'error': ...}를 준다 — 이걸 성공으로 보고
    float()에 넣어 TypeError를 냈다. 원인(키 미로딩)이 형변환 오류에 가려졌다."""
    monkeypatch.setitem(sys.modules, "finance_bot",
                        _fake_finance({"key": "fx", "error": "ECOS_API_KEY 미설정"}))
    assert pi._finance_value("USD/KRW") == (None, None)


def test_finance_value_treats_a_null_value_as_missing(monkeypatch):
    monkeypatch.setitem(sys.modules, "finance_bot",
                        _fake_finance({"value": None, "asof": "2026-08-27"}))
    assert pi._finance_value("VIX") == (None, None)


def test_finance_value_does_not_raise_on_a_broken_payload(monkeypatch):
    monkeypatch.setitem(sys.modules, "finance_bot", _fake_finance({"value": "숫자아님"}))
    assert pi._finance_value("VIX") == (None, None)


def test_required_env_lists_every_credential_the_snapshot_uses():
    """키를 하나도 안 넣어도 200일선(로컬 캐시)은 나온다 — 1/4을 보고 '도는구나'
    하고 넘어가지 않도록, 필요한 키를 코드에 명시해 둔다."""
    assert set(pi.REQUIRED_ENV) == {"ECOS_API_KEY", "FRED_API_KEY", "KRX_ID", "KRX_PW"}


def test_format_separates_a_missing_credential_from_a_failed_fetch():
    """'수집 실패'와 '키가 없어 시도조차 못 함'은 고쳐야 할 곳이 다르다."""
    item = pi.indicator("VIX", None, "unknown", unit="pt")
    text = pi.format_snapshot({"indicators": [item],
                               "summary": pi.summarize([item]),
                               "missing_env": ["FRED_API_KEY"]})
    assert "자격 정보 미설정: FRED_API_KEY" in text
    assert "시도 자체를 못 한 것" in text


def test_format_stays_quiet_when_every_credential_is_set():
    item = pi.indicator("VIX", 20.0, "neutral", unit="pt")
    text = pi.format_snapshot({"indicators": [item],
                               "summary": pi.summarize([item]), "missing_env": []})
    assert "자격 정보 미설정" not in text


# ─── 안 도는 가지를 실제로 열었는가 (v3.64) ─────────
#
# `fx_change = None`이 코드에 상수로 박혀 있어 `fx_state`는 줄곧 `unknown`
# 이었다. 임계값이 안 걸린 게 아니라 **계산 자체를 한 적이 없었다.**
# 지표 목록에는 이름이 올라 있어 밖에서는 4개를 보는 것처럼 보였다.


def test_the_change_is_computed_not_hardcoded_to_none():
    """상수 None이 남아 있으면 이 항은 영원히 unknown이다."""
    import ast
    import inspect

    import proxy_indicators as pi

    src = inspect.getsource(pi.snapshot)
    tree = ast.parse(src.lstrip())
    hardcoded = [
        n for n in ast.walk(tree)
        if isinstance(n, ast.Assign)
        and any(getattr(t, "id", "") == "fx_change" for t in n.targets)
        and isinstance(n.value, ast.Constant) and n.value.value is None
    ]
    assert not hardcoded, "fx_change가 다시 상수 None으로 돌아갔다"


def test_a_real_change_produces_a_real_state():
    import proxy_indicators as pi

    closes = [1300.0] * 20 + [1400.0]          # +7.7%
    ch = pi.fx_change_pct(closes)
    assert ch is not None and ch > 2.0
    assert pi.fx_state(ch) == "risk_off"       # 원화 약세 → 위험회피


def test_a_short_series_gives_none_not_zero():
    """0은 '변화 없음'이라는 사실이다 — 모르는 것과 다르다."""
    import proxy_indicators as pi

    assert pi.fx_change_pct([1300.0, 1310.0]) is None
    assert pi.fx_change_pct([]) is None


def test_a_flat_series_gives_zero_not_none():
    """반대로, 진짜 변화가 없는 것은 0으로 말해야 한다."""
    import proxy_indicators as pi

    assert pi.fx_change_pct([1300.0] * 25) == 0.0


def test_a_stale_cache_is_not_used_silently(tmp_path, monkeypatch):
    """낡은 환율로 '원화 강세'라고 말하면 없는 사실이 생긴다."""
    import json

    import price_sanity as ps
    import proxy_indicators as pi

    root = tmp_path / "fx"
    root.mkdir(parents=True)
    (root / "usdkrw_20200101.json").write_text(json.dumps({
        "series": {"date": ["20200101"], "close": [1200.0]}}), encoding="utf-8")
    monkeypatch.setattr(ps, "_cache_root", lambda: tmp_path)
    closes, as_of = pi._fx_series(refresh=False)
    # 갱신을 끄면 캐시를 그대로 준다(호출부가 신선도를 판단할 수 있게).
    assert as_of == "20200101"
    # 갱신을 켜면 낡은 것으로 판정하고 네트워크를 시도한다 — 실패해도
    # 낡은 값을 돌려주지 않는다.
    monkeypatch.setattr(pi, "FX_STALE_DAYS", 1)
    import quant_bot as qb

    def _boom(*a, **k):
        raise RuntimeError("네트워크 없음")

    monkeypatch.setattr(qb, "_fetch_ecos_series_raw", _boom)
    closes2, _ = pi._fx_series(refresh=True)
    assert closes2 == []


# ─── 검증 상태를 지표 옆에 붙인다 (2026-09-02) ──────────

def _snap(names=("코스피 200일선 기울기", "외국인 순매수(5일)")):
    return {"summary": {"lean": "혼조", "n_available": len(names),
                        "n_total": len(names), "missing": [], "counts": {}},
            "indicators": [{"name": n, "value": 1.0, "unit": "%",
                            "state": "risk_on", "as_of": "20260902",
                            "note": "", "available": True} for n in names]}


def test_a_disproven_indicator_is_marked_on_screen():
    """**화면이 지표를 그냥 보여주면 사람은 신호로 읽는다.**

    2026-09-02 실측: 외국인 순매수 2,162건 적중 50.0% vs 기준선 54.7%.
    """
    notes = {"코스피 200일선 기울기": "**예측력 없음**(표본 1490건에서 기준선 미달)",
             "외국인 순매수(5일)": "**예측력 없음**(표본 2162건에서 기준선 미달)"}
    out = pi.format_snapshot(_snap(), notes=notes)
    assert "예측력이 없다고 측정된 지표" in out
    assert out.count("예측력 없음") >= 2


def test_an_unmeasured_indicator_says_so_rather_than_looking_verified():
    out = pi.format_snapshot(_snap(), notes={"코스피 200일선 기울기": "미측정",
                                             "외국인 순매수(5일)": "미측정"})
    assert "[미측정]" in out
    assert "예측력이 없다고 측정된 지표" not in out


def test_the_footer_explains_what_the_bracket_means():
    out = pi.format_snapshot(_snap(), notes={})
    assert "검증 상태" in out and "기준선" in out


def test_a_missing_ledger_does_not_break_the_screen(tmp_path):
    """원장이 없어도 화면은 떠야 한다 — 없으면 미측정이라고 말한다."""
    got = pi.verification_notes(["외국인 순매수(5일)"], ledger=tmp_path / "없음.json")
    assert got == {"외국인 순매수(5일)": "미측정"}


# ─── KOSPI 캐시가 3주 멈췄는데 200일선은 "확보"로 떴다 (2026-10-08) ────


def test_kospi_cache_staleness_rule():
    import proxy_indicators as pi
    assert pi.kospi_cache_is_stale("20260917", today="20261007")
    assert not pi.kospi_cache_is_stale("20261006", today="20261007")
    assert not pi.kospi_cache_is_stale("20261001", today="20261007")   # 6일: 연휴 허용
    assert pi.kospi_cache_is_stale(None, today="20261007")
    assert pi.kospi_cache_is_stale("bad", today="20261007")


def test_a_stale_kospi_cache_yields_no_closes_but_keeps_the_date(tmp_path, monkeypatch):
    import json
    import proxy_indicators as pi
    import price_sanity as ps
    (tmp_path / "indices").mkdir()
    (tmp_path / "indices" / "market_index_KOSPI_20261007.json").write_text(json.dumps({
        "index": "KOSPI", "as_of": "20261007",
        "series": {"date": ["20260916", "20260917"], "close": [6700.0, 6724.34]}}),
        encoding="utf-8")
    monkeypatch.setattr(ps, "_cache_root", lambda: tmp_path)
    closes, as_of = pi._kospi_series(today="20261007")
    assert closes == [] and as_of == "20260917"
    # 음성 대조: 신선하면 그대로 준다
    closes, as_of = pi._kospi_series(today="20260918")
    assert closes == [6700.0, 6724.34] and as_of == "20260917"


def test_snapshot_names_the_indicators_that_carry_risk_information():
    snap = {"summary": {"lean": "혼조", "n_available": 2, "n_total": 2, "missing": []},
            "indicators": [pi.indicator("외국인 순매수(5일)", -1.0, "risk_off"),
                           pi.indicator("VIX", 19.0, "neutral")]}
    notes = {"외국인 순매수(5일)": "**방향 예측력 없음**(표본 2162건에서 기준선 미달) · 위험 정보 있음(…)",
             "VIX": "방향 미검증 · 197건 · 위험 정보 없음(…)"}
    out = pi.format_snapshot(snap, notes=notes)
    assert "다음 날 방향 예측력이 없다고" in out
    assert "ℹ️ 외국인 순매수(5일): risk_off 뒤 변동성이 실제로 컸다" in out
    assert "VIX: risk_off" not in out


# ─── 낡은 값을 현재 값으로 내지 않는다 (2026-11-12, series_cache 계약) ───

def _fx_days(n: int, end: str = "20261111") -> list[str]:
    from datetime import datetime, timedelta
    last = datetime.strptime(end, "%Y%m%d")
    return [(last - timedelta(days=n - 1 - i)).strftime("%Y%m%d") for i in range(n)]


def _fake_ecos(monkeypatch, rows):
    import quant_bot as qb
    monkeypatch.setattr(qb, "_fetch_ecos_series_raw", lambda *a, **k: {"rows": rows})
    monkeypatch.setattr(qb, "_parse_ecos_series", lambda payload: payload["rows"])


def test_an_fx_refresh_merges_into_the_long_history_instead_of_shadowing_it(
        tmp_path, monkeypatch):
    """2026-09-09~11-11: 3개월 창이 새 파일명으로 502일 이력을 가렸다."""
    import json

    import price_sanity as ps
    import proxy_indicators as pi
    import series_cache as sc

    monkeypatch.setattr(ps, "_cache_root", lambda: tmp_path)
    old = _fx_days(400, end="20261020")
    (tmp_path / "fx").mkdir(parents=True)
    (tmp_path / "fx" / "usdkrw_20261020.json").write_text(json.dumps(
        {"series": {"date": old, "close": [1300.0] * 400}}), encoding="utf-8")
    fresh = _fx_days(60, end="20261111")
    _fake_ecos(monkeypatch, [(d, 1350.0) for d in fresh])

    closes, as_of = pi._fx_series(refresh=True, today="20261112")

    assert as_of == "20261111" and len(closes) == 60
    latest = sc.load_latest("fx")
    assert latest["path"].endswith("usdkrw_20261111.json")
    assert latest["rows"] == 400 + 22          # 10-21 ~ 11-11이 새로 붙었다
    assert latest["series"]["date"][0] == old[0]


def test_a_refresh_that_is_still_stale_is_not_presented_as_current(
        tmp_path, monkeypatch):
    """상류가 멈추면 「방금 받았다」는 이유로 묵은 값이 현재 값이 됐다."""
    import price_sanity as ps
    import proxy_indicators as pi

    monkeypatch.setattr(ps, "_cache_root", lambda: tmp_path)
    stuck = _fx_days(60, end="20261001")
    _fake_ecos(monkeypatch, [(d, 1350.0) for d in stuck])

    closes, as_of = pi._fx_series(refresh=True, today="20261112")

    assert closes == []                 # 변화율을 내지 않는다
    assert as_of == "20261001"          # 언제 멈췄는지는 남긴다


def test_a_fresh_fx_cache_is_used_without_touching_the_network(tmp_path, monkeypatch):
    import json

    import price_sanity as ps
    import proxy_indicators as pi
    import quant_bot as qb

    monkeypatch.setattr(ps, "_cache_root", lambda: tmp_path)
    days = _fx_days(30, end="20261110")
    (tmp_path / "fx").mkdir(parents=True)
    (tmp_path / "fx" / "usdkrw_20261110.json").write_text(json.dumps(
        {"series": {"date": days, "close": [1300.0] * 30}}), encoding="utf-8")
    monkeypatch.setattr(qb, "_fetch_ecos_series_raw",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("네트워크 호출")))
    closes, as_of = pi._fx_series(refresh=True, today="20261112")
    assert len(closes) == 30 and as_of == "20261110"


def test_the_change_is_not_measured_across_a_hole_in_the_history():
    import proxy_indicators as pi

    dates = ["20260101", "20260102", "20261109", "20261110", "20261111"]
    tail_d, tail_c = pi.contiguous_tail(dates, [1.0, 2.0, 3.0, 4.0, 5.0])
    assert tail_d == ["20261109", "20261110", "20261111"] and tail_c == [3.0, 4.0, 5.0]
    assert pi.contiguous_tail([], []) == ([], [])


def test_a_stale_live_value_becomes_unknown_and_keeps_its_date():
    import proxy_indicators as pi

    value, why = pi.current_or_unknown(15.2, "2026-08-28", "vix", today="20261026")
    assert value is None and "20260828" in why
    assert pi.current_or_unknown(19.9, "2026-11-09", "vix", today="20261112") == (19.9, "")
    # 값이 애초에 없으면 낡았다는 말도 하지 않는다 — 이유는 조회 실패 쪽에 있다.
    assert pi.current_or_unknown(None, None, "vix", today="20261112") == (None, "")
    # 기준일을 모르는 값은 현재 값이라고 말할 근거가 없다.
    assert pi.current_or_unknown(19.9, None, "vix", today="20261112")[0] is None


def test_the_snapshot_reports_a_stale_vix_and_flow_as_missing(monkeypatch):
    import proxy_indicators as pi

    monkeypatch.setattr(pi.env_config, "ensure_env", lambda keys: [])
    monkeypatch.setattr(pi, "_kospi_series", lambda **k: ([], None))
    monkeypatch.setattr(pi, "_vkospi_latest", lambda **k: (None, None))
    monkeypatch.setattr(pi, "_fx_series", lambda **k: ([], None))
    monkeypatch.setattr(pi, "_finance_value",
                        lambda name: (15.2, "2020-01-02") if name == "VIX" else (None, None))
    monkeypatch.setattr(pi, "_foreign_net", lambda *a, **k: (1234.5, "2020-01-02"))

    snap = pi.snapshot()
    by_name = {i["name"]: i for i in snap["indicators"]}

    for name in ("VIX", "외국인 순매수(5일)"):
        item = by_name[name]
        assert item["value"] is None and item["state"] == "unknown"
        assert item["as_of"] == "2020-01-02"
        assert "낡아 쓰지 않음" in item["note"]
        assert name in snap["summary"]["missing"]


def test_the_foreign_flow_fetch_is_bounded_and_quiet(monkeypatch, capsys):
    """pykrx에는 시간 제한이 없고 로그인 ID를 stdout에 찍는다."""
    import sys
    import threading
    import types

    import pandas as pd

    import proxy_indicators as pi

    release = threading.Event()
    state = {"hang": False}

    def trading_value(start, end, market):
        print("로그인 ID: secret-user")
        if state["hang"]:
            release.wait(30)
        return pd.DataFrame({"외국인합계": [1e8, 2e8, 3e8]},
                            index=pd.to_datetime(["2026-11-09", "2026-11-10", "2026-11-11"]))

    pykrx = types.ModuleType("pykrx")
    pykrx.stock = types.SimpleNamespace(get_market_trading_value_by_date=trading_value)
    monkeypatch.setitem(sys.modules, "pykrx", pykrx)

    assert pi._foreign_net(days=5) == (6.0, "2026-11-11")
    assert "secret-user" not in capsys.readouterr().out

    state["hang"] = True
    monkeypatch.setattr(pi, "FOREIGN_NET_TIMEOUT_SEC", 0.05)
    try:
        assert pi._foreign_net(days=5) == (None, None)      # 멈춰도 돌아온다
    finally:
        release.set()
