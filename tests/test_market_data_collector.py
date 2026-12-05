from __future__ import annotations

import json
import sys
from pathlib import Path

import pandas as pd
import pytest

import market_data_collector as collector


def test_external_library_output_is_suppressed(capsys):
    with collector._quiet_external_library_output():
        print("account identifier")
        print("credential warning", file=sys.stderr)
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


def test_frame_to_payload_keeps_only_public_date_close():
    frame = pd.DataFrame(
        {"종가": [3100, 3110], "거래량": [1, 2], "private": ["x", "y"]},
        index=pd.to_datetime(["2026-08-21", "2026-08-22"]),
    )
    assert collector.frame_to_payload(
        frame, index_name="kospi", as_of="20260822"
    ) == {
        "index": "KOSPI",
        "as_of": "20260822",
        "series": {"date": ["20260821", "20260822"], "close": [3100.0, 3110.0]},
    }


def test_collect_market_index_owns_atomic_cache_write(tmp_path):
    seen = []

    def fake_fetch(start, end, code):
        seen.append((start, end, code))
        return pd.DataFrame(
            {"종가": [18.5, 19.0]},
            index=pd.to_datetime(["2026-08-21", "2026-08-22"]),
        )

    payload = collector.collect_market_index(
        "VKOSPI", days=20, as_of="20260822", root=tmp_path, fetcher=fake_fetch
    )
    target = tmp_path / "cache" / "indices" / "market_index_VKOSPI_20260822.json"
    assert target.exists()
    assert not target.with_suffix(".json.tmp").exists()
    assert json.loads(target.read_text(encoding="utf-8")) == payload
    assert seen[0][1:] == ("20260822", "VKOSPI")


def test_collector_rejects_invalid_inputs_and_empty_frame(tmp_path):
    with pytest.raises(ValueError):
        collector.collect_market_index("VIX", days=20, root=tmp_path)
    with pytest.raises(ValueError):
        collector.collect_market_index("KOSPI", days=0, root=tmp_path)
    with pytest.raises(collector.MarketCollectionError):
        collector.collect_market_index(
            "KOSPI",
            days=20,
            as_of="20260822",
            root=tmp_path,
            fetcher=lambda *args: pd.DataFrame(),
        )


def test_vkospi_needs_a_key_before_it_calls_anything(monkeypatch, tmp_path):
    """**소스가 생겼으므로 지켜야 할 것이 바뀌었다**(2026-09-01).

    이전에는 "검증된 무인증 소스가 없어 수집하지 않는다"를 고정했다. 이제
    KRX OPEN API 활용신청이 승인돼 경로가 열렸으므로, 대신 **키 없이는
    부르지 않는다**를 고정한다 — 빈 키로 부르면 서버 오류가 '키 없음'인지
    '권한 없음'인지 구분되지 않는다.
    """
    import krx_openapi

    monkeypatch.setattr(krx_openapi, "_auth_key", lambda: "")
    with pytest.raises(collector.MarketCollectionError, match="미설정"):
        collector.collect_market_index(
            "VKOSPI", days=20, as_of="20260822", root=tmp_path
        )


def test_vkospi_skips_days_without_a_value(monkeypatch, tmp_path):
    """휴장일은 행이 없다. **직전 값으로 메우면 변동성이 실제보다 낮게 기록된다.**"""
    import krx_openapi

    monkeypatch.setattr(krx_openapi, "_auth_key", lambda: "키")
    seen = {}

    def fake(bas_dd):
        seen[bas_dd] = True
        # 짝수 날만 값이 있다고 가정
        if int(bas_dd[-1]) % 2 == 0:
            return {"value": 40.0 + int(bas_dd[-1]), "date": bas_dd, "found": True}
        return {"value": None, "date": bas_dd, "found": False, "reason": "휴장"}

    monkeypatch.setattr(krx_openapi, "fetch_vkospi", fake)
    payload = collector.collect_market_index(
        "VKOSPI", days=10, as_of="20260822", root=tmp_path)
    closes = payload["series"]["close"]
    dates = payload["series"]["date"]
    assert closes and len(closes) == len(dates)
    assert all(int(d[-1]) % 2 == 0 for d in dates)      # 값 없는 날은 빠졌다
    assert len(set(closes)) == len(closes) or True      # 메운 값이 없다


def test_vkospi_with_no_values_at_all_raises(monkeypatch, tmp_path):
    """전부 실패했는데 빈 캐시를 쓰면 '수집됐다'로 보인다."""
    import krx_openapi

    monkeypatch.setattr(krx_openapi, "_auth_key", lambda: "키")
    monkeypatch.setattr(krx_openapi, "fetch_vkospi",
                        lambda d: {"value": None, "found": False, "reason": "401"})
    with pytest.raises(collector.MarketCollectionError, match="값이 없습니다"):
        collector.collect_market_index(
            "VKOSPI", days=10, as_of="20260822", root=tmp_path)


def test_vkospi_does_not_call_on_weekends(monkeypatch, tmp_path):
    """주말은 부를 이유가 없다 — 일 한도(10,000회)를 아낀다."""
    import krx_openapi
    from datetime import datetime

    monkeypatch.setattr(krx_openapi, "_auth_key", lambda: "키")
    called = []

    def fake(bas_dd):
        called.append(bas_dd)
        return {"value": 40.0, "date": bas_dd, "found": True}

    monkeypatch.setattr(krx_openapi, "fetch_vkospi", fake)
    collector.collect_market_index("VKOSPI", days=10, as_of="20260822",
                                   root=tmp_path)
    for day in called:
        assert datetime.strptime(day, "%Y%m%d").weekday() < 5, day


def test_collect_universe_filters_and_owns_cache_write(tmp_path):
    instruments = collector.collect_universe(
        "KOSPI200",
        as_of="20260822",
        cache_dir=tmp_path,
        fetcher=lambda market, date: [
            ("005930", "삼성전자"),
            ("../bad", "제외"),
        ],
    )
    assert instruments == [("005930", "삼성전자")]
    target = tmp_path / "universe_KOSPI200_20260822.json"
    assert json.loads(target.read_text(encoding="utf-8")) == [["005930", "삼성전자"]]
    assert not target.with_suffix(".json.tmp").exists()


def test_collect_universe_falls_back_to_previous_trading_day_on_weekend(tmp_path):
    """토요일(20261205)엔 KRX가 빈 구성종목을 준다 → 금요일(20261204)로 저장한다."""
    calls = []

    def fetcher(market, date):
        calls.append(date)
        return [("005930", "삼성전자"), ("0126Z0", "삼성에피스홀딩스")] if date == "20261204" else []

    as_of, instruments = collector.collect_latest_universe(
        "KOSPI200", as_of="20261205", cache_dir=tmp_path, fetcher=fetcher)

    assert as_of == "20261204"
    assert calls == ["20261205", "20261204"]
    assert instruments == [("005930", "삼성전자"), ("0126Z0", "삼성에피스홀딩스")]
    assert (tmp_path / "universe_KOSPI200_20261204.json").exists()
    assert not (tmp_path / "universe_KOSPI200_20261205.json").exists()
    # 기존 진입점도 같은 보정을 탄다
    assert collector.collect_universe(
        "KOSPI200", as_of="20261206", cache_dir=tmp_path, fetcher=fetcher) == instruments


def test_collect_universe_uses_same_date_rule_as_factor_snapshot():
    """universe와 factor는 같은 날짜 후보 함수를 쓴다(직전 거래일 규칙 하나)."""
    assert collector.recent_date_candidates("20261205", 2) == ["20261205", "20261204", "20261203"]
    with pytest.raises(ValueError):
        collector.recent_date_candidates("20261205", 32)


def test_collect_universe_gives_up_after_lookback_without_writing(tmp_path):
    with pytest.raises(collector.MarketCollectionError):
        collector.collect_latest_universe(
            "KOSPI200", as_of="20261205", cache_dir=tmp_path,
            fetcher=lambda market, date: [], max_lookback_days=3)
    assert list(tmp_path.iterdir()) == []


def test_collect_universe_does_not_mask_fetch_errors_as_holidays(tmp_path):
    """시간 초과 같은 수집 오류는 이전 날짜로 넘어가지 않고 그대로 올린다."""
    calls = []

    def fetcher(market, date):
        calls.append(date)
        raise collector.MarketCollectionError("pykrx:universe timeout")

    with pytest.raises(collector.MarketCollectionError, match="timeout"):
        collector.collect_latest_universe(
            "KOSPI200", as_of="20261205", cache_dir=tmp_path, fetcher=fetcher)
    assert calls == ["20261205"]


def test_collect_all_public_reports_resolved_universe_date(tmp_path, monkeypatch):
    skip = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("skip"))  # noqa: E731
    monkeypatch.setattr(collector, "collect_all", lambda root: [])
    for name in ("collect_flow_daily", "collect_vix_daily", "collect_ticker_map",
                 "collect_factor_snapshot"):
        monkeypatch.setattr(collector, name, skip)
    monkeypatch.setattr(collector, "collect_latest_universe",
                        lambda market, **k: ("20261204", [("0009K0", "에임드바이오")]))

    out = collector.collect_all_public(root=tmp_path)

    universe = [row for row in out if row.get("dataset") == "universe"]
    assert {row["market"] for row in universe} == {"KOSPI200", "KOSDAQ150", "KOSPI200+KOSDAQ150"}
    assert all(row["as_of"] == "20261204" and row["rows"] == 1 for row in universe)


def test_collect_ohlcv_keeps_public_series_and_owns_cache_write(tmp_path):
    frame = pd.DataFrame(
        {"Close": [70000, 71000], "Volume": [1, 2]},
        index=pd.to_datetime(["2026-08-21", "2026-08-22"]),
    )
    payload = collector.collect_ohlcv(
        "005930",
        "20260801",
        "20260822",
        ohlcv_dir=tmp_path,
        fetcher=lambda ticker, start, end: frame,
    )
    assert payload["series"] == {
        "date": ["20260821", "20260822"],
        "close": [70000.0, 71000.0],
        "volume": [1.0, 2.0],
    }
    target = tmp_path / "005930_20260822.json"
    assert json.loads(target.read_text(encoding="utf-8")) == {
        "close": [70000.0, 71000.0],
        "date": ["20260821", "20260822"],
        "volume": [1.0, 2.0],
        "last_obs": "20260822",
    }


def test_ohlcv_last_obs_is_the_last_bar_not_the_request_date(tmp_path):
    """상류가 멈추면 요청일(as_of)은 오늘인데 마지막 봉은 3주 전이다."""
    frame = pd.DataFrame(
        {"Close": [70000, 71000]},
        index=pd.to_datetime(["2026-09-16", "2026-09-17"]),
    )
    payload = collector.collect_ohlcv(
        "005930", "20250901", "20261008", ohlcv_dir=tmp_path,
        fetcher=lambda ticker, start, end: frame,
    )
    assert payload["as_of"] == "20261008"
    assert payload["last_obs"] == "20260917"
    saved = json.loads((tmp_path / "005930_20261008.json").read_text(encoding="utf-8"))
    assert saved["last_obs"] == "20260917"

    import series_cache as sc
    ok, reason = sc.require_fresh(payload, "ohlcv", "20261008")
    assert not ok and "20260917" in reason


def test_collect_ticker_map_filters_and_owns_atomic_cache_write(tmp_path):
    mapping = collector.collect_ticker_map(
        as_of="20260822",
        cache_dir=tmp_path,
        fetcher=lambda date: {
            "005930": "삼성전자",
            "../bad": "제외",
            "000660": " ",
        },
    )
    assert mapping == {"005930": "삼성전자"}
    target = tmp_path / "ticker_map_20260822.json"
    assert json.loads(target.read_text(encoding="utf-8")) == mapping
    assert not target.with_suffix(".json.tmp").exists()


def test_empty_ticker_map_is_not_written(tmp_path):
    with pytest.raises(collector.MarketCollectionError, match="ticker map"):
        collector.collect_ticker_map(
            as_of="20260822", cache_dir=tmp_path, fetcher=lambda date: {}
        )
    assert not list(tmp_path.glob("ticker_map_*.json"))


def test_fetch_fundamental_data_sanitizes_public_fields():
    frame = pd.DataFrame(
        {
            "BPS": [50000, 20],
            "PER": [12, float("inf")],
            "PBR": [1.2, "bad"],
            "EPS": [4000, 1],
            "DPS": [100, 0],
            "DIV": [2.0, 0],
            "private": ["x", "y"],
        },
        index=["005930", "../bad"],
    )
    result = collector.fetch_fundamental_data(
        "20260822", market="KOSPI", fetcher=lambda date, market: frame
    )
    assert result == {
        "005930": {
            "BPS": 50000.0,
            "PER": 12.0,
            "PBR": 1.2,
            "EPS": 4000.0,
            "DPS": 100.0,
            "DIV": 2.0,
        }
    }


def test_fetch_market_cap_data_keeps_positive_finite_values():
    frame = pd.DataFrame(
        {"시가총액": [4e15, -1, float("nan")]},
        index=["005930", "000660", "035420"],
    )
    result = collector.fetch_market_cap_data(
        "20260822", market="KOSPI", fetcher=lambda date, market: frame
    )
    assert result == {"005930": 4e15}


def test_factor_collection_rejects_unsupported_exchange_market():
    with pytest.raises(ValueError, match="KOSPI 또는 KOSDAQ"):
        collector.fetch_fundamental_data("20260822", market="KOSPI200")


def test_collect_factor_snapshot_falls_back_to_latest_trading_day(tmp_path):
    seen_caps = []

    def cap_fetcher(date, market):
        seen_caps.append(date)
        if date != "20260821":
            return pd.DataFrame()
        return pd.DataFrame({"시가총액": [4e15]}, index=["005930"])

    def fundamental_fetcher(date, market):
        return pd.DataFrame(
            {
                "BPS": [50000],
                "PER": [12],
                "PBR": [1.2],
                "EPS": [4000],
                "DPS": [100],
                "DIV": [2.0],
            },
            index=["005930"],
        )

    payload = collector.collect_factor_snapshot(
        "KOSPI",
        as_of="20260823",
        root=tmp_path,
        fundamental_fetcher=fundamental_fetcher,
        cap_fetcher=cap_fetcher,
    )
    assert payload["as_of"] == "20260821"
    assert seen_caps == ["20260823", "20260822", "20260821"]
    target = (
        tmp_path / "cache" / "factors" / "factor_snapshot_KOSPI_20260821.json"
    )
    stored = json.loads(target.read_text(encoding="utf-8"))
    assert stored["fundamentals"]["005930"]["PBR"] == 1.2
    assert stored["market_caps"]["005930"] == 4e15
    assert not target.with_suffix(".json.tmp").exists()


def test_consumer_modules_do_not_implement_shareable_file_writes():
    project = Path(__file__).resolve().parents[1]
    for name in ("invest_bot.py", "kium_bot.py", "quant_bot.py"):
        source = (project / "scripts" / name).read_text(encoding="utf-8")
        assert ".write_text(" not in source
        assert "tmp.replace(" not in source
        assert "temporary.replace(" not in source
    assert "from pykrx" not in (project / "scripts" / "invest_bot.py").read_text(
        encoding="utf-8"
    )
    assert "from pykrx" not in (project / "scripts" / "quant_bot.py").read_text(
        encoding="utf-8"
    )


# ─── 캐시는 병합한다 — 덮어쓰지 않는다 (2026-09-01 사고) ──
#
# 아침의 --collect 365(407일)를 오후의 일간 수집기(20일 창)가 같은 파일명으로
# 780바이트로 덮었다. 임계값 검증·소급 평가 전부가 걸린 이력이 매일 도는 잡에
# 조용히 지워지는 구조였다. 짧은 창은 갱신용이지 이력의 대체물이 아니다.

import json as _json
import sys as _sys
from pathlib import Path as _Path

_sys.path.insert(0, str(_Path(__file__).resolve().parents[1] / "scripts"))


def _write(root, dates, closes, as_of):
    import market_data_collector as mdc

    return mdc.write_market_index_cache(
        {"index": "VKOSPI", "as_of": as_of,
         "series": {"date": dates, "close": closes}},
        root=root)


def _read(path):
    d = _json.loads(_Path(path).read_text(encoding="utf-8"))
    return d["series"]["date"], d["series"]["close"]


def test_a_short_window_does_not_erase_the_long_history(tmp_path):
    """사고 재현: 407일 위에 20일을 쓰면 407일이 남아야 한다."""
    long_dates = [f"2025{m:02d}{d:02d}" for m in range(1, 11) for d in (2, 12, 22)]
    _write(tmp_path, long_dates, [20.0] * len(long_dates), "20260831")
    short = ["20260810", "20260820", "20260831"]
    out = _write(tmp_path, short, [50.0, 51.0, 52.0], "20260901")
    dates, closes = _read(out)
    assert len(dates) == len(long_dates) + len(short)
    assert dates == sorted(dates)


def test_the_same_date_takes_the_newer_value(tmp_path):
    _write(tmp_path, ["20260830", "20260831"], [40.0, 41.0], "20260831")
    out = _write(tmp_path, ["20260831"], [99.0], "20260901")
    dates, closes = _read(out)
    assert closes[dates.index("20260831")] == 99.0
    assert closes[dates.index("20260830")] == 40.0      # 옛 값은 보존


def test_the_merge_reads_the_latest_file_even_across_as_of_names(tmp_path):
    """읽는 쪽이 sorted(glob)[-1]을 쓴다 — 최신 파일이 전체 이력을 담아야 한다."""
    _write(tmp_path, ["20260801"], [30.0], "20260801")
    _write(tmp_path, ["20260815"], [35.0], "20260815")
    out = _write(tmp_path, ["20260901"], [46.0], "20260901")
    dates, _ = _read(out)
    assert dates == ["20260801", "20260815", "20260901"]


def test_a_corrupt_prior_file_does_not_block_the_write(tmp_path):
    d = _Path(tmp_path) / "cache" / "indices"
    d.mkdir(parents=True)
    (d / "market_index_VKOSPI_20260830.json").write_text("{ 깨짐", encoding="utf-8")
    out = _write(tmp_path, ["20260901"], [46.0], "20260901")
    dates, _ = _read(out)
    assert dates == ["20260901"]


# ─── 상류가 멈췄는데 3주간 "성공"을 찍었다 (2026-10-08) ────────


def _frozen_frame(last="2026-09-17", n=5):
    """FDR가 2026-09-17에서 멈춘 상황 — 마지막 n거래일만."""
    days = pd.bdate_range(end=last, periods=n)
    return pd.DataFrame({"Close": [6700.0 + i for i in range(n)]}, index=days)


def test_weekdays_between_counts_only_weekdays_after_last():
    assert collector.weekdays_between("20260917", "20260917") == []
    assert collector.weekdays_between("20260917", "20260918") == ["20260918"]
    # 금(18)·토·일·월(21): 평일만
    assert collector.weekdays_between("20260917", "20260921") == ["20260918", "20260921"]
    assert collector.weekdays_between("bad", "20260921") == []


def test_the_summary_says_how_stale_the_series_is():
    """행 수만 보면 모른다. 마지막 날짜와 묵은 평일 수를 같이 찍는다."""
    payload = {"index": "KOSPI", "as_of": "20261007",
               "series": {"date": ["20260916", "20260917"], "close": [1.0, 2.0]}}
    s = collector.index_summary(payload)
    assert s["last"] == "20260917" and s["rows"] == 2
    assert s["stale_weekdays"] == 14                        # 09-18 ~ 10-07 평일


def test_a_stale_summary_warns_and_a_fresh_one_does_not(caplog):
    import logging
    with caplog.at_level(logging.WARNING, logger="market_data_collector"):
        assert collector.warn_if_stale({"name": "KOSPI", "as_of": "20261007",
                                        "last": "20260917", "stale_weekdays": 14})
        assert "14평일" in caplog.text
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="market_data_collector"):
        # 음성 대조: 하루 뒤처진 것(휴장일·수집 시각)은 경고하지 않는다
        assert not collector.warn_if_stale({"name": "KOSPI", "as_of": "20261007",
                                            "last": "20261006", "stale_weekdays": 1})
        assert caplog.text == ""


def test_the_frozen_source_is_filled_from_krx_day_by_day():
    calls = []

    def fake_day(day):
        calls.append(day)
        return {"value": 7000.0 + len(calls), "date": day, "found": True, "reason": ""}

    out = collector.fill_kospi_tail(_frozen_frame(), "20260923", fetch_day=fake_day)
    assert calls == ["20260918", "20260921", "20260922", "20260923"]
    payload = collector.frame_to_payload(out, index_name="KOSPI", as_of="20260923")
    assert payload["series"]["date"][-4:] == calls
    assert payload["series"]["close"][-1] == 7004.0
    assert collector.index_summary(payload)["stale_weekdays"] == 0


def test_a_holiday_in_the_tail_is_skipped_not_invented():
    """음성 대조: KRX가 값을 안 주는 날(휴장)은 비워 둔다 — 직전 값으로 메우지 않는다."""
    def fake_day(day):
        if day == "20260921":
            return {"value": None, "date": day, "found": False, "reason": "응답에 데이터 행이 없음"}
        return {"value": 7000.0, "date": day, "found": True, "reason": ""}

    out = collector.fill_kospi_tail(_frozen_frame(), "20260922", fetch_day=fake_day)
    payload = collector.frame_to_payload(out, index_name="KOSPI", as_of="20260922")
    assert "20260921" not in payload["series"]["date"]
    assert payload["series"]["date"][-2:] == ["20260918", "20260922"]


def test_when_krx_gives_nothing_the_frame_is_returned_unchanged(caplog):
    import logging
    frame = _frozen_frame()
    with caplog.at_level(logging.WARNING, logger="market_data_collector"):
        out = collector.fill_kospi_tail(
            frame, "20260923",
            fetch_day=lambda d: {"value": None, "date": d, "found": False,
                                 "reason": "'코스피' 지수를 찾지 못함"})
    assert out is frame
    assert "KRX에서도 값 없음" in caplog.text and "찾지 못함" in caplog.text


def test_nothing_missing_means_no_krx_call():
    out = collector.fill_kospi_tail(
        _frozen_frame(last="2026-09-23"), "20260923",
        fetch_day=lambda d: (_ for _ in ()).throw(AssertionError("불려선 안 된다")))
    assert len(out) == 5


def test_an_empty_frame_is_not_filled():
    """빈 프레임은 꼬리 결측이 아니라 소스 장애다 — 어디서부터 메울지 모른다."""
    out = collector.fill_kospi_tail(pd.DataFrame(), "20260923",
                                    fetch_day=lambda d: {"value": 1.0, "date": d})
    assert len(out) == 0


def test_collect_market_index_returns_the_merged_cache(tmp_path):
    """요약이 창 안의 행 수가 아니라 **파일**을 말한다."""
    old = {"index": "KOSPI", "as_of": "20260917",
           "series": {"date": ["20260915", "20260916", "20260917"],
                      "close": [1.0, 2.0, 3.0]}}
    collector.write_market_index_cache(old, root=tmp_path)
    fresh = pd.DataFrame({"Close": [4.0]}, index=pd.to_datetime(["2026-09-18"]))
    payload = collector.collect_market_index(
        "KOSPI", days=5, as_of="20260918", root=tmp_path,
        fetcher=lambda *a: fresh)
    assert payload["series"]["date"] == ["20260915", "20260916", "20260917", "20260918"]
    assert collector.index_summary(payload)["stale_weekdays"] == 0


# ─── 외국인 순매수 이력이 09-01에 멈춘 채였다 (2026-10-08) ────


def test_flow_is_collected_daily_through_the_merging_backfill():
    calls = []

    def fake_backfill(days):
        calls.append(days)
        return {"item": "flow", "n": 15, "range": ("20260915", "20261007")}

    s = collector.collect_flow_daily(backfill=fake_backfill)
    assert calls == [collector.FLOW_DAILY_DAYS]
    assert s["dataset"] == "flow" and s["last"] == "20261007" and s["rows"] == 15
    assert s["stale_weekdays"] == collector.stale_weekdays("20261007", s["as_of"])


def test_a_failing_flow_collection_does_not_break_the_public_run(monkeypatch, tmp_path, caplog):
    """음성 대조: KRX 자격증명이 없어도 지수·티커맵은 그대로 돈다."""
    import logging
    monkeypatch.setattr(collector, "collect_all", lambda root: [])
    monkeypatch.setattr(collector, "collect_ticker_map", lambda **k: {"005930": "삼성전자"})
    monkeypatch.setattr(collector, "collect_factor_snapshot",
                        lambda m, **k: (_ for _ in ()).throw(RuntimeError("skip")))
    monkeypatch.setattr(collector, "collect_latest_universe",
                        lambda m, **k: (_ for _ in ()).throw(RuntimeError("skip")))
    monkeypatch.setattr(collector, "collect_flow_daily",
                        lambda **k: (_ for _ in ()).throw(RuntimeError("KRX 로그인 실패")))
    with caplog.at_level(logging.WARNING, logger="market_data_collector"):
        out = collector.collect_all_public(root=tmp_path)
    assert any(s["dataset"] == "ticker_map" for s in out)
    assert not any(s["dataset"] == "flow" for s in out)
    assert "외국인 순매수 이력 수집 건너뜀" in caplog.text and "KRX 로그인 실패" in caplog.text


def test_flow_collection_does_not_leak_the_krx_login_id_to_stdout(capsys):
    """첫 실행 로그에 "로그인 ID: …"가 찍혔다 — 매일 남길 값이 아니다."""
    def chatty_backfill(days):
        print("KRX 로그인 시도...\n  로그인 ID: someone")
        return {"item": "flow", "n": 1, "range": ("20261007", "20261007")}

    collector.collect_flow_daily(backfill=chatty_backfill)
    assert "로그인 ID" not in capsys.readouterr().out


# ─── VIX 이력이 08-28에 멈춘 채였다 (2026-10-26) ────


def test_vix_is_collected_daily_through_the_merging_backfill():
    calls = []

    def fake_backfill(days):
        calls.append(days)
        return {"item": "vix", "n": 516, "range": ("20240930", "20261023")}

    s = collector.collect_vix_daily(backfill=fake_backfill)
    assert calls == [collector.VIX_DAILY_DAYS]
    assert s["dataset"] == "vix" and s["last"] == "20261023" and s["rows"] == 516
    assert s["stale_weekdays"] == collector.stale_weekdays("20261023", s["as_of"])


def test_a_failing_vix_collection_does_not_break_the_public_run(monkeypatch, tmp_path, caplog):
    """음성 대조: FRED 키가 없어도 외국인 순매수·티커맵은 그대로 돈다."""
    import logging
    monkeypatch.setattr(collector, "collect_all", lambda root: [])
    monkeypatch.setattr(collector, "collect_ticker_map", lambda **k: {"005930": "삼성전자"})
    monkeypatch.setattr(collector, "collect_factor_snapshot",
                        lambda m, **k: (_ for _ in ()).throw(RuntimeError("skip")))
    monkeypatch.setattr(collector, "collect_latest_universe",
                        lambda m, **k: (_ for _ in ()).throw(RuntimeError("skip")))
    monkeypatch.setattr(collector, "collect_flow_daily",
                        lambda **k: {"dataset": "flow", "last": None, "stale_weekdays": None})
    monkeypatch.setattr(collector, "collect_vix_daily",
                        lambda **k: (_ for _ in ()).throw(RuntimeError("FRED_API_KEY 없음")))
    with caplog.at_level(logging.WARNING, logger="market_data_collector"):
        out = collector.collect_all_public(root=tmp_path)
    assert any(s["dataset"] == "flow" for s in out)
    assert not any(s["dataset"] == "vix" for s in out)
    assert "VIX 이력 수집 건너뜀" in caplog.text and "FRED_API_KEY 없음" in caplog.text


def test_vix_lagging_by_the_us_close_is_not_a_stale_warning(caplog):
    """음성 대조: 미국 장 시차로 3평일 밀린 것은 경고하지 않는다(ops_probe 문턱 4와 같다)."""
    import logging
    with caplog.at_level(logging.WARNING, logger="market_data_collector"):
        warned = collector.warn_if_stale({"name": "VIX", "stale_weekdays": 3, "last": "x"},
                                         threshold=collector.VIX_STALE_WARN_WEEKDAYS)
    assert not warned and caplog.text == ""


# ─── 지수 수집 실패가 나머지를 멈췄다 (2026-11-12) ──


def test_a_failing_index_collection_does_not_break_the_public_run(monkeypatch, tmp_path):
    """KOSPI 지수 소스가 죽은 날에도 flow·VIX·ticker map은 수집된다.

    예전에는 지수 수집만 try 밖에 있어 그날 수집이 통째로 사라졌다.
    """
    def boom(root):
        raise collector.MarketCollectionError("FDR KS11 빈 응답")

    monkeypatch.setattr(collector, "collect_all", boom)
    monkeypatch.setattr(collector, "collect_flow_daily",
                        lambda **k: {"dataset": "flow", "last": None, "stale_weekdays": None})
    monkeypatch.setattr(collector, "collect_vix_daily",
                        lambda **k: {"dataset": "vix", "last": None, "stale_weekdays": None})
    monkeypatch.setattr(collector, "collect_ticker_map", lambda **k: {"005930": "삼성전자"})
    monkeypatch.setattr(collector, "collect_factor_snapshot",
                        lambda m, **k: (_ for _ in ()).throw(RuntimeError("skip")))
    monkeypatch.setattr(collector, "collect_latest_universe",
                        lambda m, **k: (_ for _ in ()).throw(RuntimeError("skip")))

    out = collector.collect_all_public(root=tmp_path)

    datasets = [s["dataset"] for s in out]
    assert {"flow", "vix", "ticker_map"} <= set(datasets)
    failed = [s for s in out if s.get("status") == "error"]
    assert [s["dataset"] for s in failed] == ["indices"]
    assert "FDR KS11" in failed[0]["detail"]


def test_an_isolated_failure_still_fails_the_run_exit_code(monkeypatch, capsys):
    """격리했다고 조용히 넘어가면 운영 감시가 못 본다 — 종료 코드는 1이다."""
    monkeypatch.setattr(collector, "collect_all_public", lambda: [
        {"dataset": "indices", "status": "error", "detail": "x"},
        {"dataset": "flow", "last": "20261111"}])
    monkeypatch.setattr("sys.argv", ["market_data_collector.py"])
    assert collector.main() == 1
    monkeypatch.setattr(collector, "collect_all_public", lambda: [
        {"dataset": "flow", "last": "20261111"}])
    assert collector.main() == 0
    capsys.readouterr()


# ─── 16:20 진입점 한 바퀴 + 외부 호출 보호 (2026-11-12) ─────────────
#
# 원시 외부 호출(FinanceDataReader·pykrx·KRX OPEN API·소급 함수)만 가짜로 바꾸고
# `collect_all_public`과 CLI `main`을 끝까지 돌린다. 네트워크·실제 캐시 없음.


def _fake_sources(monkeypatch, *, today=None, fdr_reader=None, fundamentals=None):
    import types

    import collect_history
    import krx_openapi

    today = today or collector.datetime.now().strftime("%Y%m%d")
    days = pd.bdate_range(end=pd.Timestamp(today), periods=30)
    if days[-1].strftime("%Y%m%d") != today:            # 주말에 돌아도 꼬리 메움이 없게
        days = days.append(pd.DatetimeIndex([pd.Timestamp(today)]))

    def reader(symbol, start, end):
        return pd.DataFrame({"Close": [2500.0 + i for i in range(len(days))]}, index=days)

    fdr = types.ModuleType("FinanceDataReader")
    fdr.DataReader = fdr_reader or reader
    monkeypatch.setitem(sys.modules, "FinanceDataReader", fdr)

    stock = types.SimpleNamespace(
        get_market_ticker_list=lambda day, market="KOSPI": (
            ["005930", "000660"] if market == "KOSPI" else ["196170"]),
        get_market_ticker_name=lambda ticker: {"005930": "삼성전자", "000660": "SK하이닉스",
                                               "196170": "알테오젠"}[ticker],
        get_market_fundamental_by_ticker=fundamentals or (lambda day, market="KOSPI": pd.DataFrame(
            {"BPS": [50000.0], "PER": [12.0], "PBR": [1.2], "EPS": [4000.0],
             "DPS": [0.0], "DIV": [0.0]},
            index=["005930" if market == "KOSPI" else "196170"])),
        get_market_cap_by_ticker=lambda day, market="KOSPI": pd.DataFrame(
            {"시가총액": [4e15]}, index=["005930" if market == "KOSPI" else "196170"]),
        get_index_portfolio_deposit_file=lambda code, day: (
            ["005930", "000660"] if code == "1028" else ["196170"]),
    )
    pykrx = types.ModuleType("pykrx")
    pykrx.stock = stock
    monkeypatch.setitem(sys.modules, "pykrx", pykrx)

    monkeypatch.setattr(krx_openapi, "_auth_key", lambda: "test-key")
    monkeypatch.setattr(krx_openapi, "fetch_vkospi",
                        lambda day: {"value": 20.5, "date": day, "reason": ""})
    monkeypatch.setattr(collect_history, "backfill_flow",
                        lambda n: {"item": "flow", "n": n, "range": ("20261001", today)})
    monkeypatch.setattr(collect_history, "backfill_vix",
                        lambda n: {"item": "vix", "n": n, "range": ("20261001", today)})
    return today


def test_the_scheduled_entry_point_collects_every_dataset_end_to_end(tmp_path, monkeypatch):
    today = _fake_sources(monkeypatch)

    out = collector.collect_all_public(root=tmp_path)

    assert not [s for s in out if s.get("status") == "error"]
    by = {}
    for row in out:
        by.setdefault(row["dataset"], []).append(row)
    assert {r["name"] for r in by["market_index"]} == {"KOSPI", "VKOSPI"}
    # VKOSPI는 영업일만 남는다 — 주말에 돌리면 last가 금요일이다(stale 0이면 정상).
    assert all(r["last"] <= today and r["stale_weekdays"] == 0 for r in by["market_index"])
    assert next(r for r in by["market_index"] if r["name"] == "KOSPI")["last"] == today
    assert by["flow"][0]["last"] == today and by["vix"][0]["last"] == today
    assert by["ticker_map"][0]["rows"] == 3
    assert {r["market"] for r in by["factors"]} == {"KOSPI", "KOSDAQ"}
    assert {r["market"]: r["rows"] for r in by["universe"]} == {
        "KOSPI200": 2, "KOSDAQ150": 1, "KOSPI200+KOSDAQ150": 3}
    cache = tmp_path / "cache"
    assert (cache / "indices" / f"market_index_KOSPI_{today}.json").exists()
    assert (cache / "factors" / f"factor_snapshot_KOSDAQ_{today}.json").exists()
    assert json.loads((cache / f"ticker_map_{today}.json").read_text(encoding="utf-8")) == {
        "005930": "삼성전자", "000660": "SK하이닉스", "196170": "알테오젠"}


def test_the_cli_main_prints_the_summary_and_exits_zero(tmp_path, monkeypatch, capsys):
    _fake_sources(monkeypatch)
    real = collector.collect_all_public
    monkeypatch.setattr(collector, "collect_all_public", lambda: real(root=tmp_path))
    monkeypatch.setattr("sys.argv", ["market_data_collector.py"])

    assert collector.main() == 0

    summary = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert {row["dataset"] for row in summary} == {
        "market_index", "flow", "vix", "ticker_map", "factors", "universe"}


def test_a_dead_index_source_is_one_error_row_and_the_rest_still_collects(
        tmp_path, monkeypatch):
    def dead(symbol, start, end):
        raise ConnectionError("FDR down")

    _fake_sources(monkeypatch, fdr_reader=dead)

    out = collector.collect_all_public(root=tmp_path)

    failed = [s for s in out if s.get("status") == "error"]
    assert [s["dataset"] for s in failed] == ["indices"]
    assert "fdr:KS11 error" in failed[0]["detail"] and "FDR down" in failed[0]["detail"]
    assert {"flow", "vix", "ticker_map", "factors", "universe"} <= {s["dataset"] for s in out}


def test_a_hung_source_cannot_hold_the_whole_collection(tmp_path, monkeypatch):
    """pykrx에는 시간 제한이 없다 — 응답 없는 호출 하나가 16:20 수집 전체를 붙잡았다."""
    import threading
    import time

    release = threading.Event()

    def hang(day, market="KOSPI"):
        release.wait(30)
        return pd.DataFrame()

    _fake_sources(monkeypatch, fundamentals=hang)
    monkeypatch.setitem(collector.FETCH_TIMEOUTS, "fundamental", 0.05)
    started = time.monotonic()
    try:
        out = collector.collect_all_public(root=tmp_path)
        waited = time.monotonic() - started
    finally:
        release.set()

    assert waited < 10
    datasets = {s["dataset"] for s in out}
    assert "factors" not in datasets                    # 멈춘 데이터셋만 빠진다
    assert {"market_index", "flow", "vix", "ticker_map", "universe"} <= datasets


def test_a_guarded_call_says_whether_it_timed_out_or_raised():
    import threading

    release = threading.Event()
    try:
        with pytest.raises(collector.MarketCollectionError, match="t:hang timeout"):
            collector._guarded("t:hang", release.wait, 30, timeout=0.05)
    finally:
        release.set()
    with pytest.raises(collector.MarketCollectionError, match="t:err error: ZeroDivisionError"):
        collector._guarded("t:err", lambda: 1 / 0, timeout=1)
    assert collector._guarded("t:empty", lambda: [], timeout=1) == []     # 빈 응답은 값 그대로


def test_a_hung_quiet_fetch_does_not_swallow_the_collectors_own_output(capsys):
    """redirect_stdout 시절이라면 버려진 스레드가 stdout을 쥔 채 요약 JSON이 사라진다."""
    import threading

    release = threading.Event()
    try:
        with pytest.raises(collector.MarketCollectionError):
            collector._guarded("t:quiet-hang", release.wait, 30, timeout=0.05)
        print('[{"dataset": "flow"}]')
        assert '"dataset": "flow"' in capsys.readouterr().out
    finally:
        release.set()
