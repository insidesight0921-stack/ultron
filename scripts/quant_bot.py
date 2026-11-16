"""콴텍봇 v2 — 거시 국면 + 종목 팩터 스코어링 + 추천 (5단계 v3.23).

v3.22 (이미 구현):
- ECOS/FRED 시계열 fetch (CLI KR/US, BSI KR)
- CLI 모멘텀 산출 (최근 6M 평균 vs 직전 12M 평균)
- MSCI 4분면 국면 분류 (Recovery / Expansion / Slowdown / Contraction)
- 한국·미국·BSI 신호 일치도 기반 확신도 (0~1)

v3.23 (신규):
- wiki/투자/퀀트/국면별_팩터_가중.md 마크다운 표 파싱 → phase별 5팩터 가중치
- 5팩터 raw 점수 (Momentum / Value / Quality / Low Vol / Size)
  · Momentum:  12-1 J&T (kium_bot 동일 정의)  · OHLCV
  · Value:     1/PBR  · pykrx fundamental
  · Quality:   EPS/BPS (ROE 근사 — DART 정밀화는 v3.24+)  · pykrx fundamental
  · Low Vol:   -연환산 변동성 (낮을수록 매력)  · OHLCV
  · Size:      -log(시가총액) (소형주 알파)  · pykrx market_cap
- universe 안 z-score 정규화 + phase 가중합 → composite score
- recommend_top_n: phase별 Top N (Recovery/Expansion 8 / Slowdown 6 / Contraction 4)
- format_recommendations: 텔레그램/웹 UI 출력
- run("recommend", ...) 분기 추가
- 월간 리밸런싱 자동 푸시는 telegram_bot.py JobQueue로 통합

설계 결정:
- 가중치는 wiki에서 파싱 (사용자가 노트 직접 조정 → 코드 수정 없이 반영). 파싱 실패 시 코드 fallback.
- 결정론 z-score 가중합 — LLM 무호출, mode=fast (재현성·테스트 용이성)
- v3.21 빈 응답 캐시 가드 패턴 동일 적용

외부 의존:
- ECOS_API_KEY (CLI KR · BSI KR) — 거시 국면용
- FRED_API_KEY (CLI US) — 거시 국면용
- Shareable API/collector (universe + OHLCV + fundamental + cap)
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterable
from urllib.parse import quote
from urllib.request import Request, urlopen

import series_cache as sc
from storage_paths import PATHS
from data_api_client import DataAPIError, ShareableDataClient, data_api_enabled
from market_data_collector import (
    collect_ohlcv,
    fetch_fundamental_data,
    fetch_market_cap_data,
    write_ohlcv_cache,
)

log = logging.getLogger("quant_bot")
if not log.handlers:
    h = logging.StreamHandler()
    h.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    log.addHandler(h)
log.setLevel(logging.INFO)


# ─── 시리즈 카탈로그 ─────────────────────────────────

# ECOS — 한국은행 (12자리 stat_code · 8자리 item_code · cycle)
# v3.23.1 핫픽스 — CLI_KR을 FRED로 이동 (ECOS 시리즈 매핑 잘못. 사용자 환경 실측에서 발견).
#   - 기존 901Y027 = "경제활동인구" (CLI 아님) → FRED KORLOLITONOSTSAM 으로 이동
#   - 기존 BSI item_code "AX1AAA" 미존재 → "99988" (전산업, ECOS 512Y014 카탈로그 확인)
ECOS_SERIES = {
    "BSI_KR": {"stat_code": "512Y014", "item_code": "99988", "cycle": "M",
               "label": "한은 기업경기조사 BSI (전산업)"},
}

# FRED — St. Louis Fed
#
# **2026-09-01: 쓰던 시리즈가 죽었다.** `*LOLITONOSTSAM`(Normalised) 계열은
# 한국·미국 모두 **2024-01이 마지막 관측치**이고 다음 발표일이 "Not Available"
# 이다(FRED 공식 페이지 확인). 32개월 낡은 값으로 "현재 국면"을 내고 있었다.
#
# 같은 OECD CLI의 `*LOLITOAASTSAM`(Amplitude adjusted) 계열은 **2026-06까지
# 갱신 중**이다. 다만 **그냥 바꿔 끼우지 않는다** — 두 계열은 정규화 방식이
# 다르므로 `classify_phase`의 100 기준선이 같은 뜻인지 재야 한다.
# 교과서 임계값을 다른 시장에 옮겨 쓴 오늘의 실패와 같은 자리다.
# 검증: `cli_migration.py`
FRED_SERIES = {
    "CLI_US": {"series_id": "USALOLITONOSTSAM", "label": "미국 OECD CLI (정규화)"},
    # v3.23.1 — CLI_KR도 FRED로 통일. 한미 같은 OECD 시리즈 그룹 (CLI Normalised).
    "CLI_KR": {"series_id": "KORLOLITONOSTSAM", "label": "한국 OECD CLI (정규화)"},
    # 후보(검증 전에는 쓰지 않는다).
    "CLI_KR_AA": {"series_id": "KORLOLITOAASTSAM", "label": "한국 OECD CLI (진폭조정)"},
    "CLI_US_AA": {"series_id": "USALOLITOAASTSAM", "label": "미국 OECD CLI (진폭조정)"},
}

# 지금 국면 판정에 쓰는 시리즈. 교체는 검증을 통과한 뒤에만 한다.
#
# **2026-09-01 교체 완료.** `cli_migration.py` 실측(겹치는 394개월,
# 1991-04 ~ 2024-01):
#
#     CLI_KR → CLI_KR_AA   기준선 판정 일치 98.7%(우연 기대 50.0%)
#                          코헨 kappa **+0.975** · 교차 16/17회(94.1%)
#                          평균 0.2개월 차이
#     CLI_US → CLI_US_AA   일치 99.5%(기대 50.2%) · kappa **+0.990**
#                          교차 18/18회(100%) · 평균 0.1개월 차이
#
# 합격선(kappa 0.6 · 전환 일치 60%)은 검증 전에 정해둔 값이고, 결과는 그것을
# 크게 넘었다. 33년 겹침에서 이 정도면 같은 뜻으로 쓸 수 있다.
ACTIVE_CLI = {"KR": "CLI_KR_AA", "US": "CLI_US_AA"}

# MSCI 4분면 라벨
PHASES = ("Recovery", "Expansion", "Slowdown", "Contraction")

# 시계열 캐시 (24h TTL — CLI는 월간 발표라 일일 재호출 불필요)
SERIES_TTL_SEC = 24 * 60 * 60
_SERIES_CACHE: dict[str, tuple[float, list[tuple[str, float]]]] = {}


# ─── HTTP 헬퍼 ────────────────────────────────────


def _http_get_json(url: str, timeout: float = 15.0) -> dict:
    req = Request(url, headers={"User-Agent": "quant_bot/1.0"})
    with urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


# ─── ECOS 시계열 fetch ────────────────────────────


def _fetch_ecos_series_raw(stat_code: str, item_code: str, cycle: str,
                           months: int, rows: int = 1000) -> dict:
    """ECOS API — 시계열 N개월. ECOS_API_KEY 미설정 시 RuntimeError.

    v3.64에서 일간(`D`)을 연다. 그전까지 `ValueError: cycle 미지원`이었고,
    그래서 **원/달러는 최신값 하나만 수집되고 있었다** — 변화율을 낼 수 없으니
    `fx_state`는 늘 `unknown`이었다. 죽은 가지가 아니라 아예 안 도는 가지다.
    """
    key = os.getenv("ECOS_API_KEY", "").strip()
    if not key:
        raise RuntimeError("ECOS_API_KEY 미설정 (.env에 추가 필요)")
    today = datetime.now()
    if cycle == "M":
        # months개월치 안전 확보: months + 3 여유
        n = months + 3
        y = today.year - (n // 12)
        m = today.month - (n % 12)
        if m <= 0:
            y -= 1
            m += 12
        start = f"{y:04d}{m:02d}"
        end = today.strftime("%Y%m")
    elif cycle == "D":
        # 달력일 기준으로 넉넉히 잡는다(휴장일이 빠지므로 거래일은 더 적다).
        start = (today - timedelta(days=int(months * 31) + 10)).strftime("%Y%m%d")
        end = today.strftime("%Y%m%d")
        # **행 수도 기간에 맞춘다.** 기본 1000행인 채로 months>44쯤 되면
        # 응답이 조용히 잘린다 — 값은 멀쩡해 보이고 표본만 사라지는 유형
        # (FRED limit에서 이미 겪었다).
        rows = max(int(rows or 0), int(months * 31) + 20)
    else:
        raise ValueError(f"cycle 미지원: {cycle!r}")

    parts = [
        "https://ecos.bok.or.kr/api/StatisticSearch",
        quote(key, safe=""),
        "json", "kr", "1", str(int(rows)),
        quote(stat_code, safe=""),
        cycle, start, end,
        quote(item_code, safe=""),
    ]
    url = "/".join(parts)
    return _http_get_json(url)


def _parse_ecos_series(payload: dict) -> list[tuple[str, float]]:
    """ECOS 응답 → [(time, value)] 시간 오름차순. 데이터 없으면 빈 list."""
    rows = (payload.get("StatisticSearch") or {}).get("row") or []
    out: list[tuple[str, float]] = []
    for r in rows:
        t = r.get("TIME", "")
        v = r.get("DATA_VALUE", "")
        try:
            out.append((str(t), float(v)))
        except (TypeError, ValueError):
            continue
    out.sort(key=lambda x: x[0])
    return out


# ─── FRED 시계열 fetch ────────────────────────────


def _fetch_fred_series_raw(series_id: str, months: int,
                           limit: int | None = None) -> dict:
    """FRED API — 최근 N개월. FRED_API_KEY 미설정 시 RuntimeError.

    `limit`은 **행 수**다. 기본값은 월간 시리즈 기준(months+3)이지만, VIX처럼
    일간 시리즈를 부를 때는 그대로 쓰면 24개월치를 27행만 받아온다 — 값은
    멀쩡히 나오고 표본만 조용히 잘린다. 그래서 호출부가 직접 줄 수 있게 열어둔다.
    """
    key = os.getenv("FRED_API_KEY", "").strip()
    if not key:
        raise RuntimeError("FRED_API_KEY 미설정 (.env에 추가 필요)")
    # months + 3 여유. CLI는 월간이라 한 달 1 row.
    limit = int(limit) if limit else months + 3
    url = (
        "https://api.stlouisfed.org/fred/series/observations"
        f"?series_id={quote(series_id, safe='')}"
        f"&api_key={quote(key, safe='')}"
        "&file_type=json"
        "&sort_order=desc"
        f"&limit={int(limit)}"
    )
    return _http_get_json(url)


def _parse_fred_series(payload: dict) -> list[tuple[str, float]]:
    """FRED 응답 → [(date, value)] 시간 오름차순. 데이터 없으면 빈 list."""
    obs = payload.get("observations") or []
    out: list[tuple[str, float]] = []
    for o in obs:
        d = o.get("date", "")
        v = o.get("value", "")
        if v in (".", "", None):
            continue
        try:
            out.append((str(d), float(v)))
        except (TypeError, ValueError):
            continue
    out.sort(key=lambda x: x[0])
    return out


# ─── 통합 fetcher (캐시 포함) ─────────────────────


def fetch_series(name: str, months: int = 24) -> list[tuple[str, float]]:
    """name ∈ {CLI_KR, BSI_KR, CLI_US}. 24h 캐시. 빈 list 가드 — v3.21 패턴 적용."""
    cache_key = f"{name}_{months}"
    cached = _SERIES_CACHE.get(cache_key)
    if cached:
        ts, lst = cached
        if time.time() - ts < SERIES_TTL_SEC:
            return lst

    if name in ECOS_SERIES:
        spec = ECOS_SERIES[name]
        payload = _fetch_ecos_series_raw(spec["stat_code"], spec["item_code"], spec["cycle"], months)
        series = _parse_ecos_series(payload)
    elif name in FRED_SERIES:
        spec = FRED_SERIES[name]
        payload = _fetch_fred_series_raw(spec["series_id"], months)
        series = _parse_fred_series(payload)
    else:
        raise ValueError(f"알 수 없는 시리즈: {name!r}")

    # v3.21 패턴 — 빈 응답은 캐시하지 않는다
    if series:
        _SERIES_CACHE[cache_key] = (time.time(), series)
    else:
        log.warning(f"{name} fetch 빈 응답 — 캐시 skip (네트워크 오류 또는 시리즈 변경 의심)")
    return series


def clear_cache() -> None:
    """테스트·운영에서 캐시 강제 무효화."""
    _SERIES_CACHE.clear()


# ─── 지표 계산 ────────────────────────────────────


def compute_momentum(series: list[tuple[str, float]],
                     recent_n: int = 6, baseline_n: int = 12) -> float | None:
    """최근 recent_n개월 평균 vs 직전 baseline_n개월 평균의 차이.

    양수 = 가속, 음수 = 감속. 데이터 < (recent_n + baseline_n)이면 None.
    """
    if not series or len(series) < recent_n + baseline_n:
        return None
    values = [v for _, v in series]
    recent = values[-recent_n:]
    baseline = values[-(recent_n + baseline_n):-recent_n]
    return sum(recent) / len(recent) - sum(baseline) / len(baseline)


def compute_level(series: list[tuple[str, float]]) -> float | None:
    """최신 값. 빈 series면 None."""
    if not series:
        return None
    return series[-1][1]


def classify_phase(level: float | None, momentum: float | None,
                   level_threshold: float = 100.0) -> str | None:
    """MSCI 4분면 분류. level/momentum 둘 다 있어야 결정."""
    if level is None or momentum is None:
        return None
    above = level >= level_threshold
    accel = momentum >= 0
    if not above and accel:
        return "Recovery"
    if above and accel:
        return "Expansion"
    if above and not accel:
        return "Slowdown"
    return "Contraction"


# ─── 확신도 ───────────────────────────────────────


def compute_confidence(phase_kr: str | None, phase_us: str | None,
                       bsi_trend: float | None,
                       weight_kr: float = 0.4, weight_us: float = 0.4,
                       weight_bsi: float = 0.2) -> tuple[str | None, float]:
    """세 신호 일치도 → (대표 국면, 확신도 0~1).

    - 한국·미국 phase가 같으면 +0.4 + 0.4
    - BSI 추세(>0 가속, <0 감속)가 phase 모멘텀과 같은 부호면 +0.2
    - 의견 갈리면 우세한 phase 선택, 가중치만큼 확신도
    """
    if phase_kr is None and phase_us is None:
        return None, 0.0

    # 가중치 누적
    scores: dict[str, float] = {}
    if phase_kr is not None:
        scores[phase_kr] = scores.get(phase_kr, 0.0) + weight_kr
    if phase_us is not None:
        scores[phase_us] = scores.get(phase_us, 0.0) + weight_us
    if bsi_trend is not None and (phase_kr is not None or phase_us is not None):
        primary = phase_kr or phase_us
        # primary phase가 가속(Recovery/Expansion)인지 감속(Slowdown/Contraction)인지
        primary_accel = primary in ("Recovery", "Expansion")
        bsi_accel = bsi_trend >= 0
        if primary_accel == bsi_accel:
            scores[primary] = scores.get(primary, 0.0) + weight_bsi

    if not scores:
        return None, 0.0
    # Top1 / Top2
    sorted_scores = sorted(scores.items(), key=lambda x: -x[1])
    top1_phase, top1_score = sorted_scores[0]
    return top1_phase, round(top1_score, 3)


# ─── run() entrypoint ────────────────────────────


# ─── 원자료 신선도 (v3.65) ─────────────────────────
#
# **2026-09-01 발견: 콴텍봇이 2년 8개월 낡은 데이터로 "현재 국면"을 냈다.**
# FRED `KORLOLITONOSTSAM`(한국 OECD CLI)의 마지막 관측치가 **2024-01**이고
# 다음 발표일이 "Not Available"인데, `compute_level`은 `series[-1]`을 그냥
# 쓰고 `PhaseSnapshot`에는 기준일 필드조차 없었다. 그래서 화면에는 2026-09
# 국면이 "Expansion"으로 확신 있게 떴다.
#
# VKOSPI에 5일 신선도 가드를 붙이면서 여기는 보지 않았다. 월간 지표라 기준이
# 다를 뿐, **낡은 값을 현재로 쓰는 것**은 같은 실패다.
#
# OECD CLI는 정상적으로 1~2개월 지연된다. 3개월을 넘으면 알리고, 6개월을
# 넘으면 국면을 내지 않는다 — 모르는 것을 "Expansion"이라고 말하지 않는다.
SERIES_STALE_WARN_MONTHS = 3
SERIES_STALE_DROP_MONTHS = 6


def series_as_of(series: list[tuple[str, float]]) -> str | None:
    """시계열의 기준일(마지막 시점 라벨). 빈 계열이면 None."""
    if not series:
        return None
    return str(series[-1][0])


def months_behind(as_of: str | None, today: str | None = None) -> int | None:
    """기준일이 몇 개월 낡았는가(순수). 판정 불가면 None.

    라벨은 `YYYY-MM` 또는 `YYYY-MM-DD` 둘 다 온다(ECOS는 `YYYYMM`).
    """
    if not as_of:
        return None
    digits = "".join(ch for ch in str(as_of) if ch.isdigit())
    if len(digits) < 6:
        return None
    try:
        y, m = int(digits[:4]), int(digits[4:6])
    except ValueError:
        return None
    if not 1 <= m <= 12:
        return None
    if today:
        td = "".join(ch for ch in str(today) if ch.isdigit())
        ty, tm = int(td[:4]), int(td[4:6])
    else:
        now = datetime.now()
        ty, tm = now.year, now.month
    return (ty - y) * 12 + (tm - m)


def freshness(series: list[tuple[str, float]], name: str = "",
              today: str | None = None) -> dict:
    """이 계열을 **현재 판정에 써도 되는가**(순수).

    `usable=False`면 호출부는 그 신호를 None으로 둬야 한다 — 낡은 값으로
    국면을 만들면 그 국면은 사실이 아니다.
    """
    as_of = series_as_of(series)
    behind = months_behind(as_of, today)
    if as_of is None:
        return {"name": name, "as_of": None, "behind": None,
                "usable": False, "note": "데이터 없음"}
    if behind is None:
        return {"name": name, "as_of": as_of, "behind": None,
                "usable": False, "note": f"기준일을 읽을 수 없음({as_of})"}
    if behind > SERIES_STALE_DROP_MONTHS:
        return {"name": name, "as_of": as_of, "behind": behind, "usable": False,
                "note": f"{behind}개월 낡음 — 현재 판정에 쓰지 않음"}
    if behind > SERIES_STALE_WARN_MONTHS:
        return {"name": name, "as_of": as_of, "behind": behind, "usable": True,
                "note": f"{behind}개월 낡음 — 확인 필요"}
    return {"name": name, "as_of": as_of, "behind": behind, "usable": True,
            "note": ""}


@dataclass
class PhaseSnapshot:
    phase_kr: str | None
    phase_us: str | None
    cli_kr_level: float | None
    cli_kr_momentum: float | None
    cli_us_level: float | None
    cli_us_momentum: float | None
    bsi_trend: float | None
    consensus_phase: str | None
    confidence: float
    needs_recheck: bool  # 확신도 < 0.6
    # v3.65 — **각 계열의 기준일을 반드시 들고 다닌다.** 이 필드가 없어서
    # 2년 8개월 낡은 값이 "현재 국면"으로 나갔다(2026-09-01).
    freshness: tuple = ()
    stale: bool = False


def snapshot(months: int = 24) -> PhaseSnapshot:
    """현재 거시 국면 스냅샷. fetch 실패는 graceful (해당 신호만 None)."""
    cli_kr = []
    cli_us = []
    bsi_kr = []
    try:
        cli_kr = fetch_series(ACTIVE_CLI["KR"], months=months)
    except Exception as e:
        log.warning(f"{ACTIVE_CLI['KR']} fetch 실패: {e}")
    try:
        cli_us = fetch_series(ACTIVE_CLI["US"], months=months)
    except Exception as e:
        log.warning(f"{ACTIVE_CLI['US']} fetch 실패: {e}")
    try:
        bsi_kr = fetch_series("BSI_KR", months=months)
    except Exception as e:
        log.warning(f"BSI_KR fetch 실패: {e}")

    # **낡은 계열은 판정에서 뺀다.** 값이 있다는 것과 지금을 말한다는 것은
    # 다르다 — 이 구분이 없어서 2024-01 값이 2026-09 국면이 됐다.
    # **라벨도 실제 시리즈를 가리켜야 한다.** "CLI_KR"로 고정하면 교체 후
    # 화면이 쓰지도 않는 시리즈 이름으로 기준일을 보고한다 — 이번 사고의
    # 원인이 정확히 "무엇을 쓰는지 어디에도 안 적혀 있던 것"이었다.
    fresh_kr = freshness(cli_kr, ACTIVE_CLI["KR"])
    fresh_us = freshness(cli_us, ACTIVE_CLI["US"])
    fresh_bsi = freshness(bsi_kr, "BSI_KR")
    for f in (fresh_kr, fresh_us, fresh_bsi):
        if f["note"]:
            log.warning("%s: %s (기준일 %s)", f["name"], f["note"], f["as_of"])

    cli_kr_level = compute_level(cli_kr) if fresh_kr["usable"] else None
    cli_kr_momentum = compute_momentum(cli_kr) if fresh_kr["usable"] else None
    cli_us_level = compute_level(cli_us) if fresh_us["usable"] else None
    cli_us_momentum = compute_momentum(cli_us) if fresh_us["usable"] else None
    bsi_trend = (compute_momentum(bsi_kr, recent_n=3, baseline_n=6)
                 if fresh_bsi["usable"] else None)

    phase_kr = classify_phase(cli_kr_level, cli_kr_momentum)
    phase_us = classify_phase(cli_us_level, cli_us_momentum)

    consensus, confidence = compute_confidence(phase_kr, phase_us, bsi_trend)

    checks = (fresh_kr, fresh_us, fresh_bsi)
    stale = any(not f["usable"] for f in checks)
    return PhaseSnapshot(
        phase_kr=phase_kr, phase_us=phase_us,
        cli_kr_level=cli_kr_level, cli_kr_momentum=cli_kr_momentum,
        cli_us_level=cli_us_level, cli_us_momentum=cli_us_momentum,
        bsi_trend=bsi_trend,
        consensus_phase=consensus, confidence=confidence,
        needs_recheck=confidence < 0.6 and consensus is not None,
        freshness=checks, stale=stale,
    )


PHASE_EMOJI = {
    "Recovery": "🌱",
    "Expansion": "🚀",
    "Slowdown": "🌧️",
    "Contraction": "🧊",
}


_VALIDATION_LEDGER = PATHS.private_state_file("phase_validation.json")


def validation_note(path=None) -> str:
    """국면 판정이 검증됐는지 한 줄(2026-09-02).

    **기록이 없는 것과 검증된 것은 다르다.** 화면이 국면을 그냥 보여주면
    사람은 그것이 검증된 판정이라고 읽는다. 실측은 그 반대다 — 팩터 3종과
    시장 방향 1종 모두 우연 기대를 넘지 못했다(에피소드 18개).

    문구 생성은 `phase_factor_eval`에 한 벌만 둔다. 두 곳에서 만들면
    한쪽만 바뀌는 날이 온다.
    """
    try:
        import phase_factor_eval as pfe
        return pfe.validation_line(pfe.latest_validation(path or _VALIDATION_LEDGER))
    except Exception:                       # 원장이 없거나 모듈이 없어도 화면은 뜬다
        return "⚠️ 국면 판정 검증 기록이 없습니다 — 미측정 상태입니다."


def format_snapshot(snap: PhaseSnapshot) -> str:
    """텔레그램/웹UI 출력 텍스트."""
    lines = ["📊 콴텍봇 거시 국면 스냅샷 (MSCI 4분면)"]
    if snap.consensus_phase:
        emo = PHASE_EMOJI.get(snap.consensus_phase, "")
        # **'통합'이 아니다(2026-09-02 실측).** 421개월 전부 consensus == phase_kr이었다.
        # 원인은 compute_confidence의 구조다: KR·US가 같은 0.4를 받고 동점이면
        # 딕셔너리 삽입 순서로 KR이 이기며, BSI 보너스 0.2는 `phase_kr or phase_us`라
        # 항상 KR에게만 간다 → US가 대표 국면이 되는 경우가 **구조적으로 불가능**.
        # 규칙은 그대로 둔다(탭 C가 정확도를 재기 전에 바꾸면 무엇이 나아졌는지 알 수 없다).
        # 대신 **이름이 사실과 어긋나지 않게** 한다.
        lines.append(f"\n{emo} 국면(한국 CLI 기준): **{snap.consensus_phase}** "
                     f"(확신도 {snap.confidence:.0%})")
        if snap.phase_us and snap.phase_us != snap.consensus_phase:
            lines.append(f"   ↔ 미국 CLI는 {PHASE_EMOJI.get(snap.phase_us, '')} "
                         f"{snap.phase_us} — 갈립니다. 위 판정은 한국 기준입니다.")
        if snap.needs_recheck:
            lines.append("⚠️ 확신도 60% 미만 — 2주 재진단 필요. 직전 국면 가중 유지 권장.")
        lines.append(validation_note())
    else:
        # **원인을 정확히 말한다.** 예전에는 늘 "키 또는 네트워크 점검"이라고
        # 했는데, 2026-09-01 실제 원인은 **시리즈가 2024-01에서 멈춘 것**이었다.
        # 키를 점검하면 멀쩡하니 사람은 원인을 못 찾는다.
        dead = [f for f in (snap.freshness or []) if not f["usable"] and f["as_of"]]
        if dead:
            lines.append("\n❌ 국면 판단 불가 — **원자료가 낡았습니다**")
            for f in dead:
                lines.append(f"   {f['name']}: 기준일 {f['as_of']} ({f['note']})")
            lines.append("   키·네트워크 문제가 아닙니다. 시리즈 자체를 확인하세요.")
        else:
            lines.append("\n❌ 데이터 부족 — 국면 판단 불가 (ECOS/FRED 키 또는 네트워크 점검).")

    def _fmt_pair(label: str, level: float | None, momentum: float | None, phase: str | None) -> str:
        lev_s = f"{level:.2f}" if level is not None else "N/A"
        mom_s = f"{momentum:+.3f}" if momentum is not None else "N/A"
        emo = PHASE_EMOJI.get(phase, "")
        ph_s = f"{emo} {phase}" if phase else "(판단 불가)"
        return f"  {label}: level={lev_s} · 모멘텀={mom_s} → {ph_s}"

    if snap.stale and snap.consensus_phase:
        # 일부만 낡아 국면은 나온 경우 — 그래도 무엇이 빠졌는지 말한다.
        missing = [f"{f['name']}({f['as_of']})"
                   for f in (snap.freshness or []) if not f["usable"]]
        if missing:
            lines.append(f"⚠️ 낡아서 제외된 신호: {', '.join(missing)}")

    lines.append("\n신호별:")
    lines.append(_fmt_pair("한국 CLI", snap.cli_kr_level, snap.cli_kr_momentum, snap.phase_kr))
    lines.append(_fmt_pair("미국 CLI", snap.cli_us_level, snap.cli_us_momentum, snap.phase_us))
    bsi_s = f"{snap.bsi_trend:+.3f}" if snap.bsi_trend is not None else "N/A"
    lines.append(f"  한은 BSI 추세: {bsi_s} (3M-6M 평균 차)")

    lines.append("\n💡 v3.22 v1 — 국면 판단까지. 종목 추천·리밸런싱은 v3.23+. 실주문 안 함.")
    return "\n".join(lines)


def run(action: str = "phase", **kwargs) -> tuple[str, list[dict]]:
    """라우터 entrypoint. action ∈ {phase, recommend}.

    Args:
        action: "phase" — 거시 국면만 (v3.22 기존)
                "recommend" — 거시 국면 + 종목 Top N 추천 (v3.23)
        months: 시계열 길이 (18~60 클램프, 기본 24)
        top_n: recommend 시 Top N (미지정 시 phase별 디폴트)
        market: "KOSPI200"|"KOSDAQ150"|"KOSPI200+KOSDAQ150" (기본 KOSPI200)
        phase_override: recommend 시 phase 직접 지정 (테스트·강제 분석용)

    Returns:
        (text, sources) — sources는 항상 빈 list (LLM 무호출 결정론).
    """
    valid_actions = {"phase", "recommend"}
    if action not in valid_actions:
        return f"❌ 알 수 없는 action: {action!r} (지원: {sorted(valid_actions)})", []

    months = int(kwargs.get("months", 24))
    if months < 18:
        months = 18
    if months > 60:
        months = 60

    try:
        snap = snapshot(months=months)
    except Exception as e:
        log.error(f"snapshot 실패: {e}")
        return f"❌ 콴텍봇 snapshot 실패: {e}", []

    if action == "phase":
        return format_snapshot(snap), []

    # action == "recommend" — 글과 목록을 **한 번의 계산**에서 낸다.
    return recommend_bundle(
        months=months, top_n=kwargs.get("top_n"), market=kwargs.get("market"),
        phase_override=kwargs.get("phase_override"),
        log_path=kwargs.get("log_path"), held=kwargs.get("held"), snap=snap,
    ).text, []


@dataclass
class RecommendBundle:
    """추천 한 번의 계산 결과 — 보여 줄 글과 실행할 목록이 **같은 계산**에서 나온다.

    예전에는 텔레그램이 `run("recommend")`로 글을 받고, `recommend_top_n(phase)`를
    **다시** 불러 실행 목록을 받았다. 두 번의 계산 사이에 시세 캐시·시간 초과가
    달라지면 화면의 Top N과 승인 버튼이 사는 종목이 달랐다(2026-11-12 리뷰).
    """
    text: str
    recs: list
    coverage: dict
    phase: str | None
    snapshot: "PhaseSnapshot | None" = None
    ok: bool = False            # 추천이 나왔고 커버리지가 문턱을 넘었는가
    error: str = ""             # 계산 자체가 실패했을 때의 이유


def recommend_bundle(*, months: int = 24, top_n=None, market: str | None = None,
                     phase_override: str | None = None, log_path=None,
                     held: Iterable[str] | None = None,
                     snap: "PhaseSnapshot | None" = None) -> RecommendBundle:
    """국면 → 추천 → 커버리지 → 글을 **한 번에**. 텔레그램 월간 리밸런싱용.

    돌려주는 `RecommendBundle`: text(보여 줄 글) · recs(실행할 목록) · coverage ·
    phase · snapshot · ok(`recs`가 있고 `coverage_ok`) · error.
    예외를 던지지 않는다 — 실패는 `error`와 글에 담긴다.
    """
    if snap is None:
        try:
            snap = snapshot(months=max(18, min(60, int(months))))
        except Exception as e:
            log.error(f"snapshot 실패: {e}")
            return RecommendBundle(text=f"❌ 콴텍봇 snapshot 실패: {e}", recs=[],
                                   coverage=empty_coverage(None, market, "국면 계산 실패"),
                                   phase=None, error=str(e) or type(e).__name__)
    market = (market or "KOSPI200").strip()
    phase = phase_override if phase_override in PHASES else snap.consensus_phase
    if not phase:
        return RecommendBundle(
            text=(format_snapshot(snap)
                  + "\n\n❌ 종목 추천 불가 — 거시 국면 미확정. ECOS/FRED 키 또는 네트워크 확인."),
            recs=[], coverage=empty_coverage(None, market, "거시 국면 미확정"),
            phase=None, snapshot=snap, error="국면 판정 없음")
    try:
        top_n = int(top_n) if top_n is not None else None
    except (TypeError, ValueError):
        top_n = None

    try:
        weights_all = parse_phase_weights_from_wiki()
        recs, coverage = recommend_with_coverage(
            phase=phase, market=market, top_n=top_n, weights=weights_all,
            log_path=log_path, held=held,
        )
    except Exception as e:
        log.exception("recommend 실패")
        return RecommendBundle(
            text=format_snapshot(snap) + f"\n\n❌ 콴텍봇 recommend 실패: {e}",
            recs=[], coverage=empty_coverage(phase, market, "추천 계산 실패"),
            phase=phase, snapshot=snap, error=str(e) or type(e).__name__)

    text = format_recommendations(
        phase=phase, recommendations=recs,
        confidence=snap.confidence,
        needs_recheck=snap.needs_recheck,
        weights=weights_all.get(phase),
        snapshot_text=format_snapshot(snap),
        coverage=coverage,
    )
    return RecommendBundle(text=text, recs=recs, coverage=coverage, phase=phase,
                           snapshot=snap, ok=bool(recs) and coverage_ok(coverage))



# ═══════════════════════════════════════════════════════════════
# v3.23 — 종목 팩터 스코어링 + Top N 추천
# ═══════════════════════════════════════════════════════════════


# ─── Phase 가중치 wiki 파싱 ──────────────────────

# 종목 추천에서 사용하는 5팩터 (Cash/Bond, Growth는 별도 외부 운용)
SCORING_FACTORS: tuple[str, ...] = ("Momentum", "Value", "Quality", "LowVol", "Size")

# wiki 파싱 실패 시 fallback (Cash/Bond·Growth 제외 — 종목 점수만)
PHASE_FACTOR_WEIGHTS_FALLBACK: dict[str, dict[str, float]] = {
    "Recovery":    {"Momentum": 0.30, "Value": 0.25, "Quality": 0.15, "LowVol": 0.10, "Size": 0.20},
    "Expansion":   {"Momentum": 0.40, "Value": 0.10, "Quality": 0.15, "LowVol": 0.00, "Size": 0.10},
    "Slowdown":    {"Momentum": 0.10, "Value": 0.20, "Quality": 0.35, "LowVol": 0.30, "Size": 0.05},
    "Contraction": {"Momentum": 0.00, "Value": 0.10, "Quality": 0.30, "LowVol": 0.40, "Size": 0.00},
}

# phase별 Top N 디폴트 (wiki 권고 — 사용자 override 가능)
PHASE_TOP_N_DEFAULT: dict[str, int] = {
    "Recovery": 8, "Expansion": 8, "Slowdown": 6, "Contraction": 4,
}

# wiki 노트 경로 (사용자가 wiki에서 직접 조정 가능)
WIKI_FACTOR_NOTE_PATH: Path = (
    Path(__file__).resolve().parent.parent.parent
    / "obsidian-vault" / "wiki" / "투자" / "퀀트" / "국면별_팩터_가중.md"
)


def _normalize_factor_name(raw: str) -> str | None:
    """wiki 표의 한글/영어 혼합 → 코드 표준 SCORING_FACTORS."""
    n = raw.strip().lower()
    if not n:
        return None
    if "momentum" in n or "모멘텀" in n:
        return "Momentum"
    if "value" in n or "가치" in n or "pbr" in n or "per" in n:
        return "Value"
    if "quality" in n or "퀄리티" in n or "roe" in n:
        return "Quality"
    if ("low" in n and "vol" in n) or "저변동" in n or "낮은 변동" in n:
        return "LowVol"
    if "size" in n or "소형" in n:
        return "Size"
    return None


def _normalize_phase_weights(d: dict[str, dict[str, float]]) -> dict[str, dict[str, float]]:
    """SCORING_FACTORS 5개에 대해서만 weight 추출 + 합으로 정규화 → 합 1.0."""
    out: dict[str, dict[str, float]] = {}
    for phase, weights in d.items():
        sub = {f: float(weights.get(f, 0.0)) for f in SCORING_FACTORS}
        s = sum(sub.values())
        if s > 0:
            sub = {f: v / s for f, v in sub.items()}
        out[phase] = sub
    return out


def parse_phase_weights_from_wiki(path: Path | None = None) -> dict[str, dict[str, float]]:
    """wiki 노트에서 4분면×5팩터 가중치 파싱.

    매칭 규칙:
      `#### Recovery — ...` 같은 헤딩 → 다음 헤딩 직전까지가 phase 섹션
      섹션 안 마크다운 표 행 `| 팩터 | 가중 | ... |` → 첫 컬럼 팩터, 둘째 컬럼 weight
      팩터 이름은 한/영 혼용 — _normalize_factor_name 매핑

    실패·노트 부재·일부 phase 결측 → fallback에서 보충. 최종 합 1.0 정규화.
    """
    target = path or WIKI_FACTOR_NOTE_PATH
    try:
        text = target.read_text(encoding="utf-8")
    except Exception as e:
        log.warning(f"wiki 가중치 노트 읽기 실패 — fallback 사용: {e}")
        return _normalize_phase_weights(PHASE_FACTOR_WEIGHTS_FALLBACK)

    section_re = re.compile(
        r"####\s+(Recovery|Expansion|Slowdown|Contraction)\b[^\n]*\n",
        re.IGNORECASE,
    )
    rows = list(section_re.finditer(text))
    if not rows:
        log.warning("wiki 가중치 노트에 phase 섹션 헤딩 없음 — fallback")
        return _normalize_phase_weights(PHASE_FACTOR_WEIGHTS_FALLBACK)

    out: dict[str, dict[str, float]] = {}
    for i, m in enumerate(rows):
        phase = m.group(1).capitalize()
        sec_start = m.end()
        sec_end = rows[i + 1].start() if i + 1 < len(rows) else len(text)
        section = text[sec_start:sec_end]

        weights: dict[str, float] = {}
        for ln in section.splitlines():
            ln = ln.strip()
            if not ln.startswith("|") or "---" in ln:
                continue
            cells = [c.strip() for c in ln.strip("|").split("|")]
            if len(cells) < 2:
                continue
            factor = _normalize_factor_name(cells[0])
            if not factor:
                continue
            try:
                weights[factor] = float(cells[1])
            except ValueError:
                continue
        if weights:
            out[phase] = weights

    # 누락 phase는 fallback에서
    for phase, fb in PHASE_FACTOR_WEIGHTS_FALLBACK.items():
        if phase not in out:
            out[phase] = dict(fb)
    return _normalize_phase_weights(out)


# ─── fundamental + market cap collector adapters ─────────────


# 팩터 스냅샷의 마지막 판정(시장별) — 무엇을 썼고, 기준일이 언제고, 왜 안 썼는지.
# 추천의 커버리지 보고가 읽는다. 값이 비어 있으면 아직 조회한 적이 없는 것이다.
FACTOR_STATUS: dict[str, dict] = {}


def factor_status(market: str = "KOSPI") -> dict:
    """그 시장 팩터 스냅샷의 마지막 판정 사본. 없으면 빈 dict."""
    return dict(FACTOR_STATUS.get(str(market).upper(), {}))


def _note_factor(market: str, **fields) -> None:
    FACTOR_STATUS[str(market).upper()] = {"market": str(market).upper(), **fields}


def _fresh_api_factors(market: str, today: str | None = None, *,
                       note: bool = True) -> dict | None:
    """Data API의 팩터 스냅샷 — **기준일이 계약 안일 때만.** 아니면 None.

    2026-11-12: 예전에는 `latest_factors`가 주는 것을 기준일을 보지 않고 썼다.
    수집이 멈추면 몇 주 전 PBR·시가총액이 「현재 팩터」로 z-score에 들어갔고,
    결과 어디에도 그 날짜가 남지 않았다. 지수·VIX·수급에서 네 번 겪은 실패가
    여기에만 남아 있었다. 낡았으면 쓰지 않고 이유를 `FACTOR_STATUS`에 남긴다
    (`note=False`면 판정만 하고 기록은 건드리지 않는다 — 시가총액 쪽 호출용).
    """
    if not data_api_enabled():
        return None
    payload = _DATA_API_CLIENT.latest_factors(market)
    if payload is None:
        return None
    # 행 수 하한은 여기서 보지 않는다 — 비는 정도는 커버리지(팩터 결측률)가 말한다.
    ok, reason = sc.require_fresh(payload, "factors", today, min_rows=0)
    if not ok:
        if note:
            log.warning("팩터 스냅샷(%s)이 낡았다 — 쓰지 않는다: %s", market, reason)
            _note_factor(market, source="none", as_of=payload.get("as_of"),
                         fresh=False, reason=reason)
        return None
    if note:
        _note_factor(market, source="api", as_of=payload.get("as_of"),
                     fresh=True, reason="")
    return payload


def _stale_reason(market: str) -> str:
    return str(FACTOR_STATUS.get(str(market).upper(), {}).get("reason") or "")


def fetch_fundamentals(market: str = "KOSPI") -> dict[str, dict[str, float]]:
    """API 우선 ticker별 공개 fundamental. 실패 시 collector, 최종 빈 dict.

    API 스냅샷이 계약보다 낡았으면 쓰지 않고 collector로 간다(`_fresh_api_factors`).
    """
    FACTOR_STATUS.pop(str(market).upper(), None)
    try:
        payload = _fresh_api_factors(market)
        if payload is not None:
            return payload["fundamentals"]
    except (DataAPIError, ValueError) as exc:
        log.warning("Shareable Data API fundamental 실패 — collector 사용: %s", exc)
    stale = _stale_reason(market)
    today = datetime.now().strftime("%Y%m%d")
    try:
        got = fetch_fundamental_data(today, market=market)
    except Exception as e:
        log.warning(f"fundamental fetch 실패 ({market}): {e}")
        _note_factor(market, source="none", as_of=None, fresh=False,
                     reason=(f"{stale} · " if stale else "") + f"실시간 수집 실패({e})")
        return {}
    if got:
        _note_factor(market, source="collector", as_of=today, fresh=True, reason="")
    else:
        _note_factor(market, source="none", as_of=None, fresh=False,
                     reason=(f"{stale} · " if stale else "") + "실시간 수집 빈 응답")
    return got


def fetch_market_caps(market: str = "KOSPI") -> dict[str, float]:
    """API 우선 ticker별 공개 시가총액. 실패 시 collector, 최종 빈 dict.

    신선도 규칙은 `fetch_fundamentals`와 같다.
    """
    try:
        payload = _fresh_api_factors(market, note=False)
        if payload is not None:
            return payload["market_caps"]
    except (DataAPIError, ValueError) as exc:
        log.warning("Shareable Data API 시가총액 실패 — collector 사용: %s", exc)
    today = datetime.now().strftime("%Y%m%d")
    try:
        return fetch_market_cap_data(today, market=market)
    except Exception as e:
        log.warning(f"market cap fetch 실패 ({market}): {e}")
        return {}


# ─── OHLCV 디스크 캐시 (v3.23.2) ───────────────
# universe 200종목 × OHLCV 순차 fetch가 3~6분 병목. 24h 디스크 캐시로
# 두 번째 호출부터 ~5초로 단축. v3.21 빈 응답 가드 패턴 적용.

OHLCV_TTL_SEC = 24 * 60 * 60
_OHLCV_CACHE_DIR: Path = PATHS.shareable_cache_dir / "ohlcv"
_DATA_API_CLIENT = ShareableDataClient()


def _ohlcv_cache_path(ticker: str, end_date: str) -> Path:
    return _OHLCV_CACHE_DIR / f"{ticker}_{end_date}.json"


def _close_frame(closes, last_obs: str | None = None):
    """종가 목록 → DataFrame['종가']. **마지막 봉 날짜를 `attrs["last_obs"]`에 싣는다.**

    예전에는 종가만 꺼내고 날짜를 버렸다 — 캐시의 `as_of`는 요청일이라, 상류가
    멈춰 3주 묵은 시계열도 「오늘 받은 것」으로 12-1 모멘텀과 현재가를 냈다
    (2026-11-12). 날짜를 모르면(옛 캐시·주입 자료) attrs를 비워 둔다.
    """
    import pandas as pd  # 지연 import
    df = pd.DataFrame({"종가": list(closes)})
    if last_obs:
        df.attrs["last_obs"] = last_obs
    return df


def _latest_fresh_ohlcv(ticker: str):
    """요청일과 무관하게 **가장 최근 캐시** — 마지막 봉이 계약 안일 때만. 아니면 None.

    실시간 조회가 시간 초과·실패했을 때의 물러설 자리다. 월 첫 영업일 09:30에는
    「오늘 요청한 캐시」가 하나도 없어 200종목이 전부 실시간으로 가는데, 3초 안에
    못 받은 종목은 통째로 빠졌다. 지난주 스캔이 남긴 캐시가 계약(달력 7일) 안이면
    그것으로 점수를 내고, 기준일을 결과에 남긴다. 낡았으면 쓰지 않는다.
    """
    payload = None
    if data_api_enabled():
        try:
            payload = _DATA_API_CLIENT.latest_ohlcv(ticker)
        except (DataAPIError, ValueError):
            payload = None
    if payload is None:
        try:
            payload = sc.load_latest("ohlcv", folder=_OHLCV_CACHE_DIR, ticker=ticker)
        except Exception as e:  # noqa: BLE001
            log.debug(f"OHLCV 최신 캐시 로드 실패 {ticker}: {e}")
            payload = None
    if not payload:
        return None
    try:
        last = sc.last_obs_of(payload, "ohlcv")
        if sc.bar_freshness(last)[0] is not True:
            return None
        return _close_frame([float(x) for x in payload["series"]["close"]], last)
    except (KeyError, TypeError, ValueError):
        return None


def _load_ohlcv_cache(ticker: str, end_date: str):
    """ticker × end_date 캐시 hit → close pd.Series (DataFrame['종가'])로 복원. miss → None."""
    if data_api_enabled():
        try:
            payload = _DATA_API_CLIENT.latest_ohlcv(ticker)
            if payload is not None and payload["as_of"] == end_date:
                return _close_frame(payload["series"]["close"],
                                    sc.last_obs_of(payload, "ohlcv"))
        except (DataAPIError, ValueError) as exc:
            log.debug("Shareable Data API OHLCV 실패 — 기존 캐시 사용 (%s): %s", ticker, exc)

    p = _ohlcv_cache_path(ticker, end_date)
    if not p.exists():
        return None
    try:
        if time.time() - p.stat().st_mtime >= OHLCV_TTL_SEC:
            return None
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not data.get("close"):
            return None
        return _close_frame([float(x) for x in data["close"]],
                            sc.last_obs_of(data, "ohlcv"))
    except Exception as e:
        log.debug(f"OHLCV 캐시 로드 실패 {ticker}: {e}")
        return None


def _save_ohlcv_cache(ticker: str, end_date: str, close_series) -> None:
    """close pd.Series/list → 디스크 캐시. 빈 응답·예외 시 skip (v3.21 패턴)."""
    try:
        write_ohlcv_cache(
            ticker,
            end_date,
            close_series,
            ohlcv_dir=_OHLCV_CACHE_DIR,
        )
    except Exception as e:
        log.debug(f"OHLCV 캐시 저장 실패 {ticker}: {e}")


def _collect_ohlcv(ticker: str, start: str, end: str) -> dict:
    return collect_ohlcv(ticker, start, end, ohlcv_dir=_OHLCV_CACHE_DIR)


def fetch_ohlcv_cached(ticker: str, start: str, end: str):
    """OHLCV with 24h 디스크 캐시. 외부 수집·쓰기는 market_data_collector 소유.

    캐시 hit이면 close만 담은 DataFrame 반환 (다른 컬럼 필요 없음 — v3.23 팩터 점수는
    close만 사용. low_vol·momentum 모두 close 기반).
    """
    cached = _load_ohlcv_cache(ticker, end)
    if cached is not None:
        return cached
    try:
        payload = _collect_ohlcv(ticker, start, end)
    except Exception as e:
        log.debug(f"{ticker} ohlcv fetch 실패: {e}")
        return None
    return _close_frame(payload["series"]["close"], sc.last_obs_of(payload, "ohlcv"))


# ─── 5팩터 raw 점수 ────────────────────────────


def compute_momentum_from_prices(
    prices, lookback_days: int = 252, skip_days: int = 21,
) -> float | None:
    """12-1 J&T 모멘텀 (kium_bot.compute_momentum_score 동일 정의 — 의존성 분리용)."""
    try:
        n = len(prices)
    except TypeError:
        return None
    if n < lookback_days + 1:
        return None
    if skip_days < 0 or lookback_days <= skip_days:
        return None

    def at(i: int) -> float:
        if hasattr(prices, "iloc"):
            return float(prices.iloc[i])
        return float(prices[i])

    p_recent = at(-skip_days - 1)
    p_old = at(-lookback_days - 1)
    if p_old <= 0:
        return None
    return (p_recent / p_old) - 1.0


def compute_factor_scores(
    close,
    fundamental: dict | None = None,
    market_cap: float | None = None,
    *,
    momentum_lookback: int = 252,
    momentum_skip: int = 21,
    vol_window: int = 63,
) -> dict[str, float | None]:
    """단일 종목 5팩터 raw 점수. None은 결측 (z-score 단계에서 제외)."""
    out: dict[str, float | None] = {f: None for f in SCORING_FACTORS}

    # Momentum — 12-1
    out["Momentum"] = compute_momentum_from_prices(close, momentum_lookback, momentum_skip)

    # Low Vol — 음수 부호 (z-score에서 클수록 매력)
    if close is not None:
        if hasattr(close, "iloc") and len(close) >= vol_window + 1:
            try:
                rets = close.pct_change().dropna()
                if len(rets) >= vol_window:
                    std = float(rets.iloc[-vol_window:].std())
                    if std > 0:
                        ann_vol = std * (252 ** 0.5)
                        out["LowVol"] = -ann_vol
            except Exception:
                pass

    # Value — 1/PBR
    if fundamental:
        pbr = float(fundamental.get("PBR", 0) or 0)
        if pbr > 0:
            out["Value"] = 1.0 / pbr

    # Quality — EPS / BPS (ROE 근사)
    if fundamental:
        bps = float(fundamental.get("BPS", 0) or 0)
        eps = float(fundamental.get("EPS", 0) or 0)
        if bps > 0:
            out["Quality"] = eps / bps

    # Size — -log(시가총액)
    if market_cap is not None and market_cap > 0:
        out["Size"] = -math.log(float(market_cap))

    return out


# ─── z-score 정규화 + 가중합 ──────────────────


def z_score_normalize(values: list) -> list:
    """None 유지. 표준편차 0 또는 valid<2면 0.0."""
    valid = [v for v in values if v is not None]
    if not valid:
        return list(values)
    if len(valid) < 2:
        return [0.0 if v is not None else None for v in values]
    mean = sum(valid) / len(valid)
    var = sum((v - mean) ** 2 for v in valid) / len(valid)
    std = var ** 0.5
    if std <= 0:
        return [0.0 if v is not None else None for v in values]
    return [((v - mean) / std) if v is not None else None for v in values]


def combine_factor_scores(
    z_scores: dict[str, float | None], weights: dict[str, float],
) -> float | None:
    """가중합. 결측 팩터는 가중치 재정규화 후 합산. 모두 결측이면 None."""
    used: list[tuple[float, float]] = []
    for f in SCORING_FACTORS:
        z = z_scores.get(f)
        w = float(weights.get(f, 0.0))
        if z is None or w <= 0:
            continue
        used.append((float(z), w))
    if not used:
        return None
    total_w = sum(w for _, w in used)
    if total_w <= 0:
        return None
    return sum(z * w for z, w in used) / total_w


# ─── recommend_top_n 통합 ─────────────────────


@dataclass
class StockRecommendation:
    ticker: str
    name: str
    composite_score: float
    raw_factors: dict
    z_factors: dict
    current_price: float | None
    # 현재가의 기준일(마지막 봉). 모르면 None — 옛 캐시·주입 자료.
    price_as_of: str | None = None


# ─── 커버리지 (2026-11-12) ─────────────────────
#
# 월간 추천은 「universe 200종목의 순위」라고 읽히지만, 실제로는 **그날 3초 안에
# 시세를 받은 종목들의 순위**였다. 월 첫 영업일 09:30에는 오늘 날짜 캐시가 없어
# 전 종목이 실시간 조회로 가고, 늦은 종목은 INFO 한 줄로 빠졌다. z-score는 남은
# 종목끼리 계산됐고, **보유 종목이 시세 시간 초과로 빠지면 다음 단계는 그것을
# 「추천에서 탈락 = 퇴출」로 읽었다.** 팩터 스냅샷이 비면 `combine_factor_scores`가
# 결측 팩터의 가중치를 나머지에 몰아 주어 종합점수가 모멘텀 하나로 줄었는데,
# 그것도 표시가 없었다. 그래서 계산과 함께 **무엇이 빠졌는지**를 돌려준다.
COVERAGE_MIN = 0.9            # 점수가 나온 종목 / universe. 미만이면 부분 유니버스다
FACTOR_MISSING_MAX = 0.5      # 가중치가 있는 팩터의 결측률 상한
QUOTE_TIMEOUT_SEC = 3.0       # 캐시 miss 한 종목의 실시간 조회 대기
QUOTE_TIMEOUT_CIRCUIT = 12    # 시간 초과가 최소 이만큼 쌓여야 그 실행의 실시간 조회를 멈춘다

UNSCORED_REASONS = {
    "timeout": "시세 시간 초과",
    "no_data": "시세 없음",
    "short": "이력 부족",
    "stale": "시세 낡음",
    "no_factor": "팩터 전부 결측",
}


def _call_with_deadline(fn, timeout: float, *args):
    """(status ∈ ok|error|timeout, 값). **timeout초 뒤에는 반드시 돌아온다.**

    스레드는 죽일 수 없다 — 그래서 데몬 스레드에서 돌리고 기다림만 끊는다.
    `with ThreadPoolExecutor`는 빠져나갈 때 멈춘 호출을 끝까지 기다려 「3초」가
    무제한이었고(2026-11-10), 풀 워커는 데몬이 아니라 종료까지 붙잡는다.
    버려진 스레드가 쌓이지 않게 하는 것은 호출부의 몫이다(QUOTE_TIMEOUT_CIRCUIT).
    """
    import threading

    box: dict = {}
    done = threading.Event()

    def _work():
        try:
            box["value"] = fn(*args)
        except BaseException as exc:  # noqa: BLE001 — 결과로 넘긴다
            box["error"] = exc
        finally:
            done.set()

    threading.Thread(target=_work, name="quant-quote", daemon=True).start()
    if not done.wait(timeout):
        return "timeout", None
    if "error" in box:
        return "error", box["error"]
    return "ok", box.get("value")


def empty_coverage(phase: str | None = None, market: str | None = None,
                   problem: str = "") -> dict:
    """계산을 시작하지 못했을 때의 커버리지(순수) — 「모름」이지 「100%」가 아니다."""
    return {
        "phase": phase, "market": market, "universe": 0, "scored": 0,
        "coverage": None, "dropped_timeout": 0, "dropped_other": 0,
        "dropped": {}, "from_cache_fallback": 0, "undated": 0,
        "as_of_min": None, "as_of_max": None, "unscored": [],
        "factor_missing_rate": {}, "factors_degraded": [], "factor_status": {},
        "held_unscored": [], "note": problem,
    }


def coverage_problems(coverage: dict | None, *, min_coverage: float = COVERAGE_MIN,
                      max_factor_missing: float = FACTOR_MISSING_MAX) -> list[str]:
    """이 추천을 그대로 실행하면 안 되는 이유들(순수). 없으면 빈 목록."""
    if not coverage:
        return ["커버리지 정보 없음"]
    problems: list[str] = []
    if coverage.get("note"):
        problems.append(str(coverage["note"]))
    total = coverage.get("universe") or 0
    scored = coverage.get("scored") or 0
    if not total:
        if not coverage.get("note"):
            problems.append("universe가 비었다")
        return problems
    ratio = scored / total
    if ratio < min_coverage:
        problems.append(
            f"커버리지 {ratio:.0%} < {min_coverage:.0%} — {total}종목 중 {scored}종목만 "
            "점수가 나왔습니다(부분 유니버스 순위)")
    degraded = [f for f, rate in (coverage.get("factor_missing_rate") or {}).items()
                if f in (coverage.get("weighted_factors") or SCORING_FACTORS)
                and rate is not None and rate > max_factor_missing]
    if degraded:
        why = "; ".join(f"{m}: {st.get('reason')}" for m, st in
                        (coverage.get("factor_status") or {}).items() if st.get("reason"))
        problems.append(
            f"팩터 {'·'.join(degraded)} 결측률이 {max_factor_missing:.0%}를 넘었습니다 — "
            "종합점수가 남은 팩터만으로 계산됐습니다" + (f" ({why})" if why else ""))
    if coverage.get("held_unscored"):
        problems.append(
            "보유 종목 중 점수를 못 낸 종목: " + ", ".join(coverage["held_unscored"])
            + " — 「추천 탈락」이 아니라 「미산출」입니다")
    return problems


def coverage_ok(coverage: dict | None, *, min_coverage: float = COVERAGE_MIN,
                max_factor_missing: float = FACTOR_MISSING_MAX) -> bool:
    """이 추천을 리밸런싱에 써도 되는가(순수). 텔레그램 층이 실행 전에 부른다."""
    return not coverage_problems(coverage, min_coverage=min_coverage,
                                 max_factor_missing=max_factor_missing)


def unscored_tickers(coverage: dict | None) -> set[str]:
    """점수를 **못 낸** 종목(순수). 추천 목록에 없다는 이유로 퇴출시키면 안 되는 종목들."""
    return {str(row.get("ticker")) for row in (coverage or {}).get("unscored", [])}


def format_coverage(coverage: dict | None) -> str:
    """커버리지 보고 글(순수). 정보가 없으면 빈 문자열."""
    if not coverage or not coverage.get("universe"):
        note = (coverage or {}).get("note")
        return f"⚠️ 커버리지 판정 불가 — {note}" if note else ""
    total, scored = coverage["universe"], coverage.get("scored", 0)
    head = f"🧾 커버리지 {scored}/{total} ({scored / total:.0%})"
    lo, hi = coverage.get("as_of_min"), coverage.get("as_of_max")
    if hi:
        span = sc.fmt_day(hi) if lo == hi else f"{sc.fmt_day(lo)}~{sc.fmt_day(hi)}"
        head += f" · 시세 기준일 {span}"
    lines = [head]
    dropped = coverage.get("dropped") or {}
    parts = [f"{UNSCORED_REASONS.get(k, k)} {n}" for k, n in dropped.items() if n]
    if parts:
        lines.append(f"   미산출 {total - scored}: " + " · ".join(parts))
    extras = []
    if coverage.get("from_cache_fallback"):
        extras.append(f"실시간 조회 실패로 최근 캐시 사용 {coverage['from_cache_fallback']}종목")
    if coverage.get("undated"):
        extras.append(f"기준일 불명 {coverage['undated']}종목")
    if extras:
        lines.append("   " + " · ".join(extras))
    rates = coverage.get("factor_missing_rate") or {}
    shown = [f"{f} {rate:.0%}" for f, rate in rates.items() if rate]
    if shown:
        lines.append("   팩터 결측: " + " · ".join(shown))
    for market, status in (coverage.get("factor_status") or {}).items():
        if status.get("as_of") and status.get("fresh"):
            lines.append(f"   팩터 스냅샷 {market} 기준일 {sc.fmt_day(status['as_of'])}")
        elif status.get("reason"):
            lines.append(f"   팩터 스냅샷 {market} 미사용 — {status['reason']}")
    for problem in coverage_problems(coverage):
        lines.append(f"⚠️ {problem}")
    return "\n".join(lines)


def recommend_with_coverage(
    phase: str,
    universe: list | None = None,
    market: str = "KOSPI200",
    top_n: int | None = None,
    weights: dict | None = None,
    fundamentals: dict | None = None,
    market_caps: dict | None = None,
    log_path=None,
    *,
    momentum_lookback: int = 252,
    momentum_skip: int = 21,
    vol_window: int = 63,
    held: Iterable[str] | None = None,
    quote_timeout: float | None = None,
) -> tuple[list[StockRecommendation], dict]:
    """phase별 Top N 추천 + **커버리지**. `recommend_top_n`과 같은 계산이다.

    커버리지(dict):
      universe / scored / coverage(비율)
      dropped_timeout / dropped_other / dropped{이유: 수}
      unscored [{ticker, name, reason}]   ← 「추천 안 됨」이 아니라 「점수 없음」
      held_unscored [ticker]              ← held를 주면, 그중 점수를 못 낸 종목
      from_cache_fallback / undated / as_of_min / as_of_max
      factor_missing_rate {팩터: 결측률} / factor_status {시장: 스냅샷 판정}
    판정은 `coverage_ok(coverage)` · 글은 `format_coverage(coverage)`.
    """
    if phase not in PHASES:
        return [], empty_coverage(phase, market, f"알 수 없는 국면: {phase!r}")

    if universe is None:
        try:
            from kium_bot import fetch_universe
            universe = fetch_universe(market=market)
        except Exception as e:
            log.warning(f"universe fetch 실패: {e}")
            return [], empty_coverage(phase, market, f"universe 조회 실패: {e}")
    if not universe:
        return [], empty_coverage(phase, market, "universe가 비었다")

    if weights is None:
        weights = parse_phase_weights_from_wiki()
    phase_weights = weights.get(phase, {})
    if not phase_weights or sum(phase_weights.values()) <= 0:
        log.warning(f"phase '{phase}' 가중치 0 — 추천 불가")
        return [], empty_coverage(phase, market, f"국면 '{phase}' 가중치가 0")

    if top_n is None:
        top_n = PHASE_TOP_N_DEFAULT.get(phase, 8)
    top_n = max(1, int(top_n))

    if market == "KOSDAQ150":
        factor_markets = ("KOSDAQ",)
    elif market == "KOSPI200+KOSDAQ150":
        factor_markets = ("KOSPI", "KOSDAQ")
    else:
        factor_markets = ("KOSPI",)
    factor_state: dict[str, dict] = {}
    if fundamentals is None:
        fundamentals = {}
        for factor_market in factor_markets:
            fundamentals.update(fetch_fundamentals(factor_market))
            status = factor_status(factor_market)
            if status:
                factor_state[factor_market] = status
    if market_caps is None:
        market_caps = {}
        for factor_market in factor_markets:
            market_caps.update(fetch_market_caps(factor_market))

    today = datetime.now()
    start_date = (
        today - timedelta(days=int(momentum_lookback * 1.6) + 30)
    ).strftime("%Y%m%d")
    end_date = today.strftime("%Y%m%d")
    wait = QUOTE_TIMEOUT_SEC if quote_timeout is None else float(quote_timeout)

    n_universe = len(universe)
    log.info(
        f"recommend OHLCV fetch 시작 (universe={n_universe}, "
        "캐시 miss 시 병렬 fetch — 최대 2~3분)"
    )

    import threading
    timeouts = {"n": 0}
    timeouts_lock = threading.Lock()
    # 시간 초과가 universe의 (1 − COVERAGE_MIN)을 넘으면 실시간 조회만으로는 이미
    # 문턱을 못 넘는다 — 그 뒤로는 멈춘 스레드를 더 쌓지 않고 최근 캐시만 본다.
    circuit = max(QUOTE_TIMEOUT_CIRCUIT, int(n_universe * (1 - COVERAGE_MIN)) + 1)

    def _quote(ticker: str):
        """(frame|None, 이유|None, 출처). 캐시 → 실시간(시간 제한) → 최근 캐시 순."""
        cached = _load_ohlcv_cache(ticker, end_date)
        if cached is not None:
            return cached, None, "cache"
        reason = "no_data"
        with timeouts_lock:
            tripped = timeouts["n"] >= circuit
        if tripped:
            reason = "timeout"      # 상류가 멈췄다 — 스레드를 더 쌓지 않는다
        else:
            status, value = _call_with_deadline(
                fetch_ohlcv_cached, wait, ticker, start_date, end_date)
            if status == "ok" and value is not None:
                return value, None, "live"
            if status == "timeout":
                reason = "timeout"
                with timeouts_lock:
                    timeouts["n"] += 1
                log.debug(f"{ticker} ohlcv timeout ({wait:g}s)")
        fallback = _latest_fresh_ohlcv(ticker)
        if fallback is not None:
            return fallback, None, "fallback"
        return None, reason, "none"

    def _score_one(args_tuple):
        """단일 종목 시세 + 팩터 계산. 점수를 못 내면 그 이유를 돌려준다."""
        ticker, name = args_tuple
        row = {"ticker": str(ticker), "name": str(name), "reason": None,
               "factors": None, "current": None, "as_of": None, "source": "none"}
        try:
            df, reason, source = _quote(ticker)
        except Exception as e:  # noqa: BLE001 — 한 종목의 실패가 전체를 멈추지 않는다
            log.debug(f"{ticker} 시세 조회 예외: {e}")
            df, reason, source = None, "no_data", "none"
        row["source"] = source
        if df is None:
            row["reason"] = reason
            return row
        if len(df) < momentum_lookback + 1:
            row["reason"] = "short"
            return row
        close = None
        for col in ("종가", "Close", "close"):
            if hasattr(df, "columns") and col in df.columns:
                close = df[col]
                break
        if close is None:
            row["reason"] = "no_data"
            return row
        last_obs = (getattr(df, "attrs", None) or {}).get("last_obs")
        if sc.bar_freshness(last_obs)[0] is False:
            row["reason"] = "stale"       # 마지막 봉이 계약보다 낡았다 — 점수를 내지 않는다
            row["as_of"] = last_obs
            return row
        row["as_of"] = last_obs
        try:
            row["current"] = float(close.iloc[-1])
        except Exception:
            row["current"] = None
        row["factors"] = compute_factor_scores(
            close,
            fundamental=fundamentals.get(ticker),
            market_cap=market_caps.get(ticker),
            momentum_lookback=momentum_lookback,
            momentum_skip=momentum_skip,
            vol_window=vol_window,
        )
        return row

    # pykrx는 GIL 구간이 있어 workers=8 이상은 효과 감소 — 8로 제한
    import concurrent.futures as _cf
    rows: list[dict] = []
    workers = min(8, n_universe)
    with _cf.ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(_score_one, pair): pair for pair in universe}
        done = 0
        for fut in _cf.as_completed(futs):
            done += 1
            if done % 25 == 0:
                log.info(f"  진행 {done}/{n_universe} ({100*done/n_universe:.0f}%)")
            rows.append(fut.result())

    candidates = [r for r in rows if r["reason"] is None]
    unscored = [{"ticker": r["ticker"], "name": r["name"], "reason": r["reason"]}
                for r in rows if r["reason"] is not None]

    # universe 안 z-score 정규화
    z_arrays: dict[str, list] = {}
    for f in SCORING_FACTORS:
        z_arrays[f] = z_score_normalize([r["factors"].get(f) for r in candidates])

    scored: list[StockRecommendation] = []
    for i, r in enumerate(candidates):
        z_f = {f: z_arrays[f][i] for f in SCORING_FACTORS}
        comp = combine_factor_scores(z_f, phase_weights)
        if comp is None:
            unscored.append({"ticker": r["ticker"], "name": r["name"],
                             "reason": "no_factor"})
            continue
        scored.append(StockRecommendation(
            ticker=r["ticker"], name=r["name"],
            composite_score=comp,
            raw_factors=dict(r["factors"]),
            z_factors=z_f,
            current_price=r["current"],
            price_as_of=r["as_of"],
        ))
    scored.sort(key=lambda r: r.composite_score, reverse=True)

    dropped: dict[str, int] = {}
    for row in unscored:
        dropped[row["reason"]] = dropped.get(row["reason"], 0) + 1
    weighted = [f for f in SCORING_FACTORS if float(phase_weights.get(f, 0.0)) > 0]
    missing_rate = {
        f: (sum(1 for r in candidates if r["factors"].get(f) is None) / len(candidates)
            if candidates else None)
        for f in weighted
    }
    days = [r["as_of"] for r in candidates if r["as_of"]]
    held_set = {str(t) for t in (held or [])}
    coverage = {
        "phase": phase, "market": market,
        "universe": n_universe, "scored": len(scored),
        "coverage": len(scored) / n_universe,
        "dropped_timeout": dropped.get("timeout", 0),
        "dropped_other": sum(n for k, n in dropped.items() if k != "timeout"),
        "dropped": dropped,
        "from_cache_fallback": sum(1 for r in candidates if r["source"] == "fallback"),
        "undated": sum(1 for r in candidates if not r["as_of"]),
        "as_of_min": min(days) if days else None,
        "as_of_max": max(days) if days else None,
        "unscored": sorted(unscored, key=lambda row: row["ticker"]),
        "weighted_factors": weighted,
        "factor_missing_rate": missing_rate,
        "factors_degraded": [f for f, rate in missing_rate.items()
                             if rate is not None and rate > FACTOR_MISSING_MAX],
        "factor_status": factor_state,
        "held_unscored": sorted(held_set & {row["ticker"] for row in unscored}),
        "note": "",
    }
    log.info(f"OHLCV fetch 완료 — {len(scored)}/{n_universe} 종목 점수 산출"
             + (f" · 미산출 {dropped}" if dropped else ""))
    if not coverage_ok(coverage):
        for problem in coverage_problems(coverage):
            log.warning("추천 커버리지: %s", problem)
    if not scored:
        log.info("recommend: 점수가 나온 종목 없음 — universe ohlcv 부족 추정")
        return [], coverage

    # **자르기 전에 남긴다(2026-09-02).** 예전에는 추천 종목이 텔레그램으로만
    # 나가고 `quant_rebalance_last.json`에는 chat_id만 남아, 탭 B가 잴 원자료가
    # 없었다. 선정 아래 같은 수를 대조군으로 함께 남긴다.
    if log_path is not None:
        try:
            import bot_signal_log as _bsl
            from datetime import datetime as _dt
            _bsl.log_ranked("quant", scored,
                            at=_dt.now().strftime("%Y-%m-%dT%H:%M:%S"),
                            top_n=int(top_n), path=log_path, phase=phase,
                            score_of=lambda r: r.composite_score,
                            extra_of=lambda r: {"주도": max(r.z_factors,
                                                          key=lambda f: r.z_factors[f])
                                                if r.z_factors else None})
        except Exception as e:                                  # noqa: BLE001
            log.warning(f"봇 신호 기록 실패(무시): {e}")
    return scored[:top_n], coverage


def recommend_top_n(
    phase: str,
    universe: list | None = None,
    market: str = "KOSPI200",
    top_n: int | None = None,
    weights: dict | None = None,
    fundamentals: dict | None = None,
    market_caps: dict | None = None,
    log_path=None,
    *,
    momentum_lookback: int = 252,
    momentum_skip: int = 21,
    vol_window: int = 63,
) -> list[StockRecommendation]:
    """phase별 Top N 종목 추천 (결정론 z-score 가중합).

    Args:
      phase: Recovery / Expansion / Slowdown / Contraction
      universe: 직접 주입(테스트용). None이면 kium_bot.fetch_universe(market).
      market: KOSPI200 / KOSDAQ150 / KOSPI200+KOSDAQ150
      top_n: 미지정 시 phase별 디폴트 (Recovery/Expansion 8 / Slowdown 6 / Contraction 4)
      weights: 미지정 시 wiki 파싱 → fallback (PHASE_FACTOR_WEIGHTS_FALLBACK)
      fundamentals/market_caps: 직접 주입(테스트용). None이면 API/전용 수집 계층 사용.

    Returns:
      Top N StockRecommendation. universe 비었거나 phase 모르면 빈 list.

    몇 종목이 빠졌는지는 여기서 알 수 없다 — 필요하면 같은 계산의
    `recommend_with_coverage`를 쓴다(반환형을 바꾸지 않으려고 따로 뒀다).
    """
    recs, _coverage = recommend_with_coverage(
        phase, universe, market, top_n, weights, fundamentals, market_caps, log_path,
        momentum_lookback=momentum_lookback, momentum_skip=momentum_skip,
        vol_window=vol_window,
    )
    return recs


def format_recommendations(
    phase: str,
    recommendations: list,
    *,
    confidence: float | None = None,
    needs_recheck: bool = False,
    weights: dict | None = None,
    snapshot_text: str | None = None,
    coverage: dict | None = None,
) -> str:
    """텔레그램/웹 UI 출력 텍스트. snapshot_text 있으면 헤더에 첨부.

    coverage(선택): `recommend_with_coverage`의 커버리지 — 몇 종목이 점수를 못
    받았는지, 시세 기준일, 팩터 결측을 글에 붙인다.
    """
    emoji = PHASE_EMOJI.get(phase, "")
    lines: list[str] = []
    if snapshot_text:
        lines.append(snapshot_text)
        lines.append("")
        lines.append("─" * 30)
        lines.append("")
    lines.append(f"📈 콴텍봇 종목 추천 — {emoji} {phase} (Top {len(recommendations)})")
    if confidence is not None:
        suffix = " ⚠️ 재진단 권고" if needs_recheck else ""
        lines.append(f"   확신도 {confidence:.0%}{suffix}")
    if weights:
        wstr = " · ".join(
            f"{f}={weights.get(f, 0):.2f}"
            for f in SCORING_FACTORS if weights.get(f, 0) > 0
        )
        if wstr:
            lines.append(f"   가중: {wstr}")
    lines.append(
        "⚠️ 생존편향 주의 (현재 상장 종목만) — 6개월 paper trading 검증 후 KIS"
    )
    coverage_text = format_coverage(coverage) if coverage is not None else ""
    if coverage_text:
        lines.append(coverage_text)
    lines.append("")
    if not recommendations:
        lines.append("(결과 없음 — universe·가중치·OHLCV 데이터 확인 필요)")
        return "\n".join(lines)
    for i, r in enumerate(recommendations, 1):
        cur_s = f"{r.current_price:,.0f}원" if r.current_price else "N/A"
        lines.append(
            f"{i:>2}. {r.name} ({r.ticker})  "
            f"점수 {r.composite_score:+.2f}  현재 {cur_s}"
        )
        parts: list[str] = []
        for f in SCORING_FACTORS:
            z = r.z_factors.get(f)
            if z is not None:
                parts.append(f"{f[:3]} {z:+.1f}")
        if parts:
            lines.append("     " + " · ".join(parts))
    if phase == "Contraction":
        lines.append("")
        lines.append(
            "💡 Contraction — 채권 ETF 50% 권고 "
            "(KODEX 국고채3년 / TIGER 단기통안채)"
        )
    lines.append("")
    lines.append(
        "💡 v3.23 v2 — 결정론 z-score 가중합. 실주문 안 함. "
        "매월 첫 영업일 09:30 자동 푸시."
    )
    return "\n".join(lines)


# ─── CLI ─────────────────────────────────────────


def _cli() -> None:
    # CLI 직접 실행 시 .env 자동 로드 (텔레그램/웹 UI에서 호출될 땐 이미 환경에 있음).
    # 봇 라이브러리(load_dotenv) 없으면 silent skip.
    try:
        from dotenv import load_dotenv  # type: ignore
        from pathlib import Path
        env_path = Path(__file__).resolve().parent.parent / ".env"
        if env_path.exists():
            load_dotenv(env_path)
    except ImportError:
        pass

    import argparse
    p = argparse.ArgumentParser()
    p.add_argument("action", nargs="?", default="phase",
                   choices=["phase", "recommend"])
    p.add_argument("--months", type=int, default=24)
    p.add_argument("--top-n", type=int, default=None,
                   help="recommend 시 Top N (미지정 시 phase별 디폴트)")
    p.add_argument("--market", default="KOSPI200")
    p.add_argument("--phase-override", default=None,
                   choices=[None, "Recovery", "Expansion", "Slowdown", "Contraction"])
    args = p.parse_args()
    text, _ = run(
        args.action, months=args.months,
        top_n=args.top_n, market=args.market,
        phase_override=args.phase_override,
    )
    print(text.replace("\\n", "\n"))


if __name__ == "__main__":
    _cli()
