"""proxy_indicators.py — 실시간 대리 지표 (v1, 순수 코어 + 얇은 경계)

계획서 4단계의 "실시간 대리 지표 수집(코스피 200일선 기울기, 외국인 순매수, 환율)".
공식 경기지표(CLI·BSI)는 발표가 한두 달 늦어 **지금 국면**을 말해 주지 못한다.
매일 갱신되는 값으로 그 공백을 메우는 것이 대리 지표의 목적이다.

각 지표는 원값과 함께 **위험선호 방향(risk_on / neutral / risk_off)** 을 낸다.
서로 단위가 달라(포인트·원·억원) 그대로는 합칠 수 없기 때문이다. 다만 방향으로
바꾸는 순간 정보가 줄어드므로 원값도 항상 같이 남긴다.

**모르는 것은 채우지 않는다.** 수집 실패한 지표는 `None`이고, 그 사실이 결과에
남는다(`available` / `missing`). 값을 0이나 직전 값으로 메우면 "중립"이라는 없는
사실이 만들어지고, 그 위에 쌓은 나우캐스팅은 근거 없는 숫자가 된다.

지표별 성격:
  - **코스피 200일선 기울기** — 로컬 일봉 캐시만 쓴다(네트워크 불필요). 가장 안정적.
  - **원/달러 환율** — 원화 약세는 외국인 자금 이탈과 같이 가는 경향. ECOS.
  - **외국인 순매수** — 수급의 직접 신호. pykrx.
  - **VIX** — 미국 변동성. ~~VKOSPI 대용~~ **2026-09-01 실측으로 취소.**
    진짜 VKOSPI가 수집되기 시작하면서 대조할 수 있게 됐고, 겹치는 404일에서
    판정 일치 36.6%(무관할 때 기대 35.5%) · **코헨 kappa +0.018** ·
    수준 상관 +0.029 · 일간 변화 상관 −0.030이었다. **대용이었던 적이 없다.**
    "같은 지표가 아니다"라고 단서를 달아둔 것만으로는 부족했다 — 단서는
    숫자가 아니고, 숫자가 나오기 전까지 우리는 그걸 대용으로 쓰고 있었다.
  - **VKOSPI** — 진짜 한국 변동성지수(KRX OPEN API, 2026-09-01 개통).
    판정 임계값은 비중 규칙과 같은 값(승인 원장)을 쓴다.
"""
from __future__ import annotations

import logging
from typing import Optional

import env_config
import series_cache as sc

log = logging.getLogger("proxy_indicators")

MA_WINDOW = 200        # 200일선
SLOPE_LOOKBACK = 20    # 기울기를 재는 구간(거래일)

# 방향 판정 임계값 — 모두 **가설**이다. 표본이 쌓이면 재조정한다.
SLOPE_FLAT_PCT = 0.5       # 200일선 20일 변화가 이 안이면 중립(%)
FX_MOVE_PCT = 2.0          # 20일 환율 변화가 이 이상이면 방향으로 본다(%)
VIX_CALM = 18.0
VIX_STRESS = 28.0


# ─── 순수 계산 ───────────────────────────────────────


def moving_average(values: list[float], window: int) -> Optional[float]:
    if not values or len(values) < window:
        return None
    return sum(values[-window:]) / window


def ma_slope_pct(closes: list[float], window: int = MA_WINDOW,
                 lookback: int = SLOPE_LOOKBACK) -> Optional[float]:
    """200일선이 최근 `lookback` 거래일 동안 몇 % 움직였는가(순수).

    수준(현재가가 200일선 위/아래)이 아니라 **기울기**를 본다. 수준은 이미 지나간
    이야기이고, 기울기는 추세가 아직 살아 있는지를 말한다.
    """
    if len(closes) < window + lookback:
        return None
    now = moving_average(closes, window)
    prev = moving_average(closes[:-lookback], window)
    if not now or not prev:
        return None
    return round((now / prev - 1) * 100, 3)


def pct_change(values: list[float], lookback: int) -> Optional[float]:
    if len(values) < lookback + 1 or not values[-lookback - 1]:
        return None
    return round((values[-1] / values[-lookback - 1] - 1) * 100, 3)


def _state(value: Optional[float], *, risk_on_above: float,
           risk_off_below: float) -> str:
    if value is None:
        return "unknown"
    if value >= risk_on_above:
        return "risk_on"
    if value <= risk_off_below:
        return "risk_off"
    return "neutral"


def slope_state(slope: Optional[float]) -> str:
    """200일선이 오르면 위험선호, 내리면 위험회피."""
    return _state(slope, risk_on_above=SLOPE_FLAT_PCT, risk_off_below=-SLOPE_FLAT_PCT)


def fx_state(change_pct: Optional[float]) -> str:
    """**원화 약세(환율 상승)가 위험회피다.** 부호가 뒤집힌다 — 여기서 자주 틀린다."""
    if change_pct is None:
        return "unknown"
    move = _param("fx.move", FX_MOVE_PCT)
    return _state(-change_pct, risk_on_above=move, risk_off_below=-move)


def flow_state(net_value: Optional[float]) -> str:
    """외국인 순매수는 그대로 위험선호. 0 근방은 중립으로 두지 않는다 —
    금액은 규모가 제각각이라 임의의 중립 폭을 정할 근거가 없다."""
    if net_value is None:
        return "unknown"
    return "risk_on" if net_value > 0 else ("risk_off" if net_value < 0 else "neutral")


def _param(key: str, fallback: float) -> float:
    """승인 원장의 값. 못 읽으면 코드 초기값."""
    try:
        import param_registry as _pr

        return _pr.active_value(key)
    except Exception:  # noqa: BLE001
        return fallback


def vix_state(vix: Optional[float]) -> str:
    """VIX가 낮으면 위험선호. 판정 방향이 다른 지표들과 반대라 따로 둔다."""
    if vix is None:
        return "unknown"
    calm = _param("vix.calm", VIX_CALM)
    stress = _param("vix.stress", VIX_STRESS)
    if vix <= calm:
        return "risk_on"
    if vix >= stress:
        return "risk_off"
    return "neutral"


def vkospi_state(vkospi: Optional[float]) -> str:
    """VKOSPI 밴드 → 위험선호/회피. **임계값은 실제로 도는 값을 그대로 쓴다.**

    VIX와 달리 교과서 상수를 쓰지 않는다 — `kium_bot.active_thresholds()`가
    돌려주는 값(승인 원장 또는 코드 초기값)을 읽는다. 비중 규칙과 나우캐스팅이
    **서로 다른 임계값으로 같은 지표를 판정하면**, 둘 중 하나가 맞아도 왜
    맞았는지 알 수 없다.
    """
    if vkospi is None:
        return "unknown"
    try:
        import kium_bot as _kb

        high, low, _src = _kb.active_thresholds()
    except Exception:  # noqa: BLE001
        return "unknown"
    if vkospi < low:
        return "risk_on"
    if vkospi > high:
        return "risk_off"
    return "neutral"


def indicator(name: str, value, state: str, *, unit: str = "",
              as_of: Optional[str] = None, source: str = "",
              note: str = "") -> dict:
    return {"name": name, "value": value, "state": state, "unit": unit,
            "as_of": as_of, "source": source, "note": note,
            "available": value is not None}


def summarize(items: list[dict]) -> dict:
    """지표 묶음 → 방향 집계(순수).

    **가중 평균을 내지 않는다.** 서로 단위가 다르고 신뢰도도 다른데 하나의 숫자로
    합치면 그 숫자가 어디서 왔는지 알 수 없게 된다. 방향별 개수와 미확보 목록만 낸다.
    가중 평균(나우캐스팅)은 각 지표의 예측력이 실측으로 확인된 뒤에 얹는다.
    """
    counts = {"risk_on": 0, "neutral": 0, "risk_off": 0, "unknown": 0}
    for item in items:
        counts[item["state"]] = counts.get(item["state"], 0) + 1
    available = [i for i in items if i["available"]]
    missing = [i["name"] for i in items if not i["available"]]
    lean = "판정 불가"
    if available:
        if counts["risk_on"] > counts["risk_off"]:
            lean = "위험선호 우세"
        elif counts["risk_off"] > counts["risk_on"]:
            lean = "위험회피 우세"
        else:
            lean = "혼조"
    return {"counts": counts, "n_available": len(available),
            "n_total": len(items), "missing": missing, "lean": lean}


def verification_notes(names, ledger=None) -> dict:
    """지표별 검증 상태(얇은 I/O). 원장이 없으면 전부 「미측정」.

    **화면이 지표를 그냥 보여주면 사람은 예측력 있는 신호로 읽는다.**
    2026-09-02 실측: 외국인 순매수는 2,162건에서 적중 50.0%(기준선 54.7%)로
    **예측력이 없다고 말할 수 있는** 상태가 됐고, 200일선 기울기도 1,490건에서
    같은 판정을 받았다. 그 사실을 지표 옆에 붙인다.
    """
    try:
        import nowcast_eval as ne
        if ledger is None:
            ledger = env_config.default_env_path().parent / "data" / "private" / \
                "state" / ne.VALIDATION_FILE
            try:
                from storage_paths import PATHS
                ledger = PATHS.private_state_file(ne.VALIDATION_FILE)
            except Exception:                               # noqa: BLE001
                pass
        import finding_ledger as fl
        record = fl.latest(ledger)
        return {n: ne.indicator_note(n, record) for n in names}
    except Exception as exc:                                # noqa: BLE001
        log.debug("검증 상태 조회 실패: %s", exc)
        return {n: "미측정" for n in names}


def format_snapshot(snap: dict, notes: dict | None = None) -> str:
    mark = {"risk_on": "🟢", "neutral": "🟡", "risk_off": "🔴", "unknown": "⚪"}
    s = snap["summary"]
    if notes is None:
        notes = verification_notes([i["name"] for i in snap["indicators"]])
    dead = [n for n, note in notes.items() if "예측력 없음" in note]
    head = (f"📡 실시간 대리 지표 — {s['lean']} "
            f"({s['n_available']}/{s['n_total']} 확보)")
    if dead:
        head += f"\n  ⚠️ 이 중 {len(dead)}개는 **다음 날 방향 예측력이 없다고 측정된 지표**입니다"
    # 방향은 못 맞혀도 그 뒤 흔들림을 앞서 말하는 지표가 있다(2026-10-26 위험 검정).
    risky = [n for n, note in notes.items() if "위험 정보 있음" in note]
    if risky:
        head += (f"\n  ℹ️ {', '.join(risky)}: risk_off 뒤 변동성이 실제로 컸다 — "
                 "방향이 아니라 위험 크기로 읽는다")
    lines = [head]
    for i in snap["indicators"]:
        value = "—" if i["value"] is None else f"{i['value']}{i['unit']}"
        line = f"  {mark[i['state']]} {i['name']}: {value}"
        if i["as_of"]:
            line += f"  ({i['as_of']})"
        note = notes.get(i["name"])
        if note:
            line += f"  [{note}]"
        lines.append(line)
        if i["note"]:
            lines.append(f"      ※ {i['note']}")
    if s["missing"]:
        lines.append(f"  미확보: {', '.join(s['missing'])} — 값을 만들어 채우지 않습니다.")
    if snap.get("missing_env"):
        # "수집 실패"와 "키가 없어서 시도조차 못 함"은 고쳐야 할 곳이 다르다.
        lines.append(f"  ⚙️ 자격 정보 미설정: {', '.join(snap['missing_env'])} "
                     f"(.env 확인 — 수집 실패가 아니라 시도 자체를 못 한 것)")
    lines.append("  ※ 방향 임계값은 가설입니다. **[ ] 안이 그 가설의 검증 상태**이며,"
                 " 「예측력 없음」은 표본이 충분한데도 기준선(늘 상승)을 못 넘었다는 뜻입니다.")
    return "\n".join(lines)


# ─── 경계 (I-O) ──────────────────────────────────────


# KOSPI 캐시가 이 일수(달력)보다 오래되면 **쓰지 않는다.** 2026-09-17부터 3주간
# 상류(FDR KS11)가 멈췄는데 200일선 기울기는 `available=True`로 콴텍봇 국면·
# 비중에 계속 들어갔다 — 기울기가 느리게 움직이는 값이라 더 눈에 안 띄었다.
# 값이 있는데 낡은 것과 값이 없는 것은 같은 처지다(VKOSPI와 같은 원칙).
KOSPI_STALE_DAYS = 7


def kospi_cache_is_stale(as_of: Optional[str], today: Optional[str] = None,
                         stale_days: int = KOSPI_STALE_DAYS) -> bool:
    """기준일이 오늘보다 stale_days 넘게 뒤면 True(순수). 기준일 없으면 True."""
    from datetime import date, datetime
    if not as_of:
        return True
    ref = str(today or date.today().strftime("%Y%m%d"))
    try:
        gap = (datetime.strptime(ref, "%Y%m%d")
               - datetime.strptime(str(as_of), "%Y%m%d")).days
    except ValueError:
        return True
    return gap > stale_days


def _kospi_series(*, today: Optional[str] = None,
                  stale_days: int = KOSPI_STALE_DAYS
                  ) -> tuple[list[float], Optional[str]]:
    """로컬 KOSPI 일봉 캐시 → (종가, 기준일). 네트워크를 쓰지 않는다.

    **낡은 캐시는 빈 목록으로 돌려준다**(기준일은 남겨 화면이 언제 멈췄는지
    말하게 한다). 그러면 기울기가 None이 되고 지표는 「미확보」로 뜬다.
    """
    try:
        # 읽기는 `series_cache.load_latest` 한 곳(2026-11-12). 문턱만 여기 것을 쓴다 —
        # 200일선 기울기는 느리게 움직여 계약표의 4일보다 넉넉한 7일을 유지한다.
        payload = sc.load_latest("index_kospi")
        if not payload:
            return [], None
        closes = list(payload["series"]["close"])
        as_of = str(payload["series"]["date"][-1])
        if kospi_cache_is_stale(as_of, today, stale_days):
            log.warning("KOSPI 캐시가 낡았다(마지막 %s) — 200일선 기울기를 내지 않는다",
                        as_of)
            return [], as_of
        return closes, as_of
    except Exception as exc:  # noqa: BLE001
        log.warning("KOSPI 캐시 로드 실패: %s", exc)
        return [], None


# VKOSPI 캐시가 이 일수보다 오래되면 **쓰지 않는다.** 변동성 지표는 오래될수록
# 위험하다 — 급등한 뒤 수집이 멈추면 캐시는 조용한 옛날 값을 계속 돌려주고,
# 비중 규칙은 "평온하다"고 판단한다. 모르는 편이 낫다.
VKOSPI_STALE_DAYS = 5


def _vkospi_latest(*, today: Optional[str] = None,
                   stale_days: int = VKOSPI_STALE_DAYS
                   ) -> tuple[Optional[float], Optional[str]]:
    """로컬 VKOSPI 캐시 → (종가, 기준일). 네트워크를 쓰지 않는다.

    **오래된 값은 None으로 돌려준다.** 값이 있는데 낡은 것과 값이 없는 것은
    비중 규칙 입장에서 같은 처지다 — 둘 다 '지금'을 모른다.
    """
    try:
        from datetime import date, datetime
        payload = sc.load_latest("index_vkospi")
        if not payload:
            return None, None
        series = payload.get("series") or {}
        closes = list(series.get("close") or [])
        dates = list(series.get("date") or [])
        if not closes or not dates:
            return None, None
        as_of = str(dates[-1])
        ref = str(today or date.today().strftime("%Y%m%d"))
        try:
            gap = (datetime.strptime(ref, "%Y%m%d")
                   - datetime.strptime(as_of, "%Y%m%d")).days
        except ValueError:
            return None, as_of
        if gap > stale_days:
            log.warning("VKOSPI 캐시가 %d일 낡았다(%s) — 비중 규칙에 쓰지 않는다",
                        gap, as_of)
            return None, as_of
        return float(closes[-1]), as_of
    except Exception as exc:  # noqa: BLE001
        log.warning("VKOSPI 캐시 로드 실패: %s", exc)
        return None, None


# 환율 변화율을 재는 구간과, 캐시가 이만큼 낡으면 쓰지 않는 기준.
# 기준은 계약표(`series_cache.CONTRACTS["fx"]`)가 원본이다.
FX_CHANGE_DAYS = 20
FX_STALE_DAYS = sc.CONTRACTS["fx"]["max_age_days"]
FX_MAX_GAP_DAYS = 10     # 이보다 긴 날짜 구멍 너머로는 변화율을 재지 않는다
FX_META = {"pair": "USD/KRW", "source": "ECOS 731Y001"}


def contiguous_tail(dates: list[str], closes: list[float],
                    max_gap_days: int = FX_MAX_GAP_DAYS
                    ) -> tuple[list[str], list[float]]:
    """끝에서부터 **날짜가 이어지는** 구간만(순수).

    병합된 이력에는 구멍이 있을 수 있다(옛 502일 + 최근 3개월처럼). 구멍 너머의
    값과 비교하면 「20일 변화율」이 몇 달치 변화가 된다 — 숫자는 멀쩡해 보인다.
    """
    if not dates or len(dates) != len(closes):
        return list(dates), list(closes)
    start = len(dates) - 1
    while start > 0:
        gap = sc.age_days(dates[start - 1], dates[start])
        if gap is None or gap > max_gap_days:
            break
        start -= 1
    return list(dates[start:]), list(closes[start:])


def _fx_series(*, refresh: bool = True, today: Optional[str] = None
               ) -> tuple[list[float], Optional[str]]:
    """원/달러 일간 종가 (오름차순, 기준일). 캐시 우선, 낡으면 ECOS로 갱신.

    **여기가 v3.64까지 비어 있던 자리다.** `_fetch_ecos_series_raw`가 월간만
    지원해 원/달러는 최신값 하나만 들어왔고, 그래서 `fx_change`가 상수 `None`
    이었다 — `fx_state`는 줄곧 `unknown`. 임계값이 안 걸린 게 아니라
    **계산 자체를 한 적이 없었다.**

    2026-11-12 두 가지를 고쳤다.
      ① 갱신할 때 3개월치를 **새 파일명으로** 썼다 — 읽는 쪽은 최신 파일 하나만
         보므로 2026-09-01의 502일 이력이 그 뒤 열 번의 갱신에 가려졌다.
         이제 `series_cache.merge_write`로 병합한다(가려진 이력도 되살아난다).
      ② 새로 받은 자료의 마지막 날이 **여전히 낡았는지 다시 보지 않았다.**
         상류(ECOS)가 멈추면 "방금 받았다"는 이유로 묵은 값이 현재 값이 됐다.
    """
    def _read() -> tuple[list[float], Optional[str]]:
        payload = sc.load_latest("fx")
        if not payload:
            return [], None
        series = payload.get("series") or {}
        closes = [float(c) for c in series.get("close") or []]
        dates = [str(d) for d in series.get("date") or []]
        dates, closes = contiguous_tail(dates, closes)
        return closes, (dates[-1] if dates else None)

    def _stale(as_of: Optional[str]) -> bool:
        gap = sc.age_days(as_of, today)
        return gap is None or gap > FX_STALE_DAYS

    try:
        closes, as_of = _read()
    except (OSError, ValueError, TypeError) as exc:
        log.warning("원/달러 캐시 읽기 실패: %s", exc)
        closes, as_of = [], None

    if not refresh or not _stale(as_of):
        return closes, as_of

    # 캐시가 없거나 낡았다 — 받아온다. **실패해도 낡은 값을 쓰지 않는다.**
    try:
        import quant_bot as qb

        # 시리즈 코드는 fx_calibrate가 원본이다 — 두 곳에 같은 코드를 두면
        # 한쪽만 바뀌는 날이 온다(오늘 vix_calibrate에서 실제로 겪었다).
        from fx_calibrate import FX_SERIES as _FX

        payload = qb._fetch_ecos_series_raw(
            _FX["stat_code"], _FX["item_code"], _FX["cycle"], 3)
        series = qb._parse_ecos_series(payload)
        if not series:
            log.warning("원/달러 ECOS 응답이 비었다 — 변화율을 내지 않는다")
            return [], as_of
        dates = [str(d) for d, _ in series]
        closes = [float(v) for _, v in series]
        try:
            sc.merge_write("fx", dates, closes, meta=FX_META)
        except (OSError, ValueError) as exc:
            log.warning("원/달러 캐시 저장 실패(측정은 계속): %s", exc)
        dates, closes = contiguous_tail(dates, closes)
        if _stale(dates[-1]):
            log.warning("원/달러를 새로 받았는데도 마지막이 %s — 상류가 멈췄다. "
                        "변화율을 내지 않는다", dates[-1])
            return [], dates[-1]
        return closes, dates[-1]
    except Exception as exc:  # noqa: BLE001
        log.warning("원/달러 일간 조회 실패 — 변화율 미확보: %s", exc)
        return [], as_of


def fx_change_pct(closes: list[float], days: int = FX_CHANGE_DAYS
                  ) -> Optional[float]:
    """N거래일 환율 변화율(%). 표본이 모자라면 None(순수).

    **0을 돌려주지 않는다.** 0은 '변화 없음'이라는 사실이고, 모르는 것과 다르다.
    """
    if not closes or len(closes) <= days:
        return None
    base = closes[-1 - days]
    if not base:
        return None
    return round((closes[-1] / base - 1) * 100, 3)


def _finance_value(name: str) -> tuple[Optional[float], Optional[str]]:
    """finance_bot 지표 → (값, 기준일). **실패는 None으로 돌려주고 이유를 남긴다.**

    `fetch_indicator`는 실패 시 값 없이 `{"error": ...}`를 돌려준다. 처음엔 그 dict를
    성공으로 보고 `float(item.get("value"))`를 불러 `TypeError: ... not 'NoneType'`을
    냈다 — 진짜 원인(API 키 미로딩)이 형변환 오류에 가려졌다. 값이 없으면 오류
    문구를 그대로 남긴다.
    """
    try:
        import finance_bot
        item = finance_bot.fetch_indicator(name)
        if not item:
            return None, None
        if item.get("error"):
            log.warning("%s 조회 실패: %s", name, item["error"])
            return None, None
        value = item.get("value")
        if value is None:
            log.warning("%s: 값이 비어 있음 — 채우지 않는다", name)
            return None, None
        # 키 이름은 `asof`다. `date`/`as_of`를 찾다가 기준일이 늘 비어 있었다.
        return float(value), item.get("asof") or item.get("date")
    except Exception as exc:  # noqa: BLE001
        log.warning("%s 조회 실패: %s", name, exc)
        return None, None


FOREIGN_NET_TIMEOUT_SEC = 30.0


def _foreign_net(days: int = 5) -> tuple[Optional[float], Optional[str]]:
    """최근 N거래일 외국인 순매수 합계(억원). pykrx 필요."""
    try:
        from datetime import datetime, timedelta

        import fetch_guard

        end = datetime.now()
        start = end - timedelta(days=days * 3 + 10)

        def _pull():
            from pykrx import stock
            return stock.get_market_trading_value_by_date(
                start.strftime("%Y%m%d"), end.strftime("%Y%m%d"), "KOSPI")

        # pykrx에는 시간 제한이 없고 KRX 로그인 ID를 stdout에 찍는다 — 지켜서 부른다.
        # 빈 응답(휴장·미로그인)과 예외·시간 초과가 로그에서 갈린다(2026-11-12).
        got = fetch_guard.guarded_fetch("pykrx:foreign_net", _pull,
                                        timeout=FOREIGN_NET_TIMEOUT_SEC, retries=0)
        if not got.ok:
            return None, None
        df = got.value
        col = next((c for c in ("외국인합계", "외국인") if c in df.columns), None)
        if col is None:
            return None, None
        recent = df[col].tail(days)
        return round(float(recent.sum()) / 1e8, 1), str(df.index[-1])[:10]
    except Exception as exc:  # noqa: BLE001
        log.warning("외국인 순매수 조회 실패: %s", exc)
        return None, None


def current_or_unknown(value, as_of: Optional[str], dataset: str, *,
                       today: Optional[str] = None) -> tuple[Optional[float], str]:
    """(값 또는 None, 이유). **기준일이 계약보다 낡은 값은 현재 값이 아니다.**

    VIX는 FRED의 「가장 최근 관측치」를, 외국인 순매수는 pykrx 응답의 마지막 5일을
    그대로 썼다 — 상류가 멈추면 그 값이 몇 주 전 것이어도 `available=True`로
    나우캐스팅에 들어갔다(2026-08-28 VIX 캐시, 2026-09-01 수급 캐시와 같은 실패가
    실시간 경로에만 남아 있었다). 기준일은 그대로 남겨 화면이 언제 멈췄는지 말한다.
    """
    if value is None:
        return None, ""
    verdict = sc.freshness({"last_obs": as_of}, dataset, today, min_rows=0)
    if verdict["ok"]:
        return value, ""
    log.warning("%s 값의 %s — 현재 값으로 쓰지 않는다", dataset, verdict["reason"])
    return None, f"{verdict['reason']} — 낡아 쓰지 않음"


REQUIRED_ENV = ("ECOS_API_KEY", "FRED_API_KEY", "KRX_ID", "KRX_PW")
"""이 스냅샷이 쓰는 자격 정보.

  - `ECOS_API_KEY` — 원/달러 환율(한국은행 ECOS)
  - `FRED_API_KEY` — VIX(세인트루이스 연준 FRED)
  - `KRX_ID` / `KRX_PW` — 외국인 순매수. 최근 pykrx는 이 조회에 KRX 계정 로그인을
    요구한다. 없으면 pykrx가 "KRX 로그인 실패"를 낸다.

코스피 200일선 기울기만 로컬 캐시라 키가 필요 없다 — 그래서 키가 하나도 없어도
1/4는 나온다. 그 1/4을 보고 "지표가 도는구나" 하고 넘어가기 쉬워서, 미설정 키를
결과에 명시한다.
"""


def snapshot() -> dict:
    """대리 지표 스냅샷. 실패한 지표는 None으로 남고 그 사실이 결과에 드러난다.

    **`.env`를 먼저 읽는다.** launchd·CLI로 도는 이 스크립트는 봇 프로세스의 환경을
    물려받지 못한다. 첫 실행에서 `.env`에 키가 멀쩡히 있는데도 ECOS·FRED·KRX 셋 다
    "미설정"으로 실패했다.
    """
    missing_env = env_config.ensure_env(REQUIRED_ENV)
    if missing_env:
        log.warning("자격 정보 미설정: %s — 해당 지표는 미확보로 남는다",
                    ", ".join(missing_env))
    closes, kospi_as_of = _kospi_series()
    slope = ma_slope_pct(closes)

    fx, fx_as_of = _finance_value("USD/KRW")
    fx, fx_stale = current_or_unknown(fx, fx_as_of, "fx")
    # v3.64: 일간 계열이 열려 변화율을 실제로 낸다(그전까지 상수 None이었다).
    fx_closes, fx_series_as_of = _fx_series()
    fx_change = fx_change_pct(fx_closes)
    if fx_change is None:
        log.warning("원/달러 %d일 변화율 미확보 — 방향을 판정하지 않는다",
                    FX_CHANGE_DAYS)
    if fx is None and fx_closes:
        # 최신값 조회가 실패해도 일간 계열이 있으면 수준은 알 수 있다.
        fx, fx_as_of = fx_closes[-1], fx_series_as_of

    vix, vix_as_of = _finance_value("VIX")
    vix, vix_stale = current_or_unknown(vix, vix_as_of, "vix")
    flow, flow_as_of = _foreign_net()
    flow, flow_stale = current_or_unknown(flow, flow_as_of, "flow")
    # 캐시만 읽는다(네트워크 없음). 5일 넘게 낡으면 None으로 온다.
    vkospi, vk_as_of = _vkospi_latest()

    items = [
        indicator("코스피 200일선 기울기", slope, slope_state(slope), unit="%",
                  as_of=kospi_as_of, source="로컬 일봉 캐시",
                  note=(f"최근 {SLOPE_LOOKBACK}거래일 변화" if closes else
                        (f"캐시가 {kospi_as_of}에 멈춤 — {KOSPI_STALE_DAYS}일 넘게 낡아 쓰지 않음"
                         if kospi_as_of else "캐시 없음"))),
        indicator("외국인 순매수(5일)", flow, flow_state(flow), unit="억원",
                  as_of=flow_as_of, source="pykrx", note=flow_stale),
        indicator("원/달러 환율", fx, fx_state(fx_change), unit="원",
                  as_of=fx_as_of, source="ECOS",
                  note=(f"{fx_stale} · " if fx_stale and fx is None else "")
                       + f"{FX_CHANGE_DAYS}일 변화 "
                       + ("미확보" if fx_change is None else f"{fx_change:+.2f}%")
                       + " · **후행 지표**(같은 날 −0.378 / 다음 날 +0.029, "
                         "2026-09-01) — 기록은 하되 예측 검정 대상은 아니다"),
        # **"VKOSPI 대용"이라는 표기는 2026-09-01 실측으로 취소했다.**
        # 겹치는 404일에서 판정 일치 36.6%인데 무관할 때 기대가 35.5%,
        # 코헨 kappa +0.018 — 우연과 구분되지 않는다. 수준 상관 +0.029,
        # 일간 변화 상관 −0.030. 대용이었던 적이 없다.
        # 그래도 계속 수집한다: 미국 변동성 자체가 지표일 수 있고, 그건
        # VKOSPI를 대신하는 것과 다른 주장이다.
        indicator("VIX", vix, vix_state(vix), unit="pt",
                  as_of=vix_as_of, source="FRED",
                  note=(vix_stale or
                        "미국 변동성. VKOSPI와 무관(kappa +0.018, 2026-09-01 실측)")),
        # v3.64 — 대용이 아니라 **진짜 VKOSPI**. KRX OPEN API 개통(2026-09-01)으로
        # 수집이 가능해졌다. VIX를 빼지 않는다 — 대용이 얼마나 대용이었는지는
        # 둘을 나란히 쌓아야 나중에 잴 수 있다.
        indicator("VKOSPI", vkospi, vkospi_state(vkospi), unit="pt",
                  as_of=vk_as_of, source="KRX OPEN API",
                  note="임계값은 비중 규칙과 같은 값을 쓴다(승인 원장)"),
    ]
    return {"indicators": items, "summary": summarize(items),
            "missing_env": missing_env}


def _cli() -> int:
    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    print(format_snapshot(snapshot()))
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
