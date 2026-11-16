"""test_series_cache.py — 신선도 계약 한 곳 + 줄어들지 않는 병합 쓰기.

같은 사고(멈춘 캐시를 현재 값으로 읽기, 짧은 창이 긴 이력을 덮기)가 네 번 났다.
여기서는 그 두 가지가 **한 곳에서** 막히는지만 본다. 네트워크·실제 캐시 없음.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import series_cache as sc


def _write(path: Path, payload) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def _series(dates, closes=None, **extra):
    closes = closes if closes is not None else [float(i + 1) for i in range(len(dates))]
    return {"series": {"date": list(dates), "close": list(closes)}, **extra}


def _days(start: int, n: int) -> list[str]:
    """2025년의 서로 다른 날짜 n개(테스트용 — 2026-11의 새 자료와 겹치지 않게)."""
    return [f"2025{1 + (start + i) // 28:02d}{1 + (start + i) % 28:02d}" for i in range(n)]


# ─── 날짜 ────────────────────────────────────────────


def test_norm_day_accepts_dashed_and_compact_and_rejects_monthly_labels():
    assert sc.norm_day("2026-11-10") == "20261110"
    assert sc.norm_day("20261110") == "20261110"
    assert sc.norm_day("2026-11-10 00:00:00") == "20261110"
    assert sc.norm_day("202610") is None          # 월 단위 — 일 신선도를 못 잰다
    assert sc.norm_day("20261340") is None
    assert sc.norm_day(None) is None


def test_age_and_weekday_lag_count_from_the_last_observation():
    assert sc.age_days("20261106", "20261110") == 4        # 금 → 화
    assert sc.weekday_lag("20261106", "20261110") == 2     # 월·화
    assert sc.weekday_lag("20261110", "20261110") == 0
    assert sc.age_days("garbage", "20261110") is None


# ─── 마지막 관측일은 as_of가 아니다 ───────────────────


def test_last_obs_comes_from_the_date_array_not_from_as_of():
    payload = _series(["20260915", "20260916", "20260917"], as_of="20261008")
    assert sc.last_obs_of(payload) == "20260917"


def test_last_obs_of_a_bare_ohlcv_file_reads_the_top_level_date_array():
    assert sc.last_obs_of({"date": ["20261105", "20261106"], "close": [1, 2]},
                          "ohlcv") == "20261106"


def test_a_series_without_dates_has_no_last_obs_even_when_as_of_is_today():
    """요청일을 관측일로 읽은 것이 이 모듈이 생긴 이유다."""
    assert sc.last_obs_of({"as_of": "20261112", "series": {"close": [1, 2]}}) is None
    assert sc.last_obs_of({"as_of": "20261112", "close": [1, 2]}, "ohlcv") is None


def test_explicit_last_obs_wins_and_snapshots_fall_back_to_as_of():
    assert sc.last_obs_of({"last_obs": "20261109", "as_of": "20261112",
                           "series": {"close": [1]}}) == "20261109"
    assert sc.last_obs_of({"as_of": "20261111", "fundamentals": {}}, "snapshot") == "20261111"


# ─── require_fresh ───────────────────────────────────


def test_a_cache_requested_today_but_stopped_three_weeks_ago_is_not_fresh():
    payload = _series(["20260916", "20260917"], as_of="20261008")
    ok, reason = sc.require_fresh(payload, "index_kospi", "20261008")
    assert not ok
    assert "20260917" in reason and "21일" in reason


def test_friday_data_is_fresh_through_tuesday_and_stale_on_wednesday():
    payload = _series(["20261105", "20261106"])                 # 금요일
    assert sc.require_fresh(payload, "index_kospi", "20261110")[0]      # 화 = 4일
    assert not sc.require_fresh(payload, "index_kospi", "20261111")[0]  # 수 = 5일


def test_missing_payload_and_missing_dates_are_reported_differently():
    assert sc.require_fresh(None, "vix", "20261112") == (False, "캐시 없음")
    ok, reason = sc.require_fresh({"series": {"close": [1.0]}}, "vix", "20261112")
    assert not ok and "기준일 없음" in reason


def test_a_date_in_the_future_is_not_trusted():
    ok, reason = sc.require_fresh(_series(["20261120"]), "vix", "20261112")
    assert not ok and "뒤" in reason


def test_too_few_rows_is_not_fresh_even_when_the_date_is_today():
    payload = _series(_days(0, 4) + ["20261112"])
    ok, reason = sc.require_fresh(payload, "fx", "20261112")
    assert not ok and "최소 21" in reason


def test_a_caller_may_loosen_the_window_for_one_call_only():
    payload = _series(["20261105"])
    assert not sc.require_fresh(payload, "index_kospi", "20261112")[0]
    assert sc.require_fresh(payload, "index_kospi", "20261112", max_age_days=7)[0]
    assert sc.CONTRACTS["index_kospi"]["max_age_days"] == 4


def test_factor_snapshot_freshness_uses_its_trading_day_as_of():
    snap = {"market": "KOSPI", "as_of": "20261001",
            "fundamentals": {f"{i:06d}": {"PBR": 1.0} for i in range(200)},
            "market_caps": {}}
    ok, reason = sc.require_fresh(snap, "factors", "20261112")
    assert not ok and "20261001" in reason
    snap["as_of"] = "20261111"
    assert sc.require_fresh(snap, "factors", "20261112") == (True, "")


def test_unknown_dataset_is_an_error_not_a_silent_pass():
    with pytest.raises(sc.UnknownDataset):
        sc.require_fresh({}, "nope", "20261112")


# ─── load_latest ─────────────────────────────────────


def test_load_latest_picks_the_newest_file_and_reports_both_dates(tmp_path):
    _write(tmp_path / "indices" / "market_index_KOSPI_20261007.json",
           _series(["20260916", "20260917"], index="KOSPI", as_of="20261007"))
    _write(tmp_path / "indices" / "market_index_KOSPI_20261008.json",
           _series(["20260916", "20260917"], index="KOSPI", as_of="20261008"))
    got = sc.load_latest("index_kospi", root=tmp_path)
    assert got["as_of"] == "20261008"          # 요청일
    assert got["last_obs"] == "20260917"       # 관측일 — 이것으로 판정한다
    assert got["rows"] == 2
    assert got["path"].endswith("market_index_KOSPI_20261008.json")


def test_load_latest_falls_back_when_the_newest_file_is_corrupt(tmp_path):
    _write(tmp_path / "vix" / "vix_20261109.json", _series(["20261106", "20261109"]))
    (tmp_path / "vix" / "vix_20261110.json").write_text("{not json", encoding="utf-8")
    assert sc.load_latest("vix", root=tmp_path)["last_obs"] == "20261109"


def test_load_latest_returns_none_when_nothing_is_cached(tmp_path):
    assert sc.load_latest("fx", root=tmp_path) is None


def test_load_latest_reads_a_bare_ohlcv_file_and_does_not_mix_tickers(tmp_path):
    _write(tmp_path / "ohlcv" / "005930_20261112.json",
           {"date": ["20261106", "20261109"], "close": [1.0, 2.0], "volume": [3.0, 4.0]})
    _write(tmp_path / "ohlcv" / "000660_20261112.json",
           {"date": ["20261112"], "close": [9.0]})
    got = sc.load_latest("ohlcv", root=tmp_path, ticker="005930")
    assert got["ticker"] == "005930"
    assert got["as_of"] == "20261112" and got["last_obs"] == "20261109"
    assert got["series"]["close"] == [1.0, 2.0]


def test_load_latest_keeps_universe_markets_apart(tmp_path):
    _write(tmp_path / "universe_KOSPI200_20261110.json", [["005930", "삼성전자"]])
    _write(tmp_path / "universe_KOSPI200+KOSDAQ150_20261111.json",
           [["005930", "삼성전자"], ["196170", "알테오젠"]])
    got = sc.load_latest("universe", root=tmp_path, market="KOSPI200")
    assert got["as_of"] == "20261110" and got["rows"] == 1


def test_load_latest_needs_the_contract_parameter(tmp_path):
    with pytest.raises(ValueError):
        sc.load_latest("ohlcv", root=tmp_path)


def test_load_fresh_hides_a_stale_payload_and_keeps_the_reason(tmp_path):
    _write(tmp_path / "vix" / "vix_20260828.json", _series(["20260827", "20260828"]))
    payload, verdict = sc.load_fresh("vix", "20261026", root=tmp_path)
    assert payload is None
    assert verdict["last_obs"] == "20260828" and "20260828" in verdict["reason"]


def test_cache_root_follows_price_sanity_so_existing_test_patches_keep_working(
        tmp_path, monkeypatch):
    import price_sanity as ps
    monkeypatch.setattr(ps, "_cache_root", lambda: tmp_path)
    _write(tmp_path / "fx" / "usdkrw_20261111.json", _series(["20261111"]))
    assert sc.load_latest("fx")["last_obs"] == "20261111"


# ─── merge_write ─────────────────────────────────────


def test_a_short_window_does_not_overwrite_a_long_history(tmp_path):
    """2026-09-01: 20일 창이 407일 이력을 같은 파일명으로 덮었다."""
    long_days = _days(0, 300)
    _write(tmp_path / "vix" / f"vix_{long_days[-1]}.json", _series(long_days))
    got = sc.merge_write("vix", long_days[-20:], [9.0] * 20, root=tmp_path)
    assert got["status"] == "written" and got["rows"] == 300 and got["added"] == 0
    saved = json.loads(Path(got["path"]).read_text(encoding="utf-8"))
    assert len(saved["series"]["date"]) == 300
    assert saved["series"]["close"][-1] == 9.0          # 같은 날짜는 새 값이 이긴다
    assert saved["series"]["close"][0] == 1.0           # 옛 이력은 그대로


def test_a_new_file_name_does_not_shadow_the_long_history(tmp_path):
    """2026-09-09~: 3개월 창이 502일 원/달러 이력을 **새 파일로 가렸다.**"""
    long_days = _days(0, 300)
    _write(tmp_path / "fx" / f"usdkrw_{long_days[-1]}.json", _series(long_days))
    got = sc.merge_write("fx", ["20261110", "20261111"], [1450.0, 1455.0],
                         root=tmp_path, meta={"pair": "USD/KRW"})
    assert Path(got["path"]).name == "usdkrw_20261111.json"
    latest = sc.load_latest("fx", root=tmp_path)
    assert latest["rows"] == 302 and latest["last_obs"] == "20261111"
    assert latest["pair"] == "USD/KRW" and latest["as_of"] == "20261111"


def test_an_already_shadowed_history_is_recovered_on_the_next_write(tmp_path):
    """실제 캐시 상태: 502일 파일 뒤에 69일짜리 최신 파일이 열 개 쌓여 있다."""
    long_days = _days(0, 300)
    _write(tmp_path / "fx" / "usdkrw_20260901.json", _series(long_days))
    _write(tmp_path / "fx" / "usdkrw_20261103.json",
           _series(["20261102", "20261103"], [1440.0, 1441.0]))
    got = sc.merge_write("fx", ["20261111"], [1455.0], root=tmp_path)
    assert got["status"] == "written"
    assert got["rows"] == 303 and got["rows_before"] == 2
    assert sc.load_latest("fx", root=tmp_path)["rows"] == 303


def test_a_replacing_write_that_would_shrink_the_series_is_refused(tmp_path):
    long_days = _days(0, 300)
    path = _write(tmp_path / "vix" / f"vix_{long_days[-1]}.json", _series(long_days))
    before = path.read_text(encoding="utf-8")
    got = sc.merge_write("vix", long_days[-20:], [9.0] * 20, root=tmp_path, merge=False)
    assert got["status"] == "kept_longer"
    assert got["rows"] == 300 and got["added"] == 0
    assert path.read_text(encoding="utf-8") == before


def test_an_empty_fetch_writes_nothing(tmp_path):
    path = _write(tmp_path / "vix" / "vix_20261110.json", _series(["20261110"]))
    before = path.read_text(encoding="utf-8")
    got = sc.merge_write("vix", [], [], root=tmp_path)
    assert got["status"] == "empty"
    assert path.read_text(encoding="utf-8") == before
    assert sc.merge_write("vix", ["20261111"], [float("nan")], root=tmp_path)["status"] == "empty"


def test_a_corrupt_existing_file_does_not_block_the_new_data(tmp_path):
    (tmp_path / "vix").mkdir(parents=True)
    (tmp_path / "vix" / "vix_20261110.json").write_text("{broken", encoding="utf-8")
    got = sc.merge_write("vix", ["20261111"], [19.5], root=tmp_path)
    assert got["status"] == "written" and got["rows"] == 1


def test_merge_write_stores_last_obs_and_leaves_no_temp_file(tmp_path):
    got = sc.merge_write("vix", ["2026-11-09", "2026-11-10"], [19.0, 19.5],
                         root=tmp_path, meta={"index": "VIX", "source": "FRED VIXCLS"})
    saved = json.loads(Path(got["path"]).read_text(encoding="utf-8"))
    assert saved["last_obs"] == saved["as_of"] == "20261110"
    assert saved["series"]["date"] == ["20261109", "20261110"]
    assert saved["source"] == "FRED VIXCLS"
    assert not list((tmp_path / "vix").glob("*.tmp"))


def test_merge_write_is_only_for_series_shaped_datasets(tmp_path):
    with pytest.raises(ValueError):
        sc.merge_write("factors", ["20261111"], [1.0], root=tmp_path, market="KOSPI")


# ─── 종목 일봉 커버리지 ──────────────────────────────


def test_coverage_counts_by_the_last_bar_not_by_the_file_name(tmp_path):
    """파일명은 오늘인데 봉이 3주 전에 멈춘 종목은 '있음'이 아니다."""
    d = tmp_path / "ohlcv"
    _write(d / "000001_20261112.json", {"date": ["20261111"], "close": [1.0]})
    _write(d / "000002_20261112.json", {"date": ["20261020"], "close": [1.0]})   # 멈춤
    _write(d / "000003_20261112.json", {"close": [1.0]})                        # 날짜 없음
    got = sc.ohlcv_coverage(["000001", "000002", "000003", "000004"], "20261112",
                            root=tmp_path)
    assert (got["fresh"], got["stale"], got["undated"], got["missing"]) == (1, 1, 1, 1)
    assert got["coverage"] == 0.25
    assert got["oldest"] == "20261020" and got["newest"] == "20261111"
    assert any("000002(20261020)" in e for e in got["examples"])


def test_coverage_uses_each_tickers_newest_file(tmp_path):
    d = tmp_path / "ohlcv"
    _write(d / "000001_20261102.json", {"date": ["20261102"], "close": [1.0]})
    _write(d / "000001_20261109.json", {"date": ["20261109"], "close": [1.0]})
    got = sc.ohlcv_coverage(["000001"], "20261112", root=tmp_path)
    assert got["fresh"] == 1 and got["newest"] == "20261109"


def test_coverage_of_an_empty_universe_is_unknown_not_100_percent(tmp_path):
    assert sc.ohlcv_coverage([], "20261112", root=tmp_path)["coverage"] is None


# ─── ops_probe 행 ────────────────────────────────────


def test_probe_rows_are_generated_from_the_contract_table():
    rows = {r["name"]: r for r in sc.probe_items()}
    assert rows["팩터 스냅샷 KOSPI"]["max_lag"] == sc.CONTRACTS["factors"]["probe_max_lag"]
    assert rows["원/달러 이력"]["max_lag"] == sc.CONTRACTS["fx"]["probe_max_lag"]
    assert rows["universe KOSPI200"]["params"] == {"market": "KOSPI200"}
    cov = rows["종목 일봉 커버리지(KOSPI200)"]
    assert cov["kind"] == "ohlcv_coverage"
    assert cov["min_coverage"] == sc.CONTRACTS["ohlcv"]["min_coverage"]


def test_every_contract_names_where_it_lives_and_how_old_is_too_old():
    for name, c in sc.CONTRACTS.items():
        assert c["shape"] in {"series", "ohlcv", "snapshot", "list"}, name
        assert c["max_age_days"] > 0 and c["probe_max_lag"] > 0, name
        assert "*" in c["glob"], name
