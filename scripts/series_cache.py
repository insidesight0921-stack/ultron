"""series_cache.py — 캐시 신선도 계약 한 곳 + 줄어들지 않는 병합 쓰기 (2026-11-12)

왜 있나. 같은 사고가 네 번 났고 네 번 다 그 자리만 고쳤다.

    2026-08-28  VIX 이력이 멈춘 채 두 달 — 화면은 그날 값만 받아 써서 몰랐다
    2026-09-01  20일 창이 407일 이력을 같은 파일명으로 덮었다
    2026-09-01  외국인 순매수 이력이 멈춘 채 한 달
    2026-09-17  KOSPI 지수 캐시가 멈춘 채 3주 — 수집기는 매일 "성공"

공통 원인은 둘이다.

  ① **`as_of`(요청한 날)와 `last_obs`(자료 안의 마지막 관측일)를 구분하지 않았다.**
     상류가 멈추면 요청일은 계속 오늘인데 자료의 끝은 그대로다. 파일명·as_of만
     보는 읽는 쪽은 3주 묵은 값을 오늘 값으로 쓴다.
  ② **신선도 기준과 읽는 법이 호출부마다 따로였다.** `sorted(glob)[-1]`이 열 군데,
     "며칠이면 낡았나"가 다섯 군데. 한 곳을 고쳐도 나머지는 그대로 남는다.

그래서 여기 한 곳에 둔다.

  CONTRACTS       데이터셋별 계약(어디에 있고, 며칠까지 현재로 쓰고, 최소 몇 행인가)
  last_obs_of     payload의 **마지막 관측일** — 날짜 배열에서 꺼낸다(as_of가 아니다)
  load_latest     최신 캐시 한 건 읽기(깨진 최신 파일은 이전 파일로 물러난다)
  require_fresh   (ok, reason) — 낡았으면 호출부는 값을 "모름"으로 둔다
  merge_write     날짜 기준 병합 쓰기. **기존보다 짧아지는 쓰기는 거부한다**
  probe_items     ops_probe.FRESHNESS에 덧붙일 행(계약표에서 만든다)

원칙: 낡은 값을 현재 값처럼 내보내지 않는다. 낡았으면 "판정 불가 + 기준일"이다.

외부 의존 없음(표준 라이브러리만). 캐시 루트는 `price_sanity._cache_root()`를
호출 시점에 읽는다 — 기존 테스트가 그 함수를 monkeypatch해 임시 폴더로 돌린다.
"""
from __future__ import annotations

import json
import logging
import math
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Optional

log = logging.getLogger("series_cache")

# ─── 계약표 ──────────────────────────────────────────
#
# shape          파일 모양. series = {"series": {"date": [...], "close": [...]}},
#                ohlcv = 맨몸 {"date": [...], "close": [...], ...}(파일명이 요청일),
#                snapshot = 팩터 스냅샷(as_of가 실제 거래일), list = universe 목록.
# max_age_days   **읽는 쪽 규칙.** 마지막 관측일이 오늘보다 이 달력일수 넘게 뒤면
#                현재 값으로 쓰지 않는다. 주말·연휴가 끼므로 평일이 아니라 달력일이다.
# probe_max_lag  **감시 규칙**(ops_probe와 같은 뜻: 평일 수가 이 값 **이상**이면 실패).
#                수집 주기가 다르므로 읽는 쪽 규칙과 숫자가 다를 수 있다 — 둘 다 여기 둔다.
# min_rows       이보다 짧으면 쓰지 않는다(창이 이력을 덮은 흔적).
CONTRACTS: dict[str, dict[str, Any]] = {
    "index_kospi": {
        "label": "KOSPI 지수 캐시", "subdir": "indices",
        "glob": "market_index_KOSPI_*.json", "shape": "series",
        # 4일 = kium_bot API 경로가 2026-09부터 쓰던 규칙(금요일 값은 화요일까지).
        "max_age_days": 4, "probe_max_lag": 3, "min_rows": 1,
        "why": "FDR KS11이 2026-09-17에 멈춘 것을 3주간 몰랐다",
    },
    "index_vkospi": {
        "label": "VKOSPI 지수 캐시", "subdir": "indices",
        "glob": "market_index_VKOSPI_*.json", "shape": "series",
        "max_age_days": 5, "probe_max_lag": 4, "min_rows": 1,
        "why": "KRX가 하루 늦게 준다 — 여유 하나 더",
    },
    "flow": {
        "label": "외국인 순매수 이력", "subdir": "flow",
        "glob": "foreign_net_*.json", "shape": "series",
        "max_age_days": 5, "probe_max_lag": 3, "min_rows": 5,
        "why": "2026-09-01에 멈춘 채 나우캐스팅 예측 수가 늘지 않았다",
    },
    "vix": {
        "label": "VIX 이력", "subdir": "vix",
        "glob": "vix_*.json", "shape": "series",
        # 미국 장 마감 뒤 FRED가 올린다 — 한국 날짜로 늘 하루 이상 늦고,
        # 미국 휴일+주말이 겹치면 5~6일까지 정상이다.
        "max_age_days": 6, "probe_max_lag": 4, "min_rows": 1,
        "why": "2026-08-28에 멈춘 채 두 달 — 미국 장 마감이라 하루 늦게 온다",
    },
    "fx": {
        "label": "원/달러 이력", "subdir": "fx",
        "glob": "usdkrw_*.json", "shape": "series",
        # 매일 수집이 아니다 — 대리 지표가 7일 넘게 낡았을 때만 받아 온다.
        # 그래서 감시 문턱도 그 주기보다 길어야 매주 깜빡이지 않는다.
        "max_age_days": 7, "probe_max_lag": 8, "min_rows": 21,
        "why": "2026-09-09부터 3개월 창이 502일 이력을 새 파일로 가렸다",
    },
    "factors": {
        "label": "팩터 스냅샷", "subdir": "factors",
        "glob": "factor_snapshot_{market}_*.json", "shape": "snapshot",
        "max_age_days": 5, "probe_max_lag": 3, "min_rows": 100,
        "why": "quant_bot이 기준일을 보지 않고 최신 파일을 그대로 썼다",
    },
    "universe": {
        "label": "universe", "subdir": "",
        "glob": "universe_{market}_*.json", "shape": "list",
        # 구성 종목은 반기에 한 번 바뀐다 — 읽는 쪽은 넉넉히, 감시는 수집 주기로.
        "max_age_days": 10, "probe_max_lag": 3, "min_rows": 50,
        "why": "매일 16:20 수집 — 멈춰도 읽는 쪽은 옛 목록으로 조용히 돈다",
    },
    "ohlcv": {
        "label": "종목 일봉", "subdir": "ohlcv",
        "glob": "{ticker}_*.json", "shape": "ohlcv",
        # 달력 7일: 주말+명절 연휴를 견디는 최소. 그보다 낡으면 12-1 모멘텀의
        # 창(iloc[-22], iloc[-253])이 다른 구간을 가리킨다.
        # 감시는 주간 스캔 주기(월요일)라 9평일 — "키움 주간 선정"과 같은 문턱.
        "max_age_days": 7, "probe_max_lag": 9, "min_rows": 1,
        "min_coverage": 0.9,
        "why": "as_of가 요청일이라 상류가 멈춰도 파일명은 오늘이었다",
    },
}

_DAY_SUFFIX_RE = re.compile(r"_(\d{8})$")


class UnknownDataset(KeyError):
    pass


def contract(dataset: str) -> dict[str, Any]:
    try:
        return CONTRACTS[dataset]
    except KeyError:
        raise UnknownDataset(f"계약표에 없는 데이터셋: {dataset!r}") from None


# ─── 순수: 날짜 ──────────────────────────────────────


def norm_day(value: Any) -> Optional[str]:
    """날짜 표기 → YYYYMMDD(순수). `2026-11-10`·`20261110`·Timestamp 문자열을 받는다.

    월 단위(`202610`)나 못 읽는 값은 None — 일 단위 신선도를 판정할 수 없다.
    """
    if value is None:
        return None
    if hasattr(value, "strftime"):
        try:
            return value.strftime("%Y%m%d")
        except (ValueError, TypeError):
            return None
    digits = "".join(ch for ch in str(value)[:10] if ch.isdigit())
    if len(digits) != 8:
        return None
    try:
        datetime.strptime(digits, "%Y%m%d")
    except ValueError:
        return None
    return digits


def today_str(today: Any = None) -> str:
    return norm_day(today) or date.today().strftime("%Y%m%d")


def age_days(last_obs: Any, today: Any = None) -> Optional[int]:
    """마지막 관측일이 오늘보다 며칠(달력) 뒤인가(순수). 못 읽으면 None."""
    last = norm_day(last_obs)
    if last is None:
        return None
    ref = today_str(today)
    return (datetime.strptime(ref, "%Y%m%d") - datetime.strptime(last, "%Y%m%d")).days


def weekday_lag(last_obs: Any, today: Any = None) -> Optional[int]:
    """`last_obs` 다음 날부터 오늘까지의 평일 수(순수). 휴장일도 평일로 센다."""
    last = norm_day(last_obs)
    if last is None:
        return None
    a = datetime.strptime(last, "%Y%m%d")
    b = datetime.strptime(today_str(today), "%Y%m%d")
    n = 0
    d = a + timedelta(days=1)
    while d <= b:
        if d.weekday() < 5:
            n += 1
        d += timedelta(days=1)
    return n


# ─── 순수: payload에서 마지막 관측일·행 수 ────────────


def _date_array(payload: Any) -> Optional[list]:
    if not isinstance(payload, dict):
        return None
    series = payload.get("series")
    for holder in (series if isinstance(series, dict) else None, payload):
        if not isinstance(holder, dict):
            continue
        for key in ("date", "dates"):
            values = holder.get(key)
            if isinstance(values, list) and values:
                return values
    return None


def last_obs_of(payload: Any, shape: str = "series") -> Optional[str]:
    """payload의 **마지막 관측일**(YYYYMMDD, 순수). 모르면 None.

    우선순위: ① 명시된 `last_obs` ② 날짜 배열의 마지막 값 ③ snapshot·list 모양에
    한해 `as_of`. 시계열(series·ohlcv)에서는 **`as_of`로 물러나지 않는다** —
    그 값은 요청일이고, 그것을 관측일로 읽은 것이 이 모듈이 생긴 이유다.
    """
    if isinstance(payload, dict):
        explicit = norm_day(payload.get("last_obs"))
        if explicit:
            return explicit
        dates = _date_array(payload)
        if dates:
            return norm_day(dates[-1])
        if shape in ("snapshot", "list"):
            return norm_day(payload.get("as_of"))
    return None


def rows_of(payload: Any, shape: str = "series") -> int:
    """payload의 행 수(순수). 모양을 못 읽으면 0."""
    if isinstance(payload, list):
        return len(payload)
    if not isinstance(payload, dict):
        return 0
    if shape == "snapshot":
        return max(len(payload.get("fundamentals") or {}),
                   len(payload.get("market_caps") or {}))
    if shape == "list":
        return len(payload.get("instruments") or [])
    series = payload.get("series") if isinstance(payload.get("series"), dict) else payload
    for key in ("close", "date", "dates"):
        values = series.get(key)
        if isinstance(values, list):
            return len(values)
    return 0


def freshness(payload: Any, dataset: str, today: Any = None, *,
              max_age_days: Optional[int] = None,
              min_rows: Optional[int] = None) -> dict[str, Any]:
    """이 payload를 **현재 값으로 써도 되는가**(순수).

    돌려주는 것: {ok, reason, last_obs, age_days, rows, max_age_days}.
    `max_age_days`·`min_rows`를 주면 계약표 값을 그 호출에 한해 바꾼다 —
    바꾸는 쪽이 이유를 주석으로 남길 것(예: 느리게 움직이는 200일선 기울기).
    """
    c = contract(dataset)
    shape = c["shape"]
    limit = int(c["max_age_days"] if max_age_days is None else max_age_days)
    need = int(c.get("min_rows", 0) if min_rows is None else min_rows)
    out: dict[str, Any] = {"dataset": dataset, "ok": False, "reason": "",
                           "last_obs": None, "age_days": None, "rows": 0,
                           "max_age_days": limit}
    if payload is None:
        out["reason"] = "캐시 없음"
        return out
    last = last_obs_of(payload, shape)
    rows = rows_of(payload, shape)
    out.update(last_obs=last, rows=rows)
    if last is None:
        out["reason"] = "기준일 없음 — 신선도를 판정할 수 없다"
        return out
    age = age_days(last, today)
    out["age_days"] = age
    if age is None or age < 0:
        out["reason"] = f"기준일 {last}이 오늘보다 뒤다 — 쓰지 않는다"
        return out
    if age > limit:
        out["reason"] = f"기준일 {last} — {age}일 전(허용 {limit}일)"
        return out
    if rows < need:
        out["reason"] = f"행 {rows}개 < 최소 {need}개"
        return out
    out["ok"] = True
    return out


def require_fresh(payload: Any, dataset: str, today: Any = None, **kw) -> tuple[bool, str]:
    """(ok, reason). 낡았으면 호출부는 값을 "모름"으로 두고 reason을 보여 준다."""
    got = freshness(payload, dataset, today, **kw)
    return got["ok"], got["reason"]


def bar_freshness(last_obs: Any, today: Any = None, *,
                  dataset: str = "ohlcv") -> tuple[Optional[bool], str]:
    """마지막 봉 날짜 하나로 (현재인가, 이유)(순수).

    **기준일을 모르면 False가 아니라 None이다** — 날짜 없이 종가만 든 옛 캐시나
    테스트가 주입한 자료는 판정할 수 없을 뿐 낡았다고 단정할 수 없다. 호출부는
    None을 "기준일 불명"으로 세어 보고한다(운영 수집 경로는 늘 날짜를 싣는다).
    """
    if norm_day(last_obs) is None:
        return None, "기준일 불명"
    verdict = freshness({"last_obs": last_obs}, dataset, today, min_rows=0)
    return verdict["ok"], verdict["reason"]


def fmt_day(day: Any) -> str:
    """YYYYMMDD → YYYY-MM-DD(화면용, 순수). 못 읽으면 '기준일 불명'."""
    d = norm_day(day)
    return f"{d[:4]}-{d[4:6]}-{d[6:]}" if d else "기준일 불명"


# ─── 순수: 병합 ──────────────────────────────────────


def clean_pairs(dates: Iterable[Any], values: Iterable[Any]) -> dict[str, float]:
    """(날짜, 값) → {YYYYMMDD: float}(순수). 못 읽는 날짜·유한하지 않은 값은 버린다."""
    out: dict[str, float] = {}
    for d, v in zip(dates, values):
        day = norm_day(d)
        if day is None:
            continue
        try:
            number = float(v)
        except (TypeError, ValueError):
            continue
        if math.isfinite(number):
            out[day] = number
    return out


def merge_pairs(*layers: dict[str, float]) -> dict[str, float]:
    """날짜 기준 병합(순수). 뒤에 온 층이 같은 날짜를 이긴다. **지우지 않는다.**"""
    merged: dict[str, float] = {}
    for layer in layers:
        merged.update(layer or {})
    return dict(sorted(merged.items()))


# ─── I/O: 읽기 ───────────────────────────────────────


def cache_root() -> Path:
    import price_sanity as ps
    return Path(ps._cache_root())


def _pattern(dataset: str, params: dict[str, Any]) -> tuple[str, str]:
    c = contract(dataset)
    try:
        return c["subdir"], c["glob"].format(**params)
    except KeyError as exc:
        raise ValueError(f"{dataset} 계약은 {exc.args[0]} 인자가 필요하다") from None


def _file_day(path: Path) -> str:
    m = _DAY_SUFFIX_RE.search(path.stem)
    return m.group(1) if m else ""


def list_files(dataset: str, *, root: Path | str | None = None,
               folder: Path | str | None = None, **params) -> list[Path]:
    """그 데이터셋의 캐시 파일들 — **파일명 날짜 오름차순.** 없으면 빈 목록.

    `folder`를 주면 계약의 하위 폴더 대신 그 폴더를 그대로 본다(호출부가 캐시
    폴더를 직접 들고 있는 경우 — quant_bot의 `_OHLCV_CACHE_DIR`).
    """
    subdir, pattern = _pattern(dataset, params)
    if folder is not None:
        folder = Path(folder)
    else:
        base = Path(root) if root is not None else cache_root()
        folder = base / subdir if subdir else base
    try:
        files = [p for p in folder.glob(pattern) if p.is_file() and _file_day(p)]
    except OSError as exc:
        log.warning("%s 캐시 목록 실패: %s", dataset, exc)
        return []
    return sorted(files, key=lambda p: (_file_day(p), p.name))


def _wrap(raw: Any, dataset: str, path: Path, params: dict[str, Any]) -> Optional[dict]:
    shape = contract(dataset)["shape"]
    file_day = _file_day(path)
    if shape == "list":
        if not isinstance(raw, list) or not raw:
            return None
        payload: dict[str, Any] = {"instruments": raw, "as_of": file_day}
    elif shape == "ohlcv":
        if not isinstance(raw, dict) or not raw.get("close"):
            return None
        series = {k: v for k, v in raw.items() if isinstance(v, list)}
        payload = {"as_of": file_day, "series": series}
        if raw.get("last_obs"):
            payload["last_obs"] = raw["last_obs"]
    else:
        if not isinstance(raw, dict):
            return None
        payload = dict(raw)
        payload.setdefault("as_of", file_day)
    payload.update({k: v for k, v in params.items() if k not in payload})
    payload["last_obs"] = last_obs_of(payload, shape)
    payload["rows"] = rows_of(payload, shape)
    payload["dataset"] = dataset
    payload["path"] = str(path)
    return payload


def load_latest(dataset: str, *, root: Path | str | None = None,
                folder: Path | str | None = None, **params) -> Optional[dict]:
    """최신 캐시 한 건. 없으면 None.

    돌려주는 dict에는 원본 키에 더해 `last_obs`(마지막 관측일)·`rows`·`as_of`
    (파일의 요청일)·`path`가 붙는다. **최신 파일이 깨졌으면 이전 파일로 물러난다**
    — 마지막 하나 때문에 이력 전체를 못 쓰는 상태를 2026-08-31에 겪었다.
    신선도는 여기서 판정하지 않는다. 읽은 쪽이 `require_fresh`를 부른다.
    """
    for path in reversed(list_files(dataset, root=root, folder=folder, **params)):
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.warning("%s 캐시 %s 읽기 실패 — 이전 파일로 물러난다: %s",
                        dataset, path.name, exc)
            continue
        payload = _wrap(raw, dataset, path, params)
        if payload is not None:
            return payload
        log.warning("%s 캐시 %s 형식이 달라 건너뛴다", dataset, path.name)
    return None


def load_fresh(dataset: str, today: Any = None, *, root: Path | str | None = None,
               max_age_days: Optional[int] = None, **params
               ) -> tuple[Optional[dict], dict[str, Any]]:
    """(payload 또는 None, 신선도). 낡았으면 payload는 None이고 이유가 남는다."""
    payload = load_latest(dataset, root=root, **params)
    verdict = freshness(payload, dataset, today, max_age_days=max_age_days)
    return (payload if verdict["ok"] else None), verdict


# ─── I/O: 쓰기 ───────────────────────────────────────


def _series_pairs(path: Path) -> dict[str, float]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    series = raw.get("series") if isinstance(raw, dict) else None
    if not isinstance(series, dict):
        return {}
    return clean_pairs(series.get("date") or [], series.get("close") or [])


def merge_write(dataset: str, dates: Iterable[Any], values: Iterable[Any], *,
                root: Path | str | None = None, meta: Optional[dict] = None,
                merge: bool = True, **params) -> dict[str, Any]:
    """시계열을 **기존 이력과 병합해서** 쓴다. 줄어드는 쓰기는 거부한다.

    2026-09-01에 20일 창이 407일 이력을 덮었고, 2026-09-09부터는 3개월 창이
    502일 원/달러 이력을 **새 파일명으로 가렸다**(읽는 쪽이 최신 파일 하나만
    보므로 덮어쓴 것과 같다). 그래서:

      · 최신 파일뿐 아니라 **가장 큰 파일**도 함께 병합한다 — 이미 가려진 긴
        이력이 다음 쓰기에서 되살아난다.
      · 결과가 디스크의 최신 파일보다 짧으면 쓰지 않는다(`kept_longer`).
        병합(기본)은 합집합이라 줄어들 수 없다. `merge=False`("이 자료가 전부다")로
        부른 쪽이 더 짧은 자료를 들고 오면 여기서 막힌다 — 그것이 바로 그 사고다.
      · 새 자료가 비었으면 쓰지 않는다(`empty`).

    파일명은 `<접두>_<마지막 관측일>.json`, payload에는 `as_of`와 `last_obs`가
    모두 마지막 관측일로 들어간다. 원자적으로 바꿔 쓴다.
    반환: {status ∈ written|kept_longer|empty, path, rows, rows_before, added, last_obs}
    """
    c = contract(dataset)
    if c["shape"] != "series":
        raise ValueError(f"merge_write는 series 모양만 쓴다: {dataset}")
    subdir, pattern = _pattern(dataset, params)
    base = Path(root) if root is not None else cache_root()
    folder = base / subdir if subdir else base
    new = clean_pairs(dates, values)
    files = list_files(dataset, root=base, **params)
    latest = files[-1] if files else None
    if not new:
        log.warning("%s: 새 자료가 비어 쓰지 않는다", dataset)
        return {"status": "empty", "path": str(latest) if latest else None,
                "rows": 0, "rows_before": None, "added": 0, "last_obs": None}

    layers: list[dict[str, float]] = []
    rows_before = 0
    readable = True
    if latest is not None:
        largest = max(files, key=lambda p: p.stat().st_size)
        for path in ([largest, latest] if largest != latest else [latest]):
            try:
                pairs = _series_pairs(path)
            except (OSError, ValueError, TypeError) as exc:
                # 깨진 기존 파일은 병합만 포기한다 — 새 자료 쓰기는 계속.
                log.warning("기존 %s 캐시 %s를 읽지 못해 병합에서 뺀다: %s",
                            dataset, path.name, exc)
                readable = readable and path != latest
                continue
            layers.append(pairs)
            if path == latest:
                rows_before = len(pairs)
    merged = merge_pairs(*layers, new) if merge else merge_pairs(new)
    days = list(merged)
    last = days[-1]
    if readable and len(merged) < rows_before:
        log.error("%s: 쓰려는 %d행 < 디스크 %d행 — 쓰지 않는다(이력 보호)",
                  dataset, len(merged), rows_before)
        return {"status": "kept_longer", "path": str(latest), "rows": rows_before,
                "rows_before": rows_before, "added": 0, "last_obs": last}

    payload = dict(meta or {})
    payload.update({"as_of": last, "last_obs": last,
                    "series": {"date": days, "close": [merged[d] for d in days]}})
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / pattern.replace("*", last)
    temporary = target.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    temporary.replace(target)
    added = len(merged) - rows_before
    if latest is not None and added > len(new):
        log.info("%s: 가려져 있던 이력 %d행을 되살렸다(%d → %d행)",
                 dataset, added - len(new), rows_before, len(merged))
    return {"status": "written", "path": str(target), "rows": len(merged),
            "rows_before": rows_before, "added": added, "last_obs": last}


def shadowed_history(files: list[Path], *, slack: float = 1.1) -> Optional[dict]:
    """최신 파일이 **더 긴 옛 파일을 가리고 있는가.** 아니면 None.

    읽는 쪽은 최신 파일 하나만 본다. 그래서 짧은 창을 새 파일명으로 쓰면 긴 이력은
    디스크에 남아 있어도 없는 것과 같다(2026-09-01 VKOSPI 407일→20일은 같은
    파일명이라 덮였고, 2026-09-09 원/달러 502일→71일은 새 파일명이라 가려졌다).
    마지막 관측일만 보는 신선도 검사는 이것을 못 본다 — 끝은 늘 최신이니까.
    파일 크기로 후보를 고르고(싸다), 후보가 있을 때만 두 파일의 행 수를 센다.
    """
    if len(files) < 2:
        return None
    latest = files[-1]
    try:
        latest_size = latest.stat().st_size
        biggest = max(files[:-1], key=lambda p: p.stat().st_size)
        if biggest.stat().st_size <= latest_size * slack:
            return None
        latest_rows, longest_rows = len(_series_pairs(latest)), len(_series_pairs(biggest))
    except (OSError, ValueError, TypeError):
        return None
    if longest_rows <= latest_rows:
        return None
    return {"latest": latest.name, "latest_rows": latest_rows,
            "longest": biggest.name, "longest_rows": longest_rows}


# ─── 종목 일봉 커버리지 ──────────────────────────────


def ohlcv_coverage(tickers: Iterable[str], today: Any = None, *,
                   root: Path | str | None = None,
                   max_lag: Optional[int] = None) -> dict[str, Any]:
    """universe 종목 중 **마지막 봉이 문턱 안인** 종목의 비율.

    파일명(요청일)이 아니라 파일 안 날짜 배열의 마지막 값으로 센다 — 상류가
    멈추면 파일명은 계속 오늘이다. `max_lag`은 ops_probe와 같은 뜻(평일 수가
    이 값 **이상**이면 낡음), 기본은 계약표의 `probe_max_lag`.
    """
    c = contract("ohlcv")
    limit = int(c["probe_max_lag"] if max_lag is None else max_lag)
    base = Path(root) if root is not None else cache_root()
    folder = base / c["subdir"]
    wanted = [str(t) for t in tickers]
    latest: dict[str, Path] = {}
    try:
        names = [p for p in folder.iterdir() if p.suffix == ".json"]
    except OSError:
        names = []
    for path in names:
        ticker, _, day = path.stem.partition("_")
        if len(day) == 8 and day.isdigit():
            if ticker not in latest or _file_day(latest[ticker]) < day:
                latest[ticker] = path
    fresh = stale = undated = missing = 0
    seen: list[str] = []
    examples: list[str] = []
    for ticker in wanted:
        path = latest.get(ticker)
        if path is None:
            missing += 1
            examples.append(f"{ticker}(없음)")
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            missing += 1
            examples.append(f"{ticker}(읽기 실패)")
            continue
        last = last_obs_of(raw, "ohlcv")
        if last is None:
            undated += 1
            examples.append(f"{ticker}(날짜 없음)")
            continue
        seen.append(last)
        lag = weekday_lag(last, today)
        if lag is not None and 0 <= lag < limit:
            fresh += 1
        else:
            stale += 1
            examples.append(f"{ticker}({last})")
    total = len(wanted)
    return {"universe": total, "fresh": fresh, "stale": stale, "undated": undated,
            "missing": missing, "coverage": (fresh / total) if total else None,
            "oldest": min(seen) if seen else None, "newest": max(seen) if seen else None,
            "max_lag": limit, "min_coverage": c.get("min_coverage", 0.9),
            "examples": examples[:5]}


# ─── ops_probe 행 ────────────────────────────────────

# 계약표의 어느 데이터셋·인자를 운영 감시에 올리는가. 지수·수급·VIX 네 줄은
# ops_probe.FRESHNESS에 이미 있다(문턱은 이 표의 probe_max_lag와 같은 값).
PROBE_INSTANCES: tuple[tuple[str, dict[str, str], str], ...] = (
    ("factors", {"market": "KOSPI"}, "팩터 스냅샷 KOSPI"),
    ("factors", {"market": "KOSDAQ"}, "팩터 스냅샷 KOSDAQ"),
    ("universe", {"market": "KOSPI200"}, "universe KOSPI200"),
    ("universe", {"market": "KOSDAQ150"}, "universe KOSDAQ150"),
    ("fx", {}, "원/달러 이력"),
)
OHLCV_PROBE_UNIVERSE = "KOSPI200"


def probe_items() -> tuple[dict[str, Any], ...]:
    """ops_probe.FRESHNESS에 덧붙일 행(순수) — **계약표에서 만든다.**

    kind `contract`는 `load_latest(...)["last_obs"]`를, kind `ohlcv_coverage`는
    `ohlcv_coverage(...)`를 읽는다. 문턱을 두 곳에 적지 않으려고 여기서 낸다.
    """
    rows: list[dict[str, Any]] = []
    for dataset, params, name in PROBE_INSTANCES:
        c = contract(dataset)
        rows.append({"name": name, "kind": "contract", "root": "shareable",
                     "dataset": dataset, "params": dict(params),
                     "max_lag": c["probe_max_lag"], "why": c.get("why", "")})
    c = contract("ohlcv")
    rows.append({"name": f"종목 일봉 커버리지({OHLCV_PROBE_UNIVERSE})",
                 "kind": "ohlcv_coverage", "root": "shareable",
                 "universe": OHLCV_PROBE_UNIVERSE, "max_lag": c["probe_max_lag"],
                 "min_coverage": c["min_coverage"], "why": c.get("why", "")})
    return tuple(rows)
