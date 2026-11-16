"""fetch_guard.py — 외부 호출 한 겹: 끝나는 시간 제한 · 유한한 재시도 · 조용한 출력 (2026-11-12)

왜 있나. 외부 호출(FDR·pykrx·yfinance·FRED·ECOS)이 호출부마다 제각각이었다.

    2026-10-01  quant_run이 KRX 응답 없이 멈춰 월간 잡이 25일간 건너뛰어졌다
    2026-11-10  「3초만 대기」가 무제한이었다 — `with ThreadPoolExecutor`가 빠져나갈
                때 멈춘 호출을 끝까지 기다렸다
    상시        빈 응답·예외·시간 초과가 전부 `None` 또는 `[]`로 뭉개져, 휴장일과
                장애를 로그에서도 호출부에서도 가를 수 없었다

그래서 결과에 **상태를 싣는다.** `guarded_fetch(...)`는 예외를 던지지 않고
`Fetched(status, value, rows, last_obs, fetched_at, source, detail)`을 돌려준다.

    ok       값이 있다
    empty    호출은 성공했는데 비었다(휴장일·없는 종목)
    error    예외가 났다(재시도를 다 썼다)
    timeout  제한 시간 안에 끝나지 않았다

**시간 제한의 원리와 한계.** 파이썬은 스레드를 죽일 수 없다. 그래서 호출을
**데몬 스레드**에서 돌리고 기다림만 끊는다(`telegram_bot._start_quant_thread`와 같은
방법). 공용 풀(`asyncio.to_thread`·`ThreadPoolExecutor`)은 쓰지 않는다 — 멈춘 호출이
워커를 차지하면 다른 일이 굶고, 풀 워커는 데몬이 아니라 종료까지 붙잡는다.
시간 초과된 호출은 **버려질 뿐 계속 돈다.** 소켓이 풀릴 때까지 스레드 하나와 연결
하나를 쥐고 있고, 끝나면 부수 효과(캐시 쓰기 등)도 그때 일어난다. 버려진 스레드가
쌓이지 않도록 source별로 세어 두고, `MAX_ABANDONED`개가 아직 안 끝났으면 새 호출을
시작하지 않고 곧바로 `timeout`을 돌려준다(상류가 멈춘 동안의 차단기).

**조용한 출력.** pykrx는 KRX 로그인 계정 ID를 stdout에 찍는다 — 매일 로그에 남길
값이 아니다. `contextlib.redirect_stdout`은 `sys.stdout`을 **프로세스 전체에서**
바꾸므로 스레드에서 쓰면 위험하다: 버려진 스레드가 리다이렉트를 쥔 채 남으면 본
스레드의 출력(수집기 요약 JSON)까지 영영 사라진다. 여기서는 스레드를 구분하는
대리 스트림을 쓴다 — 「조용히」 표시된 스레드의 쓰기만 버린다. C 수준(fd 1) 출력과,
그 스레드가 새로 띄운 자식 스레드의 출력은 막지 못한다.
"""
from __future__ import annotations

import contextlib
import logging
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Optional

log = logging.getLogger("fetch_guard")

STATUSES = ("ok", "empty", "error", "timeout")
MAX_ABANDONED = 8          # source 하나에 아직 안 끝난 버려진 호출이 이만큼이면 새로 부르지 않는다
DEFAULT_RETRIES = 1        # 첫 시도 뒤 다시 해 보는 횟수(예외에만)
DEFAULT_BACKOFF = 0.5      # 초. 재시도마다 두 배

_SECRET_RE = re.compile(r"(?i)((?:api_?key|auth_?key|servicekey|token|key|pw|password)=)[^&\s'\"]+")
_BOT_TOKEN_RE = re.compile(r"bot\d+:[A-Za-z0-9_-]+")


class FetchFailed(RuntimeError):
    """`Fetched.unwrap()`이 던진다 — 상태와 출처가 메시지에 들어 있다."""

    def __init__(self, fetched: "Fetched"):
        super().__init__(f"{fetched.source} {fetched.status}: {fetched.detail}")
        self.fetched = fetched


@dataclass(frozen=True)
class Fetched:
    """외부 호출 한 번의 결과. **빈 응답·예외·시간 초과를 구분해 들고 다닌다.**"""
    status: str                       # ok | empty | error | timeout
    value: Any = None
    rows: Optional[int] = None        # 값의 행 수(셀 수 있을 때)
    last_obs: Optional[str] = None    # 값 안의 마지막 관측일(YYYYMMDD, 알 수 있을 때)
    fetched_at: str = ""              # 호출이 끝난 시각(ISO)
    source: str = ""
    detail: str = ""                  # 사람이 읽는 이유(비밀값은 가린다)
    attempts: int = 1
    elapsed: float = 0.0
    error: Optional[BaseException] = field(default=None, compare=False, repr=False)

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    @property
    def failed(self) -> bool:
        """예외 또는 시간 초과 — 「비었다」와 다르다."""
        return self.status in ("error", "timeout")

    def unwrap(self, *, allow_empty: bool = True) -> Any:
        """값을 꺼낸다. 실패(또는 allow_empty=False일 때 빈 응답)면 `FetchFailed`."""
        if self.failed or (self.status == "empty" and not allow_empty):
            raise FetchFailed(self) from self.error
        return self.value


# ─── 순수 ────────────────────────────────────────────


def redact(text: Any, limit: int = 300) -> str:
    """오류 문구에서 키·토큰을 가린다(순수). 예외 메시지에 URL이 섞여 들어온다."""
    out = _SECRET_RE.sub(r"\1***", str(text))
    out = _BOT_TOKEN_RE.sub("bot***", out)
    return out[:limit]


def count_rows(value: Any) -> Optional[int]:
    """값의 행 수(순수). None이면 0, 셀 수 없는 스칼라는 1."""
    if value is None:
        return 0
    if isinstance(value, (str, bytes)):
        return 1 if value else 0
    if isinstance(value, dict):
        series = value.get("series")
        if isinstance(series, dict):
            for key in ("close", "date"):
                if isinstance(series.get(key), list):
                    return len(series[key])
        return len(value)
    try:
        return len(value)
    except TypeError:
        return 1


def find_last_obs(value: Any) -> Optional[str]:
    """값 안의 마지막 관측일(순수). DataFrame의 날짜 인덱스, 또는 series.date."""
    try:
        index = getattr(value, "index", None)
        if index is not None and not callable(index) and len(index):
            last = index[-1]
            if hasattr(last, "strftime"):
                return last.strftime("%Y%m%d")
        if isinstance(value, dict):
            import series_cache as sc
            return sc.last_obs_of(value) or sc.last_obs_of(value, "ohlcv")
    except Exception:  # noqa: BLE001 — 날짜를 못 읽는 것은 실패가 아니다
        return None
    return None


def backoff_delays(retries: int, backoff: float) -> list[float]:
    """재시도 사이의 대기(순수). 0.5 → 1.0 → 2.0 …"""
    return [backoff * (2 ** i) for i in range(max(0, int(retries)))]


# ─── 조용한 출력 (스레드 구분) ────────────────────────

_quiet_tls = threading.local()
_quiet_lock = threading.Lock()
_quiet_users = 0


class _QuietProxy:
    """「조용히」 표시된 스레드의 쓰기만 버리고 나머지는 원래 스트림으로 보낸다."""

    def __init__(self, real: Any) -> None:
        self._real = real

    def write(self, text: str) -> int:
        if getattr(_quiet_tls, "depth", 0) > 0:
            return len(text)
        return self._real.write(text)

    def flush(self) -> None:
        if getattr(_quiet_tls, "depth", 0) > 0:
            return
        try:
            self._real.flush()
        except Exception:  # noqa: BLE001
            pass

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


@contextlib.contextmanager
def quiet_output():
    """이 스레드가 stdout·stderr에 쓰는 것을 버린다(다른 스레드는 그대로).

    외부 클라이언트가 계정 ID를 찍는 것을 막는 용도다. 로그(logging)는 핸들러가
    스트림을 직접 쥐고 있어 영향받지 않는다. 대리 스트림은 쓰는 스레드가 하나라도
    있는 동안만 끼워 두고, 마지막 사용자가 나갈 때 원래 스트림으로 되돌린다 —
    버려진 스레드가 남아 있으면 대리 스트림이 남지만, 그 스레드 말고는 그대로 통과한다.
    """
    global _quiet_users
    with _quiet_lock:
        for name in ("stdout", "stderr"):
            current = getattr(sys, name)
            # 그 사이 누가 스트림을 바꿨으면(pytest capture 등) 그 위에 다시 끼운다.
            if not isinstance(current, _QuietProxy):
                setattr(sys, name, _QuietProxy(current))
        _quiet_users += 1
    _quiet_tls.depth = getattr(_quiet_tls, "depth", 0) + 1
    try:
        yield
    finally:
        _quiet_tls.depth -= 1
        with _quiet_lock:
            _quiet_users -= 1
            if _quiet_users == 0:
                for name in ("stdout", "stderr"):
                    current = getattr(sys, name)
                    if isinstance(current, _QuietProxy):
                        setattr(sys, name, current._real)


# ─── 시간 제한 ───────────────────────────────────────

_abandoned: dict[str, int] = {}
_abandoned_lock = threading.Lock()


def abandoned(source: Optional[str] = None) -> int:
    """아직 안 끝난 버려진 호출 수(전체 또는 source 하나)."""
    with _abandoned_lock:
        if source is None:
            return sum(_abandoned.values())
        return _abandoned.get(source, 0)


def _run_once(source: str, fn: Callable[..., Any], args: tuple, kwargs: dict,
              timeout: Optional[float], quiet: bool) -> tuple[str, Any]:
    """한 번 부른다 → (ok|error|timeout|busy, 값 또는 예외)."""
    if timeout is None:
        try:
            if quiet:
                with quiet_output():
                    return "ok", fn(*args, **kwargs)
            return "ok", fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 — 상태로 넘긴다
            return "error", exc

    with _abandoned_lock:
        if _abandoned.get(source, 0) >= MAX_ABANDONED:
            return "busy", None
    box: dict[str, Any] = {}
    state = {"abandoned": False}
    done = threading.Event()

    def _work() -> None:
        try:
            if quiet:
                with quiet_output():
                    box["value"] = fn(*args, **kwargs)
            else:
                box["value"] = fn(*args, **kwargs)
        except BaseException as exc:  # noqa: BLE001 — 결과로 넘긴다
            box["error"] = exc
        finally:
            with _abandoned_lock:
                done.set()
                if state["abandoned"]:
                    _abandoned[source] = max(0, _abandoned.get(source, 0) - 1)

    threading.Thread(target=_work, name=f"fetch:{source}", daemon=True).start()
    if not done.wait(timeout):
        with _abandoned_lock:
            if not done.is_set():
                state["abandoned"] = True
                _abandoned[source] = _abandoned.get(source, 0) + 1
                return "timeout", None
    if "error" in box:
        return "error", box["error"]
    return "ok", box.get("value")


def guarded_fetch(source: str, fn: Callable[..., Any], *args: Any,
                  timeout: Optional[float],
                  retries: int = DEFAULT_RETRIES,
                  backoff: float = DEFAULT_BACKOFF,
                  quiet: bool = True,
                  retry_timeout: bool = False,
                  rows_of: Optional[Callable[[Any], Optional[int]]] = None,
                  last_obs_of: Optional[Callable[[Any], Optional[str]]] = None,
                  sleep: Callable[[float], None] = time.sleep,
                  **kwargs: Any) -> Fetched:
    """외부 호출 `fn(*args, **kwargs)`를 지켜서 부른다. **예외를 던지지 않는다.**

    timeout        초. 이 시간이 지나면 반드시 돌아온다(호출은 버려진 채 계속 돈다 —
                   모듈 설명 참고). None이면 제한 없이 이 스레드에서 부른다.
    retries        **예외**가 났을 때 다시 해 보는 횟수. 사이 대기는 backoff·2배씩.
    retry_timeout  시간 초과도 재시도할지. 기본은 하지 않는다 — 멈춘 상류에 스레드를
                   더 쌓을 뿐이고, 총 대기가 (retries+1)×timeout으로 늘어난다.
    quiet          호출 스레드의 stdout·stderr를 버린다(pykrx 로그인 ID 등).
    rows_of / last_obs_of   값에서 행 수·마지막 관측일을 꺼내는 함수(기본은 추정).

    빈 값(None·길이 0)은 `empty`다 — 재시도하지 않는다(휴장일은 다시 불러도 비어 있다).
    """
    started = time.monotonic()
    delays = backoff_delays(retries, backoff)
    attempts = 0
    status, payload = "error", None
    while True:
        attempts += 1
        status, payload = _run_once(source, fn, args, kwargs, timeout, quiet)
        if status == "ok" or status == "busy":
            break
        if status == "timeout" and not retry_timeout:
            break
        if attempts > len(delays):
            break
        sleep(delays[attempts - 1])

    elapsed = round(time.monotonic() - started, 3)
    stamp = datetime.now().isoformat(timespec="seconds")
    base = dict(fetched_at=stamp, source=source, attempts=attempts, elapsed=elapsed)
    if status == "busy":
        got = Fetched(status="timeout", detail=(
            f"이전 호출 {abandoned(source)}개가 아직 끝나지 않아 새로 부르지 않았다"), **base)
    elif status == "timeout":
        got = Fetched(status="timeout",
                      detail=f"{timeout:g}초 안에 끝나지 않았다(시도 {attempts}회)", **base)
    elif status == "error":
        got = Fetched(status="error", error=payload,
                      detail=redact(f"{type(payload).__name__}: {payload}"), **base)
    else:
        try:
            rows = (rows_of or count_rows)(payload)
        except Exception:  # noqa: BLE001
            rows = None
        if payload is None or rows == 0:
            got = Fetched(status="empty", value=payload, rows=0,
                          detail="호출은 성공했으나 값이 비었다", **base)
        else:
            try:
                last = (last_obs_of or find_last_obs)(payload)
            except Exception:  # noqa: BLE001
                last = None
            got = Fetched(status="ok", value=payload, rows=rows, last_obs=last, **base)

    if got.status == "ok":
        log.debug("fetch %s → ok rows=%s last=%s %.2fs", source, got.rows, got.last_obs, elapsed)
    else:
        # 빈 응답은 휴장일마다 나온다 — 경고가 아니라 기록이다. 실패만 경고한다.
        level = logging.WARNING if got.failed else logging.INFO
        log.log(level, "fetch %s → %s (%s) 시도 %d회 %.2fs",
                source, got.status, got.detail, attempts, elapsed)
    return got
