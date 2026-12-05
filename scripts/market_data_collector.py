#!/usr/bin/env python3
"""Collect public market data into the Shareable cache.

This module owns external KRX/FDR collection and Shareable cache writes.
Consumers read through the Data API/cache and keep only domain calculations.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import logging
import math
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

import fetch_guard
from shareable_store import normalize_exchange_market, normalize_market, normalize_ticker
from storage_paths import PATHS


INDEX_NAMES = {"KOSPI", "VKOSPI"}
EXCHANGE_MARKETS = ("KOSPI", "KOSDAQ")
FUNDAMENTAL_FIELDS = ("BPS", "PER", "PBR", "EPS", "DPS", "DIV")
log = logging.getLogger("market_data_collector")


class MarketCollectionError(RuntimeError):
    pass


@contextlib.contextmanager
def _quiet_external_library_output():
    """Prevent third-party clients from printing account identifiers to logs.

    구현은 `fetch_guard.quiet_output`으로 옮겼다(2026-11-12). 예전의
    `redirect_stdout`은 `sys.stdout`을 프로세스 전체에서 바꿔서, 시간 제한으로
    버려진 스레드가 그것을 쥔 채 남으면 수집기 요약 출력까지 사라진다.
    """
    with fetch_guard.quiet_output():
        yield


# 외부 호출의 시간 제한(초). **평소 수집 전체가 40초 안에 끝난다**(2026-11-11 실측:
# KOSPI 6초 · VKOSPI 14초 · ticker map 10초). 빠르게 끊으려는 값이 아니라
# 「반드시 끝나게」 하려는 값이다 — FDR·pykrx에는 자체 시간 제한이 없어, 응답 없는
# 상류 하나가 16:20 수집 전체(와 그 뒤의 데이터셋)를 붙잡을 수 있었다.
FETCH_TIMEOUTS = {
    "index": 90.0, "ohlcv": 20.0, "ticker_map": 300.0,
    "fundamental": 120.0, "market_cap": 120.0, "universe": 180.0, "flow": 240.0,
}


def _guarded(source: str, fn: Callable[..., Any], *args: Any,
             timeout: float, retries: int = 0) -> Any:
    """외부 호출 한 번을 `fetch_guard`로 감싼다.

    시간 초과·예외는 **이유가 담긴** `MarketCollectionError`로 올리고(상태가
    메시지 앞에 붙는다: `fdr:KS11 timeout: …`), 빈 응답은 값 그대로 돌려준다 —
    빈 프레임을 어떻게 볼지는 기존 호출부가 이미 정해 두었다(휴장일은 건너뛴다).
    stdout·stderr는 그 호출 스레드에 한해 버린다(pykrx 로그인 ID).
    """
    got = fetch_guard.guarded_fetch(source, fn, *args, timeout=timeout, retries=retries)
    if got.failed:
        raise MarketCollectionError(f"{source} {got.status}: {got.detail}") from got.error
    return got.value


def normalize_index_name(index_name: str) -> str:
    value = str(index_name or "").strip().upper()
    if value not in INDEX_NAMES:
        raise ValueError("지원하지 않는 market index입니다.")
    return value


def normalize_as_of(as_of: str) -> str:
    value = str(as_of or "").strip()
    try:
        parsed = datetime.strptime(value, "%Y%m%d")
    except ValueError as exc:
        raise ValueError("as_of는 YYYYMMDD 형식이어야 합니다.") from exc
    return parsed.strftime("%Y%m%d")


def _fetch_index_frame(start: str, end: str, index_name: str):
    if index_name == "KOSPI":
        import FinanceDataReader as fdr

        frame = _guarded("fdr:KS11", fdr.DataReader, "KS11", start, end,
                         timeout=FETCH_TIMEOUTS["index"], retries=1)
        return fill_kospi_tail(frame, end)
    if index_name == "VKOSPI":
        return _fetch_vkospi_frame(start, end)
    raise MarketCollectionError(f"알 수 없는 지수: {index_name}")


def _fetch_vkospi_frame(start: str, end: str):
    """KRX OPEN API로 VKOSPI 일별 종가 수집(2026-09-01 개통).

    **하루에 한 번씩 부른다.** 이 API는 `basDd` 하나만 받으므로 기간 조회가
    안 된다. 320개 지수가 한 응답에 오고 그중 한 행만 쓰므로 낭비지만,
    일 한도 10,000회에 견주면 문제되지 않는다(1년치 = 약 250회).

    **거래일을 모르므로 달력 대신 실제 응답으로 판정한다.** 휴장일은 행이
    없거나 지수가 없고, 그런 날은 그냥 건너뛴다 — 직전 값으로 메우면
    변동성이 실제보다 낮게 기록된다.
    """
    import krx_openapi

    if not krx_openapi._auth_key():
        raise MarketCollectionError(
            f"{krx_openapi.KEY_NAME} 미설정 — VKOSPI를 수집할 수 없습니다.")

    start_d = datetime.strptime(normalize_as_of(start), "%Y%m%d")
    end_d = datetime.strptime(normalize_as_of(end), "%Y%m%d")
    rows: list[tuple[str, float]] = []
    misses = 0
    day = end_d
    while day >= start_d:
        if day.weekday() < 5:                     # 주말은 부르지 않는다
            got = krx_openapi.fetch_vkospi(day.strftime("%Y%m%d"))
            if got.get("value"):
                rows.append((got["date"] or day.strftime("%Y%m%d"), got["value"]))
            else:
                misses += 1
        day -= timedelta(days=1)

    if not rows:
        raise MarketCollectionError(
            f"VKOSPI 응답에 값이 없습니다({start}~{end}, 미확보 {misses}일).")
    rows.sort(key=lambda r: r[0])
    log.info("VKOSPI 수집 %d일 (%s~%s) · 값 없는 날 %d",
             len(rows), rows[0][0], rows[-1][0], misses)

    import pandas as pd

    return pd.DataFrame({"종가": [v for _, v in rows]},
                        index=pd.to_datetime([d for d, _ in rows]))


# ─── 상류 결측 메움과 신선도 (2026-10-08) ───────────────
#
# FDR `KS11`이 2026-09-17 장중부터 행을 주지 않았고, 수집기는 3주 동안 매일
# "성공"을 찍었다. 요약의 `rows`가 362→350으로 하루 1씩 줄고 있었는데 —
# 조회 창은 미끄러지는데 끝이 고정된 증상 — 그것을 읽는 코드가 없었다.
# 세 가지를 바꾼다: ① 캐시 마지막 날 뒤의 평일을 KRX OPEN API로 하루씩
# 메운다 ② 요약에 마지막 날짜와 묵은 평일 수를 **같이** 찍는다 ③ 묵은
# 평일이 STALE_WARN_WEEKDAYS 이상이면 WARNING. 휴장일은 평일로 세므로
# 연휴 뒤엔 한두 날 과장된다 — 그래서 문턱이 1이 아니라 3이다.
STALE_WARN_WEEKDAYS = 3
KRX_FILL_MAX_DAYS = 40      # 한 번에 KRX로 메우는 최대 평일 수(일 한도 보호)


def weekdays_between(last: str, end: str) -> list[str]:
    """`last` 다음 날부터 `end`까지의 평일(YYYYMMDD, 순수). 휴장일 포함."""
    try:
        a = datetime.strptime(normalize_as_of(last), "%Y%m%d")
        b = datetime.strptime(normalize_as_of(end), "%Y%m%d")
    except ValueError:
        return []
    out = []
    d = a + timedelta(days=1)
    while d <= b:
        if d.weekday() < 5:
            out.append(d.strftime("%Y%m%d"))
        d += timedelta(days=1)
    return out


def stale_weekdays(last: str | None, as_of: str) -> int | None:
    """마지막 날짜가 기준일보다 몇 평일 뒤처졌나(순수). 모르면 None."""
    if not last:
        return None
    return len(weekdays_between(last, as_of))


def frame_last_date(frame: Any) -> str | None:
    """프레임의 마지막 날짜(YYYYMMDD). 비어 있으면 None."""
    if frame is None or len(frame) == 0:
        return None
    raw = frame.index[-1]
    if hasattr(raw, "strftime"):
        return raw.strftime("%Y%m%d")
    try:
        return datetime.fromisoformat(str(raw)).strftime("%Y%m%d")
    except ValueError:
        return None


def fill_kospi_tail(frame: Any, end: str, *,
                    fetch_day: Callable[[str], dict] | None = None,
                    max_days: int = KRX_FILL_MAX_DAYS) -> Any:
    """FDR 프레임의 마지막 날 뒤 평일을 KRX로 하루씩 메운다.

    키가 없거나 KRX가 값을 안 주면 **프레임을 그대로 돌려준다** — 메우지
    못한 것은 신선도 경고가 말한다. 빈 프레임은 메우지 않는다(어디서부터
    메울지 모른다; 그건 FDR 장애이지 꼬리 결측이 아니다).
    """
    last = frame_last_date(frame)
    if last is None:
        return frame
    missing = weekdays_between(last, end)
    if not missing:
        return frame
    if fetch_day is None:
        try:
            import krx_openapi
            if not krx_openapi._auth_key():
                log.warning("KOSPI 꼬리 %d평일 결측 — %s 미설정이라 KRX로 메우지 못함",
                            len(missing), krx_openapi.KEY_NAME)
                return frame
            fetch_day = krx_openapi.fetch_kospi
        except ImportError:
            return frame
    rows: list[tuple[str, float]] = []
    reasons: list[str] = []
    for day in missing[-max_days:]:
        got = fetch_day(day)
        if got.get("value"):
            rows.append((got.get("date") or day, float(got["value"])))
        elif got.get("reason"):
            reasons.append(f"{day}: {got['reason']}")
    if not rows:
        log.warning("KOSPI 꼬리 %d평일 결측 — KRX에서도 값 없음 (%s)",
                    len(missing), "; ".join(reasons[:2]) or "이유 없음")
        return frame
    log.info("KOSPI 꼬리 %d평일 중 %d일을 KRX로 메움 (%s~%s)",
             len(missing), len(rows), rows[0][0], rows[-1][0])
    import pandas as pd

    tail = pd.DataFrame({"Close": [v for _, v in rows]},
                        index=pd.to_datetime([d for d, _ in rows]))
    close_col = next((c for c in ("종가", "Close", "close") if c in frame.columns), None)
    base = frame[[close_col]].rename(columns={close_col: "Close"}) if close_col else frame
    return pd.concat([base, tail])


FLOW_DAILY_DAYS = 20        # 일간 수집기가 외국인 순매수 이력을 덧대는 창(거래일)


def collect_flow_daily(days: int = FLOW_DAILY_DAYS,
                       backfill: Callable[[int], dict] | None = None) -> dict[str, Any]:
    """외국인 순매수 이력을 **매일** 덧댄다(2026-10-08).

    `collect_history --flow`는 사람이 손으로 돌리는 소급 도구였고, 봇은 매번
    5일치만 실시간으로 받아 썼다. 그래서 이력 캐시가 09-01에 멈춘 채 나우캐스팅의
    외국인 예측 수가 한 달 동안 늘지 않았다. 같은 소급 함수를 짧은 창으로 매일
    부른다 — 그 함수는 기존 이력과 **병합**하므로(덮지 않는다) 창이 짧아도 안전하다.
    KRX 자격증명이 없으면 그 함수가 이유를 말하며 실패하고, 여기서는 건너뛴다.
    """
    if backfill is None:
        import collect_history
        backfill = collect_history.backfill_flow
    # pykrx의 KRX 로그인은 **계정 ID를 stdout에 찍는다**(첫 실행에서 확인:
    # "로그인 ID: …"). 매일 로그에 남길 값이 아니다 — 다른 외부 클라이언트와
    # 같은 이유로 조용히 돌린다. 시간 제한도 같이 건다(pykrx에는 없다).
    got = _guarded("pykrx:flow", backfill, int(days), timeout=FETCH_TIMEOUTS["flow"])
    if not got:
        raise MarketCollectionError("외국인 순매수 소급 결과가 비었습니다.")
    first, last = (got.get("range") or (None, None))
    return {"dataset": "flow", "name": "foreign_net", "as_of": datetime.now().strftime("%Y%m%d"),
            "rows": got.get("n"), "last": last,
            "stale_weekdays": stale_weekdays(last, datetime.now().strftime("%Y%m%d"))}


VIX_DAILY_DAYS = 20         # 일간 수집기가 VIX 이력을 덧대는 창(거래일)
# 미국 장 마감 뒤에 FRED가 올리므로 한국 날짜로 늘 하루 이상 늦다 — ops_probe와 같은 문턱.
VIX_STALE_WARN_WEEKDAYS = 4


def collect_vix_daily(days: int = VIX_DAILY_DAYS,
                      backfill: Callable[[int], dict] | None = None) -> dict[str, Any]:
    """VIX 이력을 **매일** 덧댄다(2026-10-26).

    `cache/vix`는 `vix_calibrate`를 손으로 돌린 2026-08-28에 멈춰 있었다.
    대리 지표 화면은 FRED에서 그날 값만 받아 썼으므로 아무도 몰랐고,
    나우캐스팅·위험 검정은 두 달 묵은 VIX로 판정하고 있었다. 외국인 순매수와
    같은 처방 — 병합하는 소급 함수를 짧은 창으로 매일 부른다.
    FRED 키가 없으면 그 함수가 실패하고, 여기서는 건너뛴다.
    """
    if backfill is None:
        import collect_history
        backfill = collect_history.backfill_vix
    got = backfill(int(days))
    first, last = (got.get("range") or (None, None))
    return {"dataset": "vix", "name": "VIX", "as_of": datetime.now().strftime("%Y%m%d"),
            "rows": got.get("n"), "last": last,
            "stale_weekdays": stale_weekdays(last, datetime.now().strftime("%Y%m%d"))}


def index_summary(payload: dict[str, Any]) -> dict[str, Any]:
    """요약 한 줄(순수) — 행 수만이 아니라 **마지막 날짜와 묵은 평일 수**."""
    dates = (payload.get("series") or {}).get("date") or []
    last = str(dates[-1]) if dates else None
    stale = stale_weekdays(last, payload.get("as_of", ""))
    return {
        "dataset": "market_index",
        "name": payload["index"],
        "as_of": payload["as_of"],
        "rows": len(dates),
        "last": last,
        "stale_weekdays": stale,
    }


def warn_if_stale(summary: dict[str, Any],
                  threshold: int = STALE_WARN_WEEKDAYS) -> bool:
    """묵은 평일이 문턱 이상이면 WARNING을 찍고 True(순수 판정 + 로그)."""
    stale = summary.get("stale_weekdays")
    if stale is None or stale < threshold:
        return False
    log.warning("%s 지수 캐시가 %d평일 묵었다(마지막 %s, 기준 %s) — 상류 결측 의심",
                summary.get("name"), stale, summary.get("last"), summary.get("as_of"))
    return True


def _fetch_ohlcv_frame(ticker: str, start: str, end: str):
    import FinanceDataReader as fdr

    # 종목 하나의 실패·시간 초과는 그 종목만 건너뛴다(부르는 쪽이 종목별로 받는다).
    # source를 종목별로 나누지 않는다 — 상류가 멈추면 버려진 호출이 한 곳에 세어져
    # `fetch_guard.MAX_ABANDONED` 뒤로는 새 호출을 시작하지 않는다.
    return _guarded("fdr:ohlcv", fdr.DataReader, ticker, start, end,
                    timeout=FETCH_TIMEOUTS["ohlcv"])


def fetch_ticker_map_data(
    as_of: str,
    *,
    fetcher: Callable[[str], dict[str, str]] | None = None,
) -> dict[str, str]:
    """Return a validated KOSPI/KOSDAQ ticker-name map from the public source."""
    as_of_n = normalize_as_of(as_of)
    if fetcher is not None:
        raw = fetcher(as_of_n)
    else:
        def _pull() -> dict[str, str]:
            from pykrx import stock

            out: dict[str, str] = {}
            for market in EXCHANGE_MARKETS:
                for ticker in stock.get_market_ticker_list(as_of_n, market=market):
                    try:
                        out[str(ticker)] = str(stock.get_market_ticker_name(ticker))
                    except Exception:
                        continue
            return out

        try:
            raw = _guarded("pykrx:ticker_map", _pull,
                           timeout=FETCH_TIMEOUTS["ticker_map"])
        except Exception as exc:
            raise MarketCollectionError(
                f"ticker map 외부 수집에 실패했습니다. ({exc})") from exc

    clean: dict[str, str] = {}
    for ticker, name in (raw or {}).items():
        try:
            ticker_n = normalize_ticker(ticker)
        except ValueError:
            continue
        name_n = str(name or "").strip()
        if name_n:
            clean[ticker_n] = name_n
    if not clean:
        raise MarketCollectionError("유효한 ticker map 응답이 없습니다.")
    return clean


def write_ticker_map_cache(
    as_of: str,
    mapping: dict[str, str],
    *,
    cache_dir: Path | str = PATHS.shareable_cache_dir,
) -> Path | None:
    """Atomically persist a validated public ticker map; skip empty input."""
    as_of_n = normalize_as_of(as_of)
    clean = fetch_ticker_map_data(as_of_n, fetcher=lambda _date: mapping)
    if not clean:
        return None
    cache = Path(cache_dir)
    cache.mkdir(parents=True, exist_ok=True)
    target = cache / f"ticker_map_{as_of_n}.json"
    temporary = target.with_suffix(".json.tmp")
    temporary.write_text(
        json.dumps(clean, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    temporary.replace(target)
    return target


def collect_ticker_map(
    *,
    as_of: str | None = None,
    cache_dir: Path | str = PATHS.shareable_cache_dir,
    fetcher: Callable[[str], dict[str, str]] | None = None,
) -> dict[str, str]:
    as_of_n = normalize_as_of(as_of or datetime.now().strftime("%Y%m%d"))
    mapping = fetch_ticker_map_data(as_of_n, fetcher=fetcher)
    write_ticker_map_cache(as_of_n, mapping, cache_dir=cache_dir)
    return mapping


def fetch_fundamental_data(
    as_of: str,
    *,
    market: str = "KOSPI",
    fetcher: Callable[[str, str], Any] | None = None,
) -> dict[str, dict[str, float]]:
    """Fetch and sanitize public per-ticker valuation/fundamental fields."""
    as_of_n = normalize_as_of(as_of)
    market_n = normalize_exchange_market(market)
    if fetcher is not None:
        frame = fetcher(as_of_n, market_n)
    else:
        def _pull() -> Any:
            from pykrx import stock

            return stock.get_market_fundamental_by_ticker(as_of_n, market=market_n)

        try:
            frame = _guarded("pykrx:fundamental", _pull,
                             timeout=FETCH_TIMEOUTS["fundamental"], retries=1)
        except Exception as exc:
            raise MarketCollectionError(
                f"fundamental 외부 수집에 실패했습니다. ({exc})") from exc
    if frame is None or not hasattr(frame, "index") or len(frame) == 0:
        return {}

    output: dict[str, dict[str, float]] = {}
    for ticker in frame.index:
        try:
            ticker_n = normalize_ticker(ticker)
            row = frame.loc[ticker]
        except (ValueError, KeyError):
            continue
        values: dict[str, float] = {}
        for field in FUNDAMENTAL_FIELDS:
            try:
                value = float(row.get(field, 0) or 0)
            except (TypeError, ValueError):
                value = 0.0
            values[field] = value if math.isfinite(value) else 0.0
        output[ticker_n] = values
    return output


def fetch_market_cap_data(
    as_of: str,
    *,
    market: str = "KOSPI",
    fetcher: Callable[[str, str], Any] | None = None,
) -> dict[str, float]:
    """Fetch and sanitize positive public market capitalizations by ticker."""
    as_of_n = normalize_as_of(as_of)
    market_n = normalize_exchange_market(market)
    if fetcher is not None:
        frame = fetcher(as_of_n, market_n)
    else:
        def _pull() -> Any:
            from pykrx import stock

            return stock.get_market_cap_by_ticker(as_of_n, market=market_n)

        try:
            frame = _guarded("pykrx:market_cap", _pull,
                             timeout=FETCH_TIMEOUTS["market_cap"], retries=1)
        except Exception as exc:
            raise MarketCollectionError(
                f"시가총액 외부 수집에 실패했습니다. ({exc})") from exc
    if frame is None or not hasattr(frame, "index") or len(frame) == 0:
        return {}

    output: dict[str, float] = {}
    for ticker in frame.index:
        try:
            ticker_n = normalize_ticker(ticker)
            value = float(frame.loc[ticker].get("시가총액", 0) or 0)
        except (ValueError, TypeError, KeyError):
            continue
        if math.isfinite(value) and value > 0:
            output[ticker_n] = value
    return output


def _sanitize_fundamental_mapping(
    mapping: dict[str, dict[str, Any]],
) -> dict[str, dict[str, float]]:
    output: dict[str, dict[str, float]] = {}
    for ticker, raw_values in (mapping or {}).items():
        try:
            ticker_n = normalize_ticker(ticker)
        except ValueError:
            continue
        if not isinstance(raw_values, dict):
            continue
        values: dict[str, float] = {}
        for field in FUNDAMENTAL_FIELDS:
            try:
                value = float(raw_values.get(field, 0) or 0)
            except (TypeError, ValueError):
                value = 0.0
            values[field] = value if math.isfinite(value) else 0.0
        output[ticker_n] = values
    return output


def _sanitize_market_cap_mapping(mapping: dict[str, Any]) -> dict[str, float]:
    output: dict[str, float] = {}
    for ticker, raw_value in (mapping or {}).items():
        try:
            ticker_n = normalize_ticker(ticker)
            value = float(raw_value)
        except (ValueError, TypeError):
            continue
        if math.isfinite(value) and value > 0:
            output[ticker_n] = value
    return output


def write_factor_snapshot_cache(
    market: str,
    as_of: str,
    fundamentals: dict[str, dict[str, Any]],
    market_caps: dict[str, Any],
    *,
    root: Path | str = PATHS.shareable_root,
) -> Path:
    market_n = normalize_exchange_market(market)
    as_of_n = normalize_as_of(as_of)
    fundamentals_n = _sanitize_fundamental_mapping(fundamentals)
    market_caps_n = _sanitize_market_cap_mapping(market_caps)
    if not fundamentals_n and not market_caps_n:
        raise MarketCollectionError("유효한 factor snapshot이 없습니다.")
    payload = {
        "market": market_n,
        "as_of": as_of_n,
        "fundamentals": fundamentals_n,
        "market_caps": market_caps_n,
    }
    destination = Path(root) / "cache" / "factors"
    destination.mkdir(parents=True, exist_ok=True)
    target = destination / f"factor_snapshot_{market_n}_{as_of_n}.json"
    temporary = target.with_suffix(".json.tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    temporary.replace(target)
    return target


def recent_date_candidates(as_of: str | None, max_lookback_days: int = 7) -> list[str]:
    """``as_of``(없으면 오늘)부터 하루씩 거슬러 올라간 날짜 후보(YYYYMMDD).

    휴장일(주말·공휴일)에는 KRX가 빈 응답을 준다 — 호출부는 후보를 차례로 시도해
    **처음으로 데이터가 있는 날**(= 직전 거래일)을 쓴다. factor snapshot과 universe가
    같은 규칙을 쓴다(2026-12-05: 토요일 universe가 비어 11/20 이후 갱신이 멈췄다).
    """
    end_s = normalize_as_of(as_of or datetime.now().strftime("%Y%m%d"))
    end = datetime.strptime(end_s, "%Y%m%d")
    lookback = int(max_lookback_days)
    if not 0 <= lookback <= 31:
        raise ValueError("max_lookback_days는 0~31 범위여야 합니다.")
    return [(end - timedelta(days=offset)).strftime("%Y%m%d") for offset in range(lookback + 1)]


def collect_factor_snapshot(
    market: str,
    *,
    as_of: str | None = None,
    root: Path | str = PATHS.shareable_root,
    max_lookback_days: int = 7,
    fundamental_fetcher: Callable[[str, str], Any] | None = None,
    cap_fetcher: Callable[[str, str], Any] | None = None,
) -> dict[str, Any]:
    """Collect the most recent trading-day factor snapshot up to ``as_of``."""
    market_n = normalize_exchange_market(market)
    for candidate in recent_date_candidates(as_of, max_lookback_days):
        market_caps = fetch_market_cap_data(
            candidate, market=market_n, fetcher=cap_fetcher
        )
        if not market_caps:
            continue
        fundamentals = fetch_fundamental_data(
            candidate, market=market_n, fetcher=fundamental_fetcher
        )
        if not fundamentals:
            continue
        write_factor_snapshot_cache(
            market_n,
            candidate,
            fundamentals,
            market_caps,
            root=root,
        )
        return {
            "market": market_n,
            "as_of": candidate,
            "fundamentals": fundamentals,
            "market_caps": market_caps,
        }
    raise MarketCollectionError("최근 거래일 factor snapshot을 수집하지 못했습니다.")


class EmptyUniverseError(MarketCollectionError):
    """universe 응답이 비었다(휴장일 등). 직전 날짜로 다시 시도할 수 있는 경우만 뜻한다."""


def fetch_universe_data(
    market: str,
    as_of: str,
    *,
    fetcher: Callable[[str, str], list[tuple[str, str]]] | None = None,
) -> list[tuple[str, str]]:
    market_n = normalize_market(market)
    as_of_n = normalize_as_of(as_of)
    if fetcher is not None:
        raw = fetcher(market_n, as_of_n)
    else:
        def _pull() -> list[tuple[str, str]]:
            from pykrx import stock

            codes = {"KOSPI200": "1028", "KOSDAQ150": "2203"}
            if market_n in codes:
                tickers = stock.get_index_portfolio_deposit_file(codes[market_n], as_of_n)
            else:
                kospi = set(stock.get_index_portfolio_deposit_file(codes["KOSPI200"], as_of_n))
                kosdaq = set(stock.get_index_portfolio_deposit_file(codes["KOSDAQ150"], as_of_n))
                tickers = sorted(kospi | kosdaq)
            out = []
            for ticker in tickers:
                try:
                    name = stock.get_market_ticker_name(ticker)
                except Exception:
                    name = str(ticker)
                out.append((str(ticker), str(name)))
            return out

        raw = _guarded("pykrx:universe", _pull, timeout=FETCH_TIMEOUTS["universe"])

    instruments: list[tuple[str, str]] = []
    for ticker, name in raw or []:
        try:
            ticker_n = normalize_ticker(ticker)
        except ValueError:
            continue
        name_n = str(name or "").strip()
        if name_n:
            instruments.append((ticker_n, name_n))
    if not instruments:
        raise EmptyUniverseError("유효한 universe 종목이 없습니다.")
    return instruments


def write_universe_cache(
    market: str,
    as_of: str,
    instruments: list[tuple[str, str]],
    *,
    cache_dir: Path | str = PATHS.shareable_cache_dir,
) -> Path:
    market_n = normalize_market(market)
    as_of_n = normalize_as_of(as_of)
    clean = fetch_universe_data(
        market_n, as_of_n, fetcher=lambda _market, _date: instruments
    )
    cache = Path(cache_dir)
    cache.mkdir(parents=True, exist_ok=True)
    target = cache / f"universe_{market_n}_{as_of_n}.json"
    temporary = target.with_suffix(".json.tmp")
    temporary.write_text(
        json.dumps([[ticker, name] for ticker, name in clean], ensure_ascii=False),
        encoding="utf-8",
    )
    temporary.replace(target)
    return target


def collect_latest_universe(
    market: str,
    *,
    as_of: str | None = None,
    cache_dir: Path | str = PATHS.shareable_cache_dir,
    fetcher: Callable[[str, str], list[tuple[str, str]]] | None = None,
    max_lookback_days: int = 7,
) -> tuple[str, list[tuple[str, str]]]:
    """``as_of`` 이하 직전 거래일의 universe를 수집·저장하고 (거래일, 종목)을 돌려준다.

    factor snapshot과 같은 `recent_date_candidates`를 쓴다. 빈 응답(휴장일)만 이전
    날짜로 넘어가고, 수집 오류(시간 초과 등)는 그대로 올린다.
    """
    for candidate in recent_date_candidates(as_of, max_lookback_days):
        try:
            instruments = fetch_universe_data(market, candidate, fetcher=fetcher)
        except EmptyUniverseError:
            continue
        write_universe_cache(market, candidate, instruments, cache_dir=cache_dir)
        return candidate, instruments
    raise MarketCollectionError("최근 거래일 universe를 수집하지 못했습니다.")


def collect_universe(
    market: str,
    *,
    as_of: str | None = None,
    cache_dir: Path | str = PATHS.shareable_cache_dir,
    fetcher: Callable[[str, str], list[tuple[str, str]]] | None = None,
) -> list[tuple[str, str]]:
    _, instruments = collect_latest_universe(
        market, as_of=as_of, cache_dir=cache_dir, fetcher=fetcher
    )
    return instruments


def frame_to_ohlcv_payload(frame: Any, *, ticker: str, as_of: str) -> dict[str, Any]:
    ticker_n = normalize_ticker(ticker)
    as_of_n = normalize_as_of(as_of)
    if frame is None or not hasattr(frame, "columns") or len(frame) == 0:
        raise MarketCollectionError("OHLCV 응답이 비어 있습니다.")
    column_candidates = {
        "open": ("시가", "Open", "open"),
        "high": ("고가", "High", "high"),
        "low": ("저가", "Low", "low"),
        "close": ("종가", "Close", "close"),
        "volume": ("거래량", "Volume", "volume"),
    }
    selected = {
        field: next(
            (column for column in candidates if column in frame.columns), None
        )
        for field, candidates in column_candidates.items()
    }
    if selected["close"] is None:
        raise MarketCollectionError("OHLCV 종가 컬럼이 없습니다.")

    series: dict[str, list[Any]] = {"date": []}
    for field, column in selected.items():
        if column is not None:
            series[field] = []
    for row_index, raw_date in enumerate(frame.index):
        try:
            date_value = (
                raw_date.strftime("%Y%m%d")
                if hasattr(raw_date, "strftime")
                else datetime.fromisoformat(str(raw_date)).strftime("%Y%m%d")
            )
            row_values = {
                field: float(frame.iloc[row_index][column])
                for field, column in selected.items()
                if column is not None
            }
        except (TypeError, ValueError):
            continue
        if not all(math.isfinite(value) for value in row_values.values()):
            continue
        series["date"].append(date_value)
        for field, value in row_values.items():
            series[field].append(value)
    if not series["date"]:
        raise MarketCollectionError("유효한 OHLCV 시계열이 없습니다.")
    # **`as_of`는 요청일이고 `last_obs`가 마지막 봉이다(2026-11-12).** 상류가 멈춰도
    # 요청일은 오늘이라, as_of만 본 읽는 쪽이 3주 묵은 시계열로 12-1 모멘텀
    # (iloc[-22], iloc[-253])과 「현재가」를 냈다. 신선도는 last_obs로 판정한다.
    return {
        "ticker": ticker_n,
        "as_of": as_of_n,
        "last_obs": series["date"][-1],
        "series": series,
    }


def write_ohlcv_payload_cache(
    payload: dict[str, Any],
    *,
    ohlcv_dir: Path | str = PATHS.shareable_cache_dir / "ohlcv",
) -> Path:
    ticker_n = normalize_ticker(payload.get("ticker", ""))
    as_of_n = normalize_as_of(payload.get("as_of", ""))
    raw_series = payload.get("series")
    if not isinstance(raw_series, dict):
        raise MarketCollectionError("OHLCV series 형식이 올바르지 않습니다.")
    allowed = ("date", "open", "high", "low", "close", "volume")
    series = {
        field: list(raw_series[field])
        for field in allowed
        if isinstance(raw_series.get(field), list)
    }
    closes = series.get("close")
    if not closes:
        raise MarketCollectionError("OHLCV close 시계열이 없습니다.")
    expected = len(closes)
    if any(len(values) != expected for values in series.values()):
        raise MarketCollectionError("OHLCV 시계열 길이가 일치하지 않습니다.")
    destination = Path(ohlcv_dir)
    destination.mkdir(parents=True, exist_ok=True)
    target = destination / f"{ticker_n}_{as_of_n}.json"
    # 파일명은 요청일(캐시 키)이다. 마지막 봉 날짜를 파일 안에 따로 적는다 —
    # 읽는 쪽(shareable_store 등)은 목록형 필드만 고르므로 이 키를 무시한다.
    document: dict[str, Any] = dict(series)
    if series.get("date"):
        document["last_obs"] = str(series["date"][-1])
    temporary = target.with_suffix(".json.tmp")
    temporary.write_text(
        json.dumps(document, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    temporary.replace(target)
    return target


def write_ohlcv_cache(
    ticker: str,
    as_of: str,
    close_series: Any,
    *,
    dates: list[str] | None = None,
    ohlcv_dir: Path | str = PATHS.shareable_cache_dir / "ohlcv",
) -> Path | None:
    ticker_n = normalize_ticker(ticker)
    as_of_n = normalize_as_of(as_of)
    if close_series is None:
        return None
    values = close_series.tolist() if hasattr(close_series, "tolist") else close_series
    try:
        closes = [float(value) for value in values]
    except (TypeError, ValueError):
        return None
    if not closes:
        return None
    payload: dict[str, Any] = {"close": closes}
    if dates is not None and len(dates) == len(closes):
        payload["date"] = [str(value) for value in dates]
    return write_ohlcv_payload_cache(
        {"ticker": ticker_n, "as_of": as_of_n, "series": payload},
        ohlcv_dir=ohlcv_dir,
    )


def collect_ohlcv(
    ticker: str,
    start: str,
    end: str,
    *,
    ohlcv_dir: Path | str = PATHS.shareable_cache_dir / "ohlcv",
    fetcher: Callable[[str, str, str], Any] = _fetch_ohlcv_frame,
) -> dict[str, Any]:
    ticker_n = normalize_ticker(ticker)
    start_n = normalize_as_of(start)
    end_n = normalize_as_of(end)
    frame = fetcher(ticker_n, start_n, end_n)
    payload = frame_to_ohlcv_payload(frame, ticker=ticker_n, as_of=end_n)
    write_ohlcv_payload_cache(payload, ohlcv_dir=ohlcv_dir)
    return payload


def frame_to_payload(frame: Any, *, index_name: str, as_of: str) -> dict[str, Any]:
    index_n = normalize_index_name(index_name)
    as_of_n = normalize_as_of(as_of)
    if frame is None or not hasattr(frame, "columns") or len(frame) == 0:
        raise MarketCollectionError("market index 응답이 비어 있습니다.")

    close_column = next(
        (column for column in ("종가", "Close", "close") if column in frame.columns),
        None,
    )
    if close_column is None:
        raise MarketCollectionError("market index 종가 컬럼이 없습니다.")

    dates: list[str] = []
    closes: list[float] = []
    for raw_date, raw_close in zip(frame.index, frame[close_column]):
        try:
            if hasattr(raw_date, "strftime"):
                date_value = raw_date.strftime("%Y%m%d")
            else:
                date_value = datetime.fromisoformat(str(raw_date)).strftime("%Y%m%d")
            close_value = float(raw_close)
        except (TypeError, ValueError):
            continue
        if len(date_value) == 8 and date_value.isdigit() and math.isfinite(close_value):
            dates.append(date_value)
            closes.append(close_value)
    if not dates:
        raise MarketCollectionError("유효한 market index 시계열이 없습니다.")

    return {
        "index": index_n,
        "as_of": as_of_n,
        "series": {"date": dates, "close": closes},
    }


def write_market_index_cache(
    payload: dict[str, Any],
    *,
    root: Path | str = PATHS.shareable_root,
) -> Path:
    """지수 캐시 쓰기 — **기존 이력과 병합한다. 덮어쓰지 않는다.**

    2026-09-01 사고: 아침에 `vkospi_calibrate --collect 365`가 만든 407일
    이력을, 오후의 일간 수집기(20일 창)가 같은 파일명으로 **780바이트로
    덮었다.** 임계값 검증·소급 평가가 전부 이 이력에 걸려 있는데, 매일 도는
    잡이 1년치를 조용히 지우는 구조였다 — 짧은 창은 갱신용이지 이력의
    대체물이 아니다.

    그래서 같은 지수의 **가장 최신 기존 파일**을 읽어 날짜 기준으로 합친다
    (같은 날짜는 새 값이 이긴다). 파일명이 as_of로 갈려도 읽는 쪽이
    `sorted(glob)[-1]`을 쓰므로 최신 파일이 전체 이력을 담아야 한다.
    """
    index_n = normalize_index_name(payload.get("index", ""))
    as_of_n = normalize_as_of(payload.get("as_of", ""))
    cache_dir = Path(root) / "cache" / "indices"
    cache_dir.mkdir(parents=True, exist_ok=True)

    merged: dict[str, float] = {}
    existing = sorted(cache_dir.glob(f"market_index_{index_n}_*.json"))
    if existing:
        try:
            prior = json.loads(existing[-1].read_text(encoding="utf-8"))
            series = prior.get("series") or {}
            for d, c in zip(series.get("date") or [], series.get("close") or []):
                merged[str(d)] = float(c)
        except (OSError, ValueError, TypeError):
            # 깨진 기존 파일은 병합만 포기한다 — 새 데이터 쓰기는 계속.
            log.warning("기존 %s 캐시를 읽지 못해 병합 없이 씁니다", index_n)

    series = payload.get("series") or {}
    for d, c in zip(series.get("date") or [], series.get("close") or []):
        merged[str(d)] = float(c)          # 같은 날짜는 새 값이 이긴다

    days = sorted(merged)
    out = {
        "index": index_n,
        "as_of": as_of_n,
        "series": {"date": days, "close": [merged[d] for d in days]},
    }
    target = cache_dir / f"market_index_{index_n}_{as_of_n}.json"
    temporary = target.with_suffix(".json.tmp")
    temporary.write_text(
        json.dumps(out, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    temporary.replace(target)
    return target


def collect_market_index(
    index_name: str,
    *,
    days: int,
    as_of: str | None = None,
    root: Path | str = PATHS.shareable_root,
    fetcher: Callable[[str, str, str], Any] = _fetch_index_frame,
) -> dict[str, Any]:
    index_n = normalize_index_name(index_name)
    days_n = int(days)
    if not 1 <= days_n <= 2000:
        raise ValueError("days는 1~2000 범위여야 합니다.")
    end_s = normalize_as_of(as_of or datetime.now().strftime("%Y%m%d"))
    end = datetime.strptime(end_s, "%Y%m%d")
    start_s = (end - timedelta(days=int(days_n * 1.6) + 30)).strftime("%Y%m%d")
    frame = fetcher(start_s, end_s, index_n)
    payload = frame_to_payload(frame, index_name=index_n, as_of=end_s)
    target = write_market_index_cache(payload, root=root)
    # 돌려주는 것은 **병합된 캐시**다 — 요약의 rows·last가 파일과 같은 것을
    # 말해야 한다. 창 안의 행 수(362→350)가 줄어드는 것을 읽는 사람이 없었다.
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return payload


def collect_all(*, root: Path | str = PATHS.shareable_root) -> list[dict[str, Any]]:
    results = [collect_market_index("KOSPI", days=320, root=root)]
    try:
        results.append(collect_market_index("VKOSPI", days=20, root=root))
    except MarketCollectionError as exc:
        log.warning("VKOSPI 수집 건너뜀: %s", exc)
    return results


def collect_all_public(
    *, root: Path | str = PATHS.shareable_root
) -> list[dict[str, Any]]:
    """Collect all scheduled public datasets, isolating failures by dataset."""
    root_path = Path(root)
    cache_dir = root_path / "cache"
    summaries: list[dict[str, Any]] = []

    # **지수 수집 실패도 나머지를 막지 않는다.** 예전에는 이 한 줄만 try 밖에 있어,
    # KOSPI 지수 소스가 예외를 내면 그날 flow·VIX·ticker map·factors·universe가
    # 전부 수집되지 않았다(함수 문서는 "isolating failures by dataset"이었다).
    # 실패는 `status: error` 행으로 남기고, `main`이 그 행을 보고 종료 코드를 1로
    # 낸다 — 조용히 넘어가면 운영 감시(launchd 종료 코드)가 못 본다.
    try:
        index_payloads = collect_all(root=root_path)
    except Exception as exc:
        log.error("지수 수집 실패 — 나머지 데이터셋은 계속 수집한다: %s", exc)
        summaries.append({"dataset": "indices", "status": "error",
                          "detail": f"{type(exc).__name__}: {str(exc)[:200]}"})
        index_payloads = []
    for payload in index_payloads:
        summary = index_summary(payload)
        warn_if_stale(summary)
        summaries.append(summary)

    try:
        summary = collect_flow_daily()
        warn_if_stale(summary)
        summaries.append(summary)
    except Exception as exc:
        log.warning("외국인 순매수 이력 수집 건너뜀: %s", exc)

    try:
        summary = collect_vix_daily()
        warn_if_stale(summary, threshold=VIX_STALE_WARN_WEEKDAYS)
        summaries.append(summary)
    except Exception as exc:
        log.warning("VIX 이력 수집 건너뜀: %s", exc)

    today = datetime.now().strftime("%Y%m%d")
    try:
        mapping = collect_ticker_map(as_of=today, cache_dir=cache_dir)
        summaries.append(
            {"dataset": "ticker_map", "as_of": today, "rows": len(mapping)}
        )
    except Exception as exc:
        log.warning("ticker map 수집 건너뜀: %s", exc)

    for market in EXCHANGE_MARKETS:
        try:
            payload = collect_factor_snapshot(market, as_of=today, root=root_path)
            summaries.append(
                {
                    "dataset": "factors",
                    "market": market,
                    "as_of": payload["as_of"],
                    "fundamental_rows": len(payload["fundamentals"]),
                    "market_cap_rows": len(payload["market_caps"]),
                }
            )
        except Exception as exc:
            log.warning("%s factor 수집 건너뜀: %s", market, exc)

    for market in ("KOSPI200", "KOSDAQ150", "KOSPI200+KOSDAQ150"):
        try:
            universe_as_of, instruments = collect_latest_universe(
                market, as_of=today, cache_dir=cache_dir
            )
            summaries.append(
                {
                    "dataset": "universe",
                    "market": market,
                    "as_of": universe_as_of,
                    "rows": len(instruments),
                }
            )
        except Exception as exc:
            log.warning("%s universe 수집 건너뜀: %s", market, exc)
    return summaries


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    try:
        from dotenv import load_dotenv

        load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    except ImportError:
        pass
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", choices=("all", "indices", "ticker-map", "factors", "flow", "vix"))
    parser.add_argument("--index", choices=("KOSPI", "VKOSPI", "all"))
    parser.add_argument("--days", type=int)
    args = parser.parse_args()
    if args.dataset == "all" or (args.dataset is None and args.index is None):
        summaries = collect_all_public()
    elif args.dataset == "ticker-map":
        today = datetime.now().strftime("%Y%m%d")
        mapping = collect_ticker_map(as_of=today)
        summaries = [{"dataset": "ticker_map", "as_of": today, "rows": len(mapping)}]
    elif args.dataset == "flow":
        summary = collect_flow_daily(days=args.days or FLOW_DAILY_DAYS)
        warn_if_stale(summary)
        summaries = [summary]
    elif args.dataset == "vix":
        summary = collect_vix_daily(days=args.days or VIX_DAILY_DAYS)
        warn_if_stale(summary, threshold=VIX_STALE_WARN_WEEKDAYS)
        summaries = [summary]
    elif args.dataset == "factors":
        summaries = []
        for market in EXCHANGE_MARKETS:
            payload = collect_factor_snapshot(market)
            summaries.append(
                {
                    "dataset": "factors",
                    "market": market,
                    "as_of": payload["as_of"],
                    "fundamental_rows": len(payload["fundamentals"]),
                    "market_cap_rows": len(payload["market_caps"]),
                }
            )
    elif args.dataset == "indices" or args.index == "all":
        results = collect_all()
        summaries = [dict(index_summary(p), latest_close=p["series"]["close"][-1])
                     for p in results]
        for summary in summaries:
            warn_if_stale(summary)
    else:
        default_days = 320 if args.index == "KOSPI" else 20
        results = [collect_market_index(args.index, days=args.days or default_days)]
        summaries = [dict(index_summary(p), latest_close=p["series"]["close"][-1])
                     for p in results]
        for summary in summaries:
            warn_if_stale(summary)
    print(json.dumps(summaries, ensure_ascii=False))
    # 격리한 실패가 있으면 0으로 끝내지 않는다(위 `collect_all_public` 주석).
    return 1 if any(row.get("status") == "error" for row in summaries) else 0


if __name__ == "__main__":
    raise SystemExit(main())
