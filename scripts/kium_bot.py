#!/usr/bin/env python3
"""
키움봇 (kium_bot) — 5단계 모멘텀 스캐너 (v3.16).

KOSPI200 universe(또는 KOSDAQ150/KOSPI200+KOSDAQ150)에 대해 12-1 모멘텀
(Jegadeesh & Titman 1993) 스코어를 산출 → Top N 정렬 출력.

- 12-1 정의: 12개월 전 → 1개월 전 까지의 누적 수익률.
  최근 1개월(skip)은 단기 reversal 효과 차단을 위해 제외.
  수식: score = (P[t-skip] / P[t-lookback]) - 1
        (lookback=252거래일 ≈ 12개월, skip=21거래일 ≈ 1개월)

- 생존편향(survivorship bias) 주의:
  pykrx는 현재 상장 중인 종목만 반환 → 과거 기간에 상장폐지된 종목은
  스캔 universe에서 누락. 이로 인해 모멘텀 수익률이 1~2%p 과대 추정.
  v3.16에서는 명시 경고만, v3.18+에서 해소(historical PIT universe).

- mode='fast' 디폴트: Shareable API/전용 수집기 + 순수계산만 (LLM 무호출).

API:
  fetch_universe(market="KOSPI200") -> list[(ticker, name)]
  compute_momentum_score(prices, lookback_days, skip_days) -> float | None
  scan_universe(market, top_n, lookback_days, skip_days) -> list[dict]
  format_scan_result(results, top_n) -> str
  run(action="scan", top_n=10, market="KOSPI200") -> (str, list)

라우터 entrypoint: run(). 텔레그램·웹 UI 공통.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd  # v3.17: 변동성·MA 계산용
import series_cache as sc
from data_api_client import DataAPIError, ShareableDataClient, data_api_enabled
from market_data_collector import (
    collect_market_index,
    collect_ohlcv,
    fetch_universe_data,
    write_universe_cache,
)
from slot_budget import UNKNOWN_EQUITY_WEIGHT
from storage_paths import PATHS

log = logging.getLogger("kium_bot")

# ─── 캐시 ────────────────────────────────────────────

UNIVERSE_TTL_SEC = 24 * 60 * 60  # 24h — universe는 하루 1회 갱신으로 충분
PRICE_TTL_SEC = 1 * 60 * 60  # 1h — 같은 날 반복 스캔 시 캐시

# in-memory cache: key=(market, date), value=(timestamp, list[(ticker, name)])
_UNIVERSE_CACHE: dict[str, tuple[float, list[tuple[str, str]]]] = {}
_DATA_API_CLIENT = ShareableDataClient()

_DISK_CACHE_DIR: Path = PATHS.shareable_cache_dir


# ─── universe (KRX 지수 구성종목) ───────────────────


def _disk_cache_path(market: str, date: str) -> Path:
    return _DISK_CACHE_DIR / f"universe_{market}_{date}.json"


def _load_disk_cache(market: str, date: str) -> list[tuple[str, str]] | None:
    p = _disk_cache_path(market, date)
    if not p.exists():
        return None
    try:
        if time.time() - p.stat().st_mtime >= UNIVERSE_TTL_SEC:
            return None
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, list) or not data:
            return None
        # JSON list of [ticker, name] pairs
        return [(str(t), str(n)) for t, n in data]
    except Exception as e:
        log.warning(f"universe 디스크 캐시 로드 실패 — fresh fetch: {e}")
        return None


def _save_disk_cache(market: str, date: str, lst: list[tuple[str, str]]) -> None:
    if not lst:
        log.info(f"universe 디스크 캐시 skip — 빈 응답 (market={market}, date={date})")
        return
    try:
        write_universe_cache(market, date, lst, cache_dir=_DISK_CACHE_DIR)
    except Exception as e:
        log.warning(f"universe 디스크 캐시 저장 실패 — 무시: {e}")


def _fetch_universe_raw(market: str, date: str) -> list[tuple[str, str]]:
    """호환 wrapper. 실제 외부 수집 구현은 market_data_collector가 소유한다."""
    return fetch_universe_data(market, date)


def fetch_universe(market: str = "KOSPI200", force_refresh: bool = False) -> list[tuple[str, str]]:
    """24h 캐시 (in-memory + 디스크). market ∈ {KOSPI200, KOSDAQ150, KOSPI200+KOSDAQ150}."""
    market = (market or "KOSPI200").strip().upper()
    today = datetime.now().strftime("%Y%m%d")
    key = f"{market}_{today}"

    stale_api_universe: list[tuple[str, str]] | None = None
    if not force_refresh:
        cached = _UNIVERSE_CACHE.get(key)
        if cached:
            ts, lst = cached
            if time.time() - ts < UNIVERSE_TTL_SEC:
                return lst

        if data_api_enabled():
            try:
                payload = _DATA_API_CLIENT.latest_universe(market)
                if payload is not None and payload["as_of"] == today:
                    api_universe = [
                        (item["ticker"], item["name"])
                        for item in payload["instruments"]
                    ]
                    _UNIVERSE_CACHE[key] = (time.time(), api_universe)
                    return api_universe
                if payload is not None:
                    stale_api_universe = [
                        (item["ticker"], item["name"])
                        for item in payload["instruments"]
                    ]
            except (DataAPIError, ValueError) as exc:
                log.debug(
                    "Shareable Data API universe 실패 — 기존 캐시 사용 (%s): %s",
                    market,
                    exc,
                )

        disk = _load_disk_cache(market, today)
        if disk is not None:
            _UNIVERSE_CACHE[key] = (time.time(), disk)
            return disk

    try:
        lst = _fetch_universe_raw(market, today)
    except Exception as exc:
        if stale_api_universe:
            log.warning(
                "universe 최신 갱신 실패 — 마지막 Shareable 캐시 사용 (%s, %s): %s",
                market,
                payload["as_of"],
                exc,
            )
            return stale_api_universe
        raise
    # v3.21 — 빈 list면 in-memory + 디스크 둘 다 캐시 skip. 다음 호출에서 다시 fetch.
    # 휴장일/네트워크 오류 같은 일시적 빈 응답을 24h 영속화하는 함정 차단.
    if lst:
        _UNIVERSE_CACHE[key] = (time.time(), lst)
        _save_disk_cache(market, today, lst)
    else:
        log.warning(f"universe fetch 빈 응답 — 캐시 skip (market={market}, date={today}). 휴장일 또는 네트워크 오류 의심.")
    return lst


# ─── OHLCV ──────────────────────────────────────────


def _close_frame(payload: dict):
    """OHLCV payload → 종가 DataFrame. **마지막 봉 날짜를 `attrs["last_obs"]`에 싣는다.**

    예전에는 종가 배열만 꺼내고 날짜를 버렸다. 모멘텀은 봉 위치(iloc[-22],
    iloc[-253])로 계산하므로, 3주 전에 멈춘 시계열도 그럴듯한 점수와 「현재가」를
    냈다 — 다른 구간의 수익률이고 3주 전 가격인데 표시가 없었다(2026-11-12).
    """
    df = pd.DataFrame({"종가": payload["series"]["close"]})
    last = sc.last_obs_of(payload, "ohlcv")
    if last:
        df.attrs["last_obs"] = last
    return df


def _fetch_ohlcv_raw(ticker: str, start: str, end: str):
    """호환 wrapper. 실제 수집·캐시 쓰기는 market_data_collector가 소유한다."""
    return _close_frame(collect_ohlcv(ticker, start, end))


def _load_ohlcv(ticker: str, start: str, end: str):
    """API 우선 OHLCV 읽기. 최신 기준일이 다르면 전용 수집기를 사용한다."""
    if data_api_enabled():
        try:
            payload = _DATA_API_CLIENT.latest_ohlcv(ticker)
            if payload is not None and payload["as_of"] == end:
                return _close_frame(payload)
        except (DataAPIError, ValueError) as exc:
            log.debug(
                "Shareable Data API OHLCV 실패 — collector 사용 (%s): %s", ticker, exc
            )
    return _fetch_ohlcv_raw(ticker, start, end)


# ─── KOSPI 지수 + VKOSPI fetch (v3.17) ──────────────


# 지수는 마지막 관측일이 달력 4일 안일 때만 "현재"로 쓴다(금요일 값은 화요일까지).
# 기준은 계약표가 원본이고, KOSPI·VKOSPI 모두 이 봇에서는 같은 4일을 쓴다.
INDEX_MAX_AGE_DAYS = sc.CONTRACTS["index_kospi"]["max_age_days"]


def _recent_market_index_payload(payload: dict | None, *,
                                 max_age_days: int = INDEX_MAX_AGE_DAYS):
    """지수 payload → 종가 Series. **마지막 관측일이 낡았으면 None.**

    판정은 `as_of`(요청일)가 아니라 날짜 배열의 마지막 값으로 한다. 돌려주는
    Series의 `attrs["last_obs"]`에 그 날짜를 싣는다 — 화면이 기준일을 말하게.
    """
    if not payload:
        return None
    try:
        dates = payload["series"]["date"]
        closes = payload["series"]["close"]
        age = sc.age_days(dates[-1])
        if (age is None or age < 0 or age > max_age_days
                or len(dates) != len(closes)):
            return None
        out = pd.Series(closes)
        out.attrs["last_obs"] = sc.norm_day(dates[-1])
        return out
    except (KeyError, IndexError, TypeError, ValueError):
        return None


def _index_last_obs(payload) -> str | None:
    try:
        return sc.last_obs_of(payload)
    except Exception:  # noqa: BLE001
        return None


def _collect_market_index(index_name: str, *, days: int) -> dict:
    return collect_market_index(index_name, days=days)


def fetch_kospi_close(days: int = 280):
    """KOSPI 일봉 종가 시리즈 (pd.Series). 영업일 days개 안전 확보."""
    if data_api_enabled():
        try:
            cached = _recent_market_index_payload(
                _DATA_API_CLIENT.latest_market_index("KOSPI")
            )
            if cached is not None and len(cached) >= min(int(days), 200):
                return cached
        except (DataAPIError, ValueError) as exc:
            log.debug("KOSPI Data API 실패 — collector 갱신: %s", exc)
    try:
        payload = _collect_market_index("KOSPI", days=int(days))
    except Exception as e:
        log.warning(f"KOSPI fetch 실패: {e}")
        return None
    # **폴백 경로도 같은 4일 규칙을 지난다(2026-11-12).** 수집기는 "병합된 캐시"를
    # 돌려주므로, 상류가 멈추면 방금 받아 왔어도 끝이 몇 주 전이다. 예전에는
    # 신선도 검사가 API 경로에만 있어서 그 낡은 시계열이 그대로 200일선·패닉
    # 판정에 들어갔다(2026-09-17~10-08). 낡았으면 None — 아래 판정이 「판정 불가」가 된다.
    fresh = _recent_market_index_payload(payload)
    if fresh is None:
        log.warning("KOSPI 지수를 새로 받았는데도 낡았다(마지막 %s, 허용 %d일) — "
                    "판정 불가로 둔다", _index_last_obs(payload), INDEX_MAX_AGE_DAYS)
    return fresh


def fetch_vkospi_latest():
    """VKOSPI 최신 종가 (단일 float). 실패 시 None."""
    if data_api_enabled():
        try:
            cached = _recent_market_index_payload(
                _DATA_API_CLIENT.latest_market_index("VKOSPI")
            )
            if cached is not None:
                return float(cached.iloc[-1])
        except (DataAPIError, ValueError) as exc:
            log.debug("VKOSPI Data API 실패 — collector 갱신: %s", exc)
    try:
        payload = _collect_market_index("VKOSPI", days=20)
    except Exception as e:
        log.warning(f"VKOSPI fetch 실패: {e}")
        return None
    # 폴백도 같은 규칙 — 급등 뒤 수집이 멈추면 캐시는 조용한 옛 값을 돌려준다.
    fresh = _recent_market_index_payload(payload)
    if fresh is None or len(fresh) == 0:
        log.warning("VKOSPI를 새로 받았는데도 낡았거나 비었다(마지막 %s) — 쓰지 않는다",
                    _index_last_obs(payload))
        return None
    return float(fresh.iloc[-1])


# ─── 모멘텀 스코어 ──────────────────────────────────


def compute_momentum_score(
    prices,
    lookback_days: int = 252,
    skip_days: int = 21,
) -> float | None:
    """12-1 J&T 모멘텀 스코어.

    Args:
      prices: 종가 시퀀스 (pd.Series 또는 list/tuple). 시간순 오름차순.
      lookback_days: 과거 조회 거리 (252 ≈ 1년 영업일).
      skip_days: 최근 제외 일수 (21 ≈ 1개월).

    Returns:
      score = (P[t-skip] / P[t-lookback]) - 1
      예: 0.18 → +18%. None 반환은 데이터 부족 또는 비정상.
    """
    try:
        n = len(prices)
    except TypeError:
        return None
    if n < lookback_days + 1:
        return None
    if skip_days < 0 or lookback_days <= skip_days:
        return None

    # iloc은 pd.Series, [-x]은 list 둘 다 지원
    def at(i: int) -> float:
        if hasattr(prices, "iloc"):
            return float(prices.iloc[i])
        return float(prices[i])

    p_recent = at(-skip_days - 1)
    p_old = at(-lookback_days - 1)
    if p_old <= 0:
        return None
    return (p_recent / p_old) - 1.0


# ─── universe 스캔 ──────────────────────────────────


# 마지막 `scan_universe` 호출의 커버리지(몇 종목 중 몇 종목이 점수를 받았나).
# `scan_universe`의 반환형(list)을 바꾸지 않으려고 모듈에 둔다 — 같은 프로세스에서
# 스캔이 겹치면 마지막 것이 남는다. 정확한 짝이 필요하면 `scan_with_coverage`를 쓴다.
LAST_SCAN_COVERAGE: dict = {}


def scan_with_coverage(
    market: str = "KOSPI200",
    top_n: int = 10,
    lookback_days: int = 252,
    skip_days: int = 21,
    universe: list[tuple[str, str]] | None = None,
    log_path=None,
) -> tuple[list[dict], dict]:
    """universe 전체 모멘텀 스캔 → (Top N, 커버리지).

    커버리지: {universe, scored, fetch_failed, short, stale, undated,
               as_of_min, as_of_max, skipped: [(ticker, 이유), ...]}

    **빠진 종목을 센다(2026-11-12).** 예전에는 시세 조회 실패·이력 부족이 DEBUG
    한 줄로 사라져, 200종목 중 120종목만으로 낸 순위도 같은 얼굴로 나갔다.
    마지막 봉이 계약(`series_cache` ohlcv)보다 낡은 종목은 점수를 내지 않는다.
    """
    if universe is None:
        universe = fetch_universe(market=market)

    today = datetime.now()
    # 영업일 252개를 안전하게 확보하려면 캘린더일 ~400일 fetch
    start_date = (today - timedelta(days=int(lookback_days * 1.6) + 30)).strftime("%Y%m%d")
    end_date = today.strftime("%Y%m%d")

    results: list[dict] = []
    skipped: list[tuple[str, str]] = []
    counts = {"fetch_failed": 0, "short": 0, "stale": 0, "undated": 0}
    seen_days: list[str] = []
    for ticker, name in universe:
        try:
            df = _load_ohlcv(ticker, start_date, end_date)
        except Exception as e:
            log.debug(f"{ticker} ohlcv 호출 실패: {e}")
            counts["fetch_failed"] += 1
            skipped.append((ticker, "시세 조회 실패"))
            continue
        if df is None or len(df) < lookback_days + 1:
            counts["short"] += 1
            skipped.append((ticker, "이력 부족"))
            continue

        # collector/호환 테스트의 한국어·영어 종가 컬럼을 모두 허용.
        close = None
        for col in ("종가", "Close", "close"):
            if hasattr(df, "columns") and col in df.columns:
                close = df[col]
                break
        if close is None:
            counts["short"] += 1
            skipped.append((ticker, "종가 컬럼 없음"))
            continue

        # 마지막 봉이 낡았으면 점수를 내지 않는다. 날짜를 모르는 자료(옛 캐시·주입)는
        # 판정할 수 없으므로 통과시키되 따로 센다.
        last_obs = (getattr(df, "attrs", None) or {}).get("last_obs")
        current, why = sc.bar_freshness(last_obs)
        if current is False:
            counts["stale"] += 1
            skipped.append((ticker, f"시세 낡음({why})"))
            continue
        if current is None:
            counts["undated"] += 1
        else:
            seen_days.append(last_obs)

        score = compute_momentum_score(close, lookback_days, skip_days)
        if score is None:
            counts["short"] += 1
            skipped.append((ticker, "점수 계산 불가"))
            continue

        try:
            current_price = float(close.iloc[-1])
            ret_1m = (
                float(close.iloc[-1]) / float(close.iloc[-skip_days - 1]) - 1.0
                if len(close) > skip_days else None
            )
            ret_12m = (
                float(close.iloc[-1]) / float(close.iloc[-lookback_days - 1]) - 1.0
                if len(close) > lookback_days else None
            )
        except Exception:
            counts["short"] += 1
            skipped.append((ticker, "수익률 계산 불가"))
            continue

        results.append({
            "ticker": ticker,
            "name": name,
            "score": score,
            "current_price": current_price,
            "return_1m": ret_1m,
            "return_12m": ret_12m,
            "as_of": last_obs,
        })

    coverage = {
        "universe": len(universe), "scored": len(results), **counts,
        "as_of_min": min(seen_days) if seen_days else None,
        "as_of_max": max(seen_days) if seen_days else None,
        "skipped": skipped,
    }
    if skipped:
        log.warning("키움 스캔 %d종목 중 %d종목 제외(시세 실패 %d · 이력 부족 %d · 낡음 %d)",
                    len(universe), len(skipped), counts["fetch_failed"],
                    counts["short"], counts["stale"])

    results.sort(key=lambda r: r["score"], reverse=True)
    # **자르기 전에 남긴다(2026-09-02).** Top N만 기록하면 「고른 것이 값을
    # 더했나」를 영영 못 묻는다 — 바로 아래 순위를 대조군으로 함께 남긴다.
    # 기록 실패는 스캔을 멈추지 않는다.
    if log_path is not None:
        try:
            import bot_signal_log as _bsl
            _bsl.log_ranked("kium", results,
                            at=datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
                            top_n=int(top_n), path=log_path,
                            extra_of=lambda r: {"return_12m": r.get("return_12m"),
                                                "return_1m": r.get("return_1m")})
        except Exception as e:                                  # noqa: BLE001
            log.warning(f"봇 신호 기록 실패(무시): {e}")
    return results[: int(top_n)], coverage


def scan_universe(
    market: str = "KOSPI200",
    top_n: int = 10,
    lookback_days: int = 252,
    skip_days: int = 21,
    universe: list[tuple[str, str]] | None = None,
    log_path=None,
) -> list[dict]:
    """universe 전체 모멘텀 스캔 → Top N (점수 내림차순).

    Args:
      market: 'KOSPI200' / 'KOSDAQ150' / 'KOSPI200+KOSDAQ150'
      top_n: 상위 N개
      lookback_days, skip_days: 12-1 파라미터
      universe: 직접 universe 주입 (테스트용)

    각 dict 필드:
      ticker, name, score, current_price, return_1m, return_12m, as_of(마지막 봉)

    커버리지는 `LAST_SCAN_COVERAGE`에 남는다(계산은 `scan_with_coverage`).
    """
    results, coverage = scan_with_coverage(
        market=market, top_n=top_n, lookback_days=lookback_days,
        skip_days=skip_days, universe=universe, log_path=log_path)
    LAST_SCAN_COVERAGE.clear()
    LAST_SCAN_COVERAGE.update(coverage)
    return results


def format_coverage(coverage: dict | None) -> str:
    """커버리지 한 줄(순수). 정보가 없으면 빈 문자열."""
    if not coverage or not coverage.get("universe"):
        return ""
    total, scored = coverage["universe"], coverage.get("scored", 0)
    parts = [f"스캔 {total}종목 중 {scored}종목 산출"]
    excluded = [(label, coverage.get(key, 0)) for label, key in
                (("시세 실패", "fetch_failed"), ("이력 부족", "short"), ("시세 낡음", "stale"))]
    excluded = [f"{label} {n}" for label, n in excluded if n]
    if excluded:
        parts.append("제외 " + " · ".join(excluded))
    lo, hi = coverage.get("as_of_min"), coverage.get("as_of_max")
    if hi:
        span = sc.fmt_day(hi) if lo == hi else f"{sc.fmt_day(lo)}~{sc.fmt_day(hi)}"
        parts.append(f"시세 기준일 {span}")
    if coverage.get("undated"):
        parts.append(f"기준일 불명 {coverage['undated']}")
    mark = "⚠️ " if total and scored / total < COVERAGE_MIN else "🧾 "
    return mark + " · ".join(parts)


# 점수를 받은 종목이 universe의 이 비율보다 적으면 순위를 「부분 유니버스」로 표시한다.
COVERAGE_MIN = sc.CONTRACTS["ohlcv"]["min_coverage"]


# ─── 출력 포맷 ──────────────────────────────────────


def format_scan_result(
    results: list[dict],
    top_n: int | None = None,
    crash_signals: dict | None = None,
    weight: dict | None = None,
    coverage: dict | None = None,
) -> str:
    """Top N 모멘텀 스캔 결과 → 사용자 친화 텍스트 (텔레그램·웹 UI 공통).

    v3.17: crash_signals/weight dict 옵션 — 헤더에 경고·비중 권고 섹션 추가.
    coverage(선택): `scan_with_coverage`의 커버리지 — 몇 종목이 빠졌는지와 시세
    기준일을 한 줄로 붙인다.
    """
    coverage_line = format_coverage(coverage)
    if not results:
        return (
            "📊 키움봇 모멘텀 스캔\n"
            "(결과 없음 — universe가 비었거나 가격 데이터 부족)"
            + (f"\n{coverage_line}" if coverage_line else "")
        )
    lines: list[str] = [
        f"📊 키움봇 모멘텀 스캔 (12-1 J&T) — Top {len(results)}",
        "⚠️ 생존편향 주의 — 현재 상장 종목 기준 (1~2%p 과대 추정 가능)",
    ]
    if coverage_line:
        lines.append(coverage_line)
    if crash_signals:
        lines.append("")
        lines.append(crash_signals.get("recommendation", ""))
        if crash_signals.get("kospi_as_of"):
            lines.append(f"  (KOSPI 지수 기준일 {sc.fmt_day(crash_signals['kospi_as_of'])})")
        vol = crash_signals.get("vol_spike", {})
        panic = crash_signals.get("market_panic", {})
        rev = crash_signals.get("momentum_reversal", {})
        def _flag(s):
            return "🚨" if s.get("hit") else "✓"
        ratio = vol.get("ratio")
        ret_w = panic.get("return_window")
        avg = rev.get("avg_return_1m")
        lines.append(
            f"  {_flag(vol)} 변동성 급등 (21d/63d ratio = "
            f"{ratio:.2f})" if ratio is not None
            else f"  {_flag(vol)} 변동성 급등 (데이터 부족)"
        )
        lines.append(
            f"  {_flag(panic)} 시장 패닉 (KOSPI 20일 = "
            f"{(ret_w * 100):+.1f}%)" if ret_w is not None
            else f"  {_flag(panic)} 시장 패닉 (데이터 부족)"
        )
        lines.append(
            f"  {_flag(rev)} 모멘텀 내부 역전 (Top 평균 1M = "
            f"{(avg * 100):+.1f}%)" if avg is not None
            else f"  {_flag(rev)} 모멘텀 내부 역전 (데이터 부족)"
        )
    if weight:
        eq = (weight.get("equity_weight") or 0) * 100
        bd = (weight.get("bond_weight") or 0) * 100
        reason = weight.get("reason", "")
        lines.append("")
        lines.append(f"📐 권장 비중: 주식 {eq:.0f}% / 채권 {bd:.0f}%")
        if reason:
            lines.append(f"   {reason}")
        # **봇이 「주식 70%」라고만 말하면 사람은 그 규칙이 검증된 것으로 읽는다.**
        # 2026-09-02 백테스트: 200일선 다리는 수익만 깎고 MDD를 못 줄였다
        # (VKOSPI 다리가 일한다). 판정선(회전 검정 백분위 95)은 못 넘었으므로
        # 규칙은 그대로 두고, 그 사실을 같이 보여준다.
        try:
            import weight_rule_backtest as _wrb
            lines.append(f"   {_wrb.verification_note(_wrb.load_validation())}")
        except Exception:                                   # noqa: BLE001
            pass
    lines.append("")
    for i, r in enumerate(results, 1):
        score_pct = (r.get("score") or 0) * 100
        ret_1m_v = r.get("return_1m")
        ret_1m_pct = (ret_1m_v * 100) if ret_1m_v is not None else None
        cur = r.get("current_price") or 0
        ret_1m_str = f"{ret_1m_pct:+5.1f}%" if ret_1m_pct is not None else "  N/A"
        lines.append(
            f"{i:>2}. {r['name']} ({r['ticker']})  "
            f"점수 {score_pct:+6.1f}%  최근1M {ret_1m_str}  현재 {cur:,.0f}원"
        )
    return "\n".join(lines)


# ─── 3중 모멘텀 크래시 감지 (v3.17) ───────────────
# AQR Daniel & Moskowitz (2016) "Momentum Crashes" 단순화 구현.
# 신호 1: 변동성 급등 (21일 vol > 63일 vol × 1.5)
# 신호 2: 시장 패닉 (KOSPI 20일 누적 수익률 ≤ -10%)
# 신호 3: 모멘텀 내부 역전 (Top 10 종목 최근 1개월 평균 수익률 < 0)
# 2개 이상 hit → 보수적 운용 권고.


def compute_volatility_spike(
    close,
    short_window: int = 21,
    long_window: int = 63,
    threshold: float = 1.5,
) -> dict:
    """변동성 급등 신호. close = 종가 시리즈 (pd.Series 또는 list)."""
    if close is None:
        return {"short_vol": None, "long_vol": None, "ratio": None,
                "hit": False, "threshold": threshold}
    if hasattr(close, "pct_change"):
        returns = close.pct_change().dropna()
    else:
        try:
            ser = pd.Series([float(x) for x in close])
        except (TypeError, ValueError):
            return {"short_vol": None, "long_vol": None, "ratio": None,
                    "hit": False, "threshold": threshold}
        returns = ser.pct_change().dropna()
    if len(returns) < long_window:
        return {"short_vol": None, "long_vol": None, "ratio": None,
                "hit": False, "threshold": threshold}
    short_std = float(returns.iloc[-short_window:].std())
    long_std = float(returns.iloc[-long_window:].std())
    if long_std <= 0:
        return {"short_vol": short_std, "long_vol": long_std, "ratio": None,
                "hit": False, "threshold": threshold}
    short_vol = short_std * (252 ** 0.5)  # 연환산
    long_vol = long_std * (252 ** 0.5)
    ratio = short_std / long_std  # ratio는 std 단위 비교 (연환산 무관)
    return {
        "short_vol": short_vol, "long_vol": long_vol, "ratio": ratio,
        "hit": ratio > threshold, "threshold": threshold,
    }


def compute_market_panic(
    kospi_close,
    window: int = 20,
    threshold: float = -0.10,
) -> dict:
    """시장 패닉 신호 — KOSPI window일 누적 수익률 ≤ threshold."""
    if kospi_close is None:
        return {"return_window": None, "hit": False,
                "threshold": threshold, "window": window}
    if hasattr(kospi_close, "iloc"):
        ser = kospi_close
    else:
        try:
            ser = pd.Series([float(x) for x in kospi_close])
        except (TypeError, ValueError):
            return {"return_window": None, "hit": False,
                    "threshold": threshold, "window": window}
    if len(ser) < window + 1:
        return {"return_window": None, "hit": False,
                "threshold": threshold, "window": window}
    p_now = float(ser.iloc[-1])
    p_old = float(ser.iloc[-window - 1])
    if p_old <= 0:
        return {"return_window": None, "hit": False,
                "threshold": threshold, "window": window}
    ret = (p_now / p_old) - 1.0
    return {
        "return_window": ret, "hit": ret <= threshold,
        "threshold": threshold, "window": window,
    }


def compute_momentum_reversal(
    top_results: list[dict] | None,
    top_n: int = 10,
) -> dict:
    """모멘텀 내부 역전 — Top N 종목 최근 1개월 평균 수익률 < 0."""
    if not top_results:
        return {"avg_return_1m": None, "hit": False, "n_evaluated": 0}
    subset = top_results[: int(top_n)]
    rets = [r.get("return_1m") for r in subset
            if r.get("return_1m") is not None]
    if not rets:
        return {"avg_return_1m": None, "hit": False, "n_evaluated": 0}
    avg = sum(rets) / len(rets)
    return {"avg_return_1m": avg, "hit": avg < 0,
            "n_evaluated": len(rets)}


def detect_crash_signals(
    kospi_close=None,
    top_results: list[dict] | None = None,
    threshold_count: int = 2,
) -> dict:
    """3중 크래시 통합 감지. dict 반환 — 호출 측이 출력 결정."""
    vol = compute_volatility_spike(kospi_close)
    panic = compute_market_panic(kospi_close)
    rev = compute_momentum_reversal(top_results)
    hits = sum(1 for s in (vol, panic, rev) if s.get("hit"))
    # **계산하지 못한 신호를 '안 걸림'으로 세지 않는다.** 지수가 없으면 변동성·패닉
    # 두 신호는 hit=False가 아니라 미판정이다. 예전에는 이 경우에도 "✅ 크래시 신호
    # 없음 — 정상 운용"이 나갔다 — 지수 캐시가 멈춘 동안 급락이 와도 같은 문구였다.
    undetermined = [
        label for label, sig, key in (
            ("변동성 급등", vol, "ratio"),
            ("시장 패닉", panic, "return_window"),
            ("모멘텀 역전", rev, "avg_return_1m"),
        ) if sig.get(key) is None
    ]
    gap = (f" (판정 불가 {len(undetermined)}개: {', '.join(undetermined)})"
           if undetermined else "")
    if hits >= threshold_count:
        rec = (
            f"⚠️ 보수적 운용 권고 — 3중 신호 중 {hits}개 hit. "
            f"비중 30%로 강제 축소 검토 (AQR D&M 2016 룰).{gap}"
        )
    elif hits == 1:
        rec = f"📊 1개 신호 hit — 모니터링 강화.{gap}"
    elif undetermined:
        rec = ("❔ 크래시 신호 판정 불가 — "
               f"{', '.join(undetermined)}을(를) 계산하지 못했습니다. "
               "정상으로 읽지 마세요.")
    else:
        rec = "✅ 크래시 신호 없음 — 정상 운용."
    return {
        "vol_spike": vol, "market_panic": panic,
        "momentum_reversal": rev, "hits": hits,
        "threshold_count": threshold_count, "recommendation": rec,
        "undetermined": undetermined,
        "determined": not undetermined,
        # 지수의 마지막 관측일(있으면) — 화면이 「언제 기준인가」를 말하게 한다.
        "kospi_as_of": (getattr(kospi_close, "attrs", None) or {}).get("last_obs"),
    }


# ─── VKOSPI 비중 룰 (v3.17 → v3.64 임계값 실측 교체) ──

# **이 값은 유래가 있다.** v3.17의 >30 / <15는 "VKOSPI는 보통 15~30을
# 오간다"는 교과서 상식에서 가져온 상수였고, 이 시장에서 재보니 틀렸다.
#
#   2026-09-01 실측 · KRX OPEN API · 407거래일(20241226~20260831)
#     최저 17.67 · p20 20.69 · 중앙 28.40 · p80 60.59 · 최고 96.94
#     기존 임계값: 상단(>30) 198일 48.6% · **하단(<15) 0일 — 죽은 가지**
#
# 이 계열이 진짜 변동성지수인지는 음성 대조로 확인했다: KOSPI 20일 실현
# 변동성(연율)과 상관 +0.837, 배수 중앙 1.28 — 내재>실현이라는 정상 부호다.
#
# 임계값은 분포의 상·하위 20%로 잡는다. 레벨을 백분위로 정하면 "평소보다
# 불안하면 채권, 평소보다 잔잔하면 주식"이라는 **뜻**이 유지된다.
VKOSPI_HIGH = 60.6   # p80. 초과 81일(19.9%)
VKOSPI_LOW = 20.7    # p20. 미만 82일(20.1%)

# **아직 증명된 규칙이 아니다.** 362일 모의(주식/채권 연3%)에서 고정 70%
# 대비 누적 +106.8%→+106.0%(동급), MDD 28.29%→24.40%, 샤프 1.65→1.82로
# 개선됐고 상단 임계 45~75 구간에서 결과가 평평했다(과최적화 아님). 그러나
# ① MDD 개선은 2026년 급락 **한 번**에 전부 기대고 있고, ② VKOSPI 밴드별
# 향후 20일 KOSPI 수익률 차이는 순환이동 순열검정 p=0.061로 우연과 구분되지
# 않는다(독립창 17개뿐 — 유의성 확보엔 5~9년 필요).
# 그래서 이건 "수익을 올리는 규칙"이 아니라 **방어 규칙**으로만 붙인다.
VKOSPI_MEASURED_AT = "2026-09-01"
VKOSPI_MEASURED_N = 407

# **위 두 상수는 초기값(폴백)일 뿐이다.** 실제로 도는 값은 승인 원장의 마지막
# 항목이다 — 분기 재측정에서 사람이 승인한 값. 자동 갱신을 쓰지 않는 이유와
# 원장의 형태는 `vkospi_threshold_review` 상단에 적혀 있다.
VKOSPI_LEDGER_FILE = PATHS.private_state_dir / "vkospi_thresholds.json"


def active_thresholds() -> tuple[float, float, str]:
    """지금 유효한 (상단, 하단, 출처). 원장을 못 읽으면 초기값으로 돈다.

    **원장이 없는 것과 깨진 것을 구분한다.** 없으면 조용히 초기값이지만,
    깨졌으면 경고를 남긴다 — 승인 이력이 사라진 채로 도는 것은 사고다.
    """
    try:
        import vkospi_threshold_review as _vtr

        if not VKOSPI_LEDGER_FILE.exists():
            return VKOSPI_HIGH, VKOSPI_LOW, "코드 초기값"
        ledger = _vtr.load_ledger(VKOSPI_LEDGER_FILE)
        return _vtr.active_thresholds(
            ledger, fallback_high=VKOSPI_HIGH, fallback_low=VKOSPI_LOW)
    except Exception as exc:  # noqa: BLE001
        log.warning("VKOSPI 임계값 원장을 읽지 못했다 — 초기값으로 돈다: %s", exc)
        return VKOSPI_HIGH, VKOSPI_LOW, "코드 초기값(원장 읽기 실패)"


def compute_weight_recommendation(
    vkospi: float | None = None,
    kospi_close=None,
    ma_window: int = 200,
    thresholds: tuple[float, float] | None = None,
) -> dict:
    """주식/채권 비중 룰.

    1차 (KOSPI 200일선): 위 → 주식 70%, 아래 → 50% (균형)
    2차 (VKOSPI):       > VKOSPI_HIGH → 채권 +10%p,
                        < VKOSPI_LOW  → 주식 +10%p
    클램프: 주식 30~90%.

    임계값의 유래와 한계는 모듈 상단 주석을 볼 것. 요약하면 **분포에서 잰
    값이고, 방어 규칙으로만 쓴다.**
    """
    # 200일선을 판정하지 못하면 **보수 기본값**(50%, 200일선 아래와 같은 값)이다.
    # 예전 디폴트는 70% — 모르는 것이 "200일선 위"와 같은 값으로 나갔다.
    base_equity = UNKNOWN_EQUITY_WEIGHT
    parts: list[str] = []
    kospi_above_ma = None

    if kospi_close is not None:
        if hasattr(kospi_close, "iloc"):
            ser = kospi_close
        else:
            try:
                ser = pd.Series([float(x) for x in kospi_close])
            except (TypeError, ValueError):
                ser = None
        if ser is not None and len(ser) >= ma_window:
            current = float(ser.iloc[-1])
            ma = float(ser.iloc[-ma_window:].mean())
            kospi_above_ma = current > ma
            if kospi_above_ma:
                base_equity = 0.70
                parts.append(f"KOSPI > {ma_window}일선 → 주식 우위(70%)")
            else:
                base_equity = 0.50
                parts.append(f"KOSPI < {ma_window}일선 → 균형(50%)")
    if kospi_above_ma is None:
        parts.append(
            f"데이터 부족 — KOSPI {ma_window}일선 판정 불가 → "
            f"보수 기본값({UNKNOWN_EQUITY_WEIGHT * 100:.0f}%)")

    vkospi_band = None
    if thresholds is not None:
        hi_th, lo_th = float(thresholds[0]), float(thresholds[1])
        th_source = "명시"
    else:
        hi_th, lo_th, th_source = active_thresholds()
    if vkospi is not None:
        try:
            v = float(vkospi)
            if v > hi_th:
                vkospi_band = "high"
                base_equity -= 0.10
                parts.append(
                    f"VKOSPI {v:.1f} > {hi_th}(상위 20%) → 채권 +10%p")
            elif v < lo_th:
                vkospi_band = "low"
                base_equity += 0.10
                parts.append(
                    f"VKOSPI {v:.1f} < {lo_th}(하위 20%) → 주식 +10%p")
            else:
                vkospi_band = "mid"
                parts.append(f"VKOSPI {v:.1f} 중립")
        except (TypeError, ValueError):
            pass

    base_equity = max(0.30, min(0.90, base_equity))
    return {
        "equity_weight": round(base_equity, 2),
        "bond_weight": round(1.0 - base_equity, 2),
        "kospi_above_ma": kospi_above_ma,
        "determined": kospi_above_ma is not None,
        "vkospi_band": vkospi_band,
        "vkospi_value": float(vkospi) if vkospi is not None else None,
        "vkospi_high": hi_th,
        "vkospi_low": lo_th,
        "vkospi_threshold_source": th_source,
        "reason": " · ".join(parts) if parts else "데이터 부족",
    }


# ─── 라우터 entrypoint ──────────────────────────────


VALID_ACTIONS = {"scan"}
VALID_MARKETS = {"KOSPI200", "KOSDAQ150", "KOSPI200+KOSDAQ150"}


def run(
    action: str = "scan",
    top_n: int = 10,
    market: str = "KOSPI200",
    **kwargs,
) -> tuple[str, list[dict]]:
    """라우터에서 호출하는 단일 entrypoint.

    반환: (사용자 표시용 텍스트, sources(현재 빈 리스트 — wiki RAG 미사용))
    """
    action = (action or "scan").strip().lower()
    if action not in VALID_ACTIONS:
        return (f"❌ 알 수 없는 action: {action!r} (허용: {sorted(VALID_ACTIONS)})", [])

    try:
        top_n_val = max(1, min(50, int(top_n)))
    except (TypeError, ValueError):
        top_n_val = 10

    market_val = (market or "KOSPI200").strip().upper()
    if market_val not in VALID_MARKETS:
        return (
            f"❌ 지원하지 않는 universe: {market!r} "
            f"(허용: {sorted(VALID_MARKETS)})",
            [],
        )

    try:
        LAST_SCAN_COVERAGE.clear()
        results = scan_universe(market=market_val, top_n=top_n_val)
        coverage = dict(LAST_SCAN_COVERAGE)
    except Exception as e:
        log.exception("kium_bot scan 실패")
        return (f"❌ 키움봇 스캔 실패: {e}", [])

    # v3.17: with_crash_signals=True면 KOSPI fetch + 3중 감지 + VKOSPI 비중 권고
    crash_signals = None
    weight = None
    if kwargs.get("with_crash_signals"):
        try:
            kospi_close = fetch_kospi_close()
            crash_signals = detect_crash_signals(
                kospi_close=kospi_close, top_results=results
            )
            vkospi_v = fetch_vkospi_latest()
            weight = compute_weight_recommendation(
                vkospi=vkospi_v, kospi_close=kospi_close
            )
        except Exception as e:
            log.warning(f"crash_signals 계산 실패 — 결과만 출력: {e}")

    return (
        format_scan_result(results, top_n=top_n_val,
                           crash_signals=crash_signals, weight=weight,
                           coverage=coverage),
        [],
    )


# ─── CLI ────────────────────────────────────────────


def _cli() -> None:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--top", type=int, default=10)
    ap.add_argument("--market", default="KOSPI200")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    msg, _ = run("scan", top_n=args.top, market=args.market)
    print(msg)


if __name__ == "__main__":
    _cli()
