#!/usr/bin/env python3
"""
Paper Trading UI — 5단계 검증 사이트 골격 (v3.18 MVP).

브라우저 http://localhost:8092 (2026-11-16 8080에서 이동 — service_ports 참고).

기능 (MVP):
- 슬롯별 자본·포지션 대시보드
- 종목 검색 + 현재가 조회 (pykrx)
- 수동 매수/매도 폼
- 거래 내역 (최근 100건)

미구현 (v3.19+):
- TradingView 차트 위젯
- 키움봇 모멘텀 신호 탭
- 검증 대시보드 (성과·MDD·샤프)

구조 (2026-11-12):
- 이 파일은 서버(라우트·요청 출처 관문·입력 검증·쓰기 잠금)만 가진다.
- 화면은 `paper_ui_static/`의 index.html · app.css · app.js다. 고친 화면은 서비스를
  재시작해야 보인다(기동 때 한 번 읽는다).
- `import paper_ui`는 .env·DB를 건드리지 않는다. 시드·쓰기 런타임은 main()이 한다.

사용:
    python paper_ui.py                   # 기본: localhost:8092
    # 원격 접속은 인증을 적용한 뒤 Tailscale IPv4를 명시적으로 지정한다.
    python paper_ui.py --host <Tailscale IPv4>
"""

from __future__ import annotations

import argparse
import hmac
import json
import logging
import math
import re
import secrets
import sys
import threading
import time
import unicodedata
import uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

import uvicorn
from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

HOME = Path.home()
PROJECT = HOME / "울트론" / "ai-agent"


# 2026-11-12 — **`import paper_ui`는 아무것도 건드리지 않는다.** 이전에는 import만
# 해도 .env를 환경에 싣고 운영 paper.db를 열어 시드했다(`pdb.ensure_seed()`).
# tests/test_failure_tab_wiring.py처럼 격리 없이 import하는 테스트가 운영 DB를
# 열고 있었고, Private API가 DB를 소유하는 구성에서도 UI가 직접 DB를 열었다.
# 시드·쓰기 런타임은 main()으로 옮겼다.
#
# .env만은 서비스로 뜰 때 **아래 import보다 먼저** 읽어야 한다 — paper_db와
# storage_paths가 import 시점에 환경변수(PAPER_SEED_CAPITAL_KRW, 저장 경로)를
# 읽기 때문이다. main() 안으로 옮기면 순서가 뒤집혀 값이 조용히 기본값이 된다.
# 그래서 여기서 부르되, **스크립트로 실행된 경우에만** 읽는다.
def _load_env_when_run_as_service() -> None:
    """.env 로드 — ECOS/FRED/DART API 키 등. import된 경우에는 아무것도 하지 않는다."""
    if __name__ != "__main__":
        return
    try:
        from dotenv import load_dotenv as _ldenv

        _ldenv(PROJECT / ".env")
    except Exception:
        pass


_load_env_when_run_as_service()

sys.path.insert(0, str(PROJECT / "scripts"))
from service_ports import PAPER_UI_PORT  # noqa: E402
from storage_paths import PATHS  # noqa: E402
from krx_ticker import TICKER_RE  # noqa: E402
import paper_db as pdb  # noqa: E402
from private_data_api_client import (  # noqa: E402
    PrivateAPIError,
    PrivateDataClient,
    private_api_enabled,
)
from paper_trade_identity import build_paper_trade_write_identity  # noqa: E402
from private_write_runtime import load_private_write_runtime_bundle  # noqa: E402

# kium_bot(v3.19 신호 탭)·quant_bot(v3.23 콴텍 탭)은 쓰는 핸들러 안에서 import한다.
# 여기서 미리 싣던 것은 쓰이지 않는 이름(`kium_run`)이었고, quant_bot은 import만
# 해도 로거에 핸들러를 단다.

log = logging.getLogger("paper_ui")


# main()에서 v3 bundle 전체가 검증된 경우에만 설정한다. import/test와 v1/v2는
# 기존 direct Paper 경로를 유지한다.
_PAPER_WRITE_CLIENT = None
_PAPER_WRITE_EXECUTOR = None


def _configure_paper_write_runtime(runtime_bundle) -> None:
    global _PAPER_WRITE_CLIENT, _PAPER_WRITE_EXECUTOR
    _PAPER_WRITE_CLIENT = None
    _PAPER_WRITE_EXECUTOR = None
    if runtime_bundle is None or not runtime_bundle.paper_writes_enabled:
        return
    _PAPER_WRITE_CLIENT = runtime_bundle.build_paper_client()
    _PAPER_WRITE_EXECUTOR = runtime_bundle.build_paper_executor(_PAPER_WRITE_CLIENT)


# ─── 쓰기 잠금 (2026-11-12) ──────────────────────────────────────────────────
#
# 이전에는 main()이 번들 로딩을 try 없이 불렀다. 쓰기 준비 게이트가 막으면(예:
# 검증된 최신 백업이 24시간보다 오래됨) UI가 traceback으로 죽고 launchd가 10초마다
# 영원히 되살렸다 — **쓰기를 막으려던 가드가 조회까지 내렸다.** 텔레그램 봇은
# 2026-08-28에 같은 문제를 「봇은 뜨고 쓰기만 잠근다」로 고쳤다. 같은 방식이다.
#
#   executor 있음            → Private API 경로
#   executor 없음 + 잠금 아님 → 직접 쓰기 (Private write 미도입 환경)
#   executor 없음 + 잠금      → **거부** — "쓰기 잠금: <이유>"
#
# executor를 None으로 두는 것만으로는 부족하다. 그대로 두면 핸들러가 `pdb`로 원본
# DB에 직접 써서, 번들이 끄겠다고 선언한 통로가 오히려 열린다.
#
# **봇과 다른 점: UI는 매도도 잠근다.** 봇이 잠금 중에도 청산을 기록하는 것은 장중
# 손절·익절 모니터가 봇 안에서 돌기 때문이다(막으면 손실이 커진다). UI의 매도는
# 사람이 누르는 것이고, 그 감시는 봇이 계속 한다 — 여기서는 조회 전용으로 둔다.
_WRITE_LOCK_REASON: str | None = None

# 게이트가 "확인하지 못했다"고 말하는 방식들. 코딩 오류(TypeError·AttributeError·
# ImportError)는 잡지 않는다 — 그것까지 「잠금」으로 보이면 원인을 알 수 없다.
# private_write_runtime의 예외 클래스 이름에 기대지 않는다(전부 RuntimeError의
# 하위 클래스이고, 그 모듈은 정리 중이라 이름이 바뀔 수 있다).
_WRITE_GATE_ERRORS = (RuntimeError, ValueError, OSError)


def _start_paper_write_runtime() -> None:
    """번들을 싣는다. 게이트가 막으면 **쓰기만 잠그고 UI는 계속 뜬다.**"""
    global _WRITE_LOCK_REASON
    try:
        _configure_paper_write_runtime(load_private_write_runtime_bundle())
    except _WRITE_GATE_ERRORS as exc:
        _configure_paper_write_runtime(None)
        _WRITE_LOCK_REASON = f"{type(exc).__name__}: {exc}"[:300]
        log.error(
            "🔒 쓰기 잠금 — Paper UI는 조회 전용으로 기동합니다. 사유: %s | "
            "매수·매도·IPO 기록은 「쓰기 잠금」 오류로 답합니다. "
            "복구: python3 scripts/private_data_security.py all → 서비스 재시작",
            _WRITE_LOCK_REASON,
        )
        return
    _WRITE_LOCK_REASON = None


def _write_lock_response() -> JSONResponse | None:
    """쓰기가 잠겨 있으면 그렇게 말하는 응답, 아니면 None."""
    if _WRITE_LOCK_REASON is None:
        return None
    return JSONResponse(
        {"ok": False, "error": f"쓰기 잠금: {_WRITE_LOCK_REASON}", "write_locked": True},
        status_code=503,
    )


def _seed_if_this_process_writes() -> None:
    """UI가 paper.db에 직접 쓰는 구성일 때만 시드한다(멱등).

    Private API 경로(executor 있음)에서는 DB의 주인이 8091이고, 잠금 상태는 조회
    전용이다 — 둘 다 여기서 DB를 열지 않는다. 시드에 실패해도 죽지 않는다: 죽으면
    launchd가 되살리기를 반복할 뿐이고, 떠 있으면 화면이 오류를 보여준다.
    """
    if _PAPER_WRITE_EXECUTOR is not None or _WRITE_LOCK_REASON is not None:
        return
    try:
        pdb.ensure_seed()
    except Exception:  # noqa: BLE001
        log.exception("paper.db 시드 실패 — UI는 계속 뜹니다(조회·주문이 오류를 낼 수 있음)")

# v3.47 — 나만의 퀀트 슬롯. 2026-08-29부터 SLOT_DEFINITIONS(합계 100%)에
# 정식으로 들어가 있으므로 여기서는 이름만 잡는다. 예전처럼 ensure_slot으로
# 따로 만들면 비중 합계가 넘쳐 성과 지표가 왜곡된다.
MYQUANT_SLOT = "마이퀀트"


app = FastAPI(title="Paper Trading UI")


# ─── 요청 출처 방어 (2026-11-12) ─────────────────────────────────────────────
#
# 이 서버는 127.0.0.1에만 묶여 있지만 **브라우저는 어느 사이트에서든 127.0.0.1로
# 요청을 보낼 수 있다.** 2026-11-12 점검에서 미들웨어가 하나도 없었다.
#
#   · `await request.json()`은 Content-Type을 보지 않는다. 다른 사이트의
#     `<form enctype="text/plain">`이나 `fetch(..., {mode:"no-cors"})` POST가
#     preflight 없이 매수 핸들러까지 들어왔다.
#   · Host를 보지 않아 DNS 리바인딩(공격자 도메인이 127.0.0.1로 풀리는 경우)으로
#     P1 Private인 포트폴리오를 읽어 갈 수 있었다.
#   · 캐시를 지우고 수 분짜리 스캔을 돌리는 GET이 `<img src>` 한 줄로 실행됐다.
#
# 그래서 모든 요청이 아래 관문을 지난다.
#
#   1. Host가 허용 목록에 없으면 421 (리바인딩).
#   2. Origin이 있는데 우리 주소가 아니면 403. 쓰기 요청은 Origin이 없으면
#      Referer로 같은 검사를 한다.
#   3. /api/* 에 `Sec-Fetch-Site: cross-site|same-site`면 403 — 다른 사이트의
#      `<img>`·`<script>`가 무거운 GET을 돌리지 못하게 한다(브라우저가 붙이는 헤더).
#   4. 상태를 바꾸는 메서드(POST 등)는 `Content-Type: application/json`과
#      `X-Paper-CSRF` 토큰이 **둘 다** 있어야 한다.
#
# **토큰은 curl에도 요구한다(결정).** Origin이 없는 요청을 "브라우저가 아니니 안전"
# 하다고 통과시키면 헤더를 지울 수 있는 경로가 곧 우회로가 된다. 토큰은 프로세스가
# 뜰 때 한 번 만들어 `GET /` 응답의 `<meta name="paper-csrf">`에만 싣는다 — 다른
# 출처는 그 응답을 읽을 수 없다. 스크립트로 주문을 넣으려면 `GET /`에서 토큰을
# 읽어 헤더에 실으면 된다. 서버를 재시작하면 토큰이 바뀌므로 열려 있던 화면은
# 새로고침해야 한다(오류 문구가 그렇게 말한다).
_CSRF_HEADER = "x-paper-csrf"
_CSRF_TOKEN = secrets.token_urlsafe(32)
_CSRF_PLACEHOLDER = "__PAPER_CSRF_TOKEN__"
_STATE_CHANGING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_LOOPBACK_HOSTS = ("127.0.0.1", "localhost")


def _allowed_hosts_for(host: str = "127.0.0.1", port: int = PAPER_UI_PORT) -> frozenset[str]:
    """허용할 Host 헤더 값. 루프백 두 이름 + 실제로 묶은 주소, 포트 있는 꼴과 없는 꼴."""
    names = {*_LOOPBACK_HOSTS}
    bound = str(host or "").strip().lower()
    # 0.0.0.0·::는 "모든 주소"이지 이름이 아니다 — Host로 올 수 없으므로 넣지 않는다.
    if bound and bound not in {"0.0.0.0", "::"}:
        names.add(bound)
    return frozenset({*names, *(f"{name}:{int(port)}" for name in names)})


_ALLOWED_HOSTS = _allowed_hosts_for()


def _configure_allowed_hosts(host: str, port: int) -> None:
    """main()이 실제 --host/--port로 허용 목록을 다시 잡는다."""
    global _ALLOWED_HOSTS
    _ALLOWED_HOSTS = _allowed_hosts_for(host, port)


def _is_own_origin(value: str) -> bool:
    """`Origin`/`Referer` 값이 이 서버 주소인가. 못 읽으면 아니다(`null` 포함)."""
    try:
        parts = urlsplit(str(value).strip())
    except ValueError:
        return False
    return parts.scheme == "http" and parts.netloc.lower() in _ALLOWED_HOSTS


def _request_rejection(method: str, path: str, headers: dict[str, str]) -> tuple[int, str] | None:
    """요청을 거부해야 하면 (상태코드, 사유), 통과면 None. 순수 함수 — 테스트가 직접 부른다.

    `headers`의 키는 소문자다.
    """
    if headers.get("host", "").strip().lower() not in _ALLOWED_HOSTS:
        return 421, "허용되지 않은 Host입니다"
    origin = headers.get("origin")
    if origin is not None and not _is_own_origin(origin):
        return 403, "다른 출처(Origin)의 요청은 받지 않습니다"
    if path.startswith("/api/") and headers.get("sec-fetch-site", "").strip().lower() in {
        "cross-site",
        "same-site",
    }:
        return 403, "다른 사이트에서 온 요청은 받지 않습니다"
    if method.upper() not in _STATE_CHANGING_METHODS:
        return None
    # Referer는 **쓰기에서만** 본다. 읽기에서까지 보면 텔레그램 알림의
    # `http://localhost:8092` 링크를 눌러 들어오는 정상 접속이 막힌다.
    referer = headers.get("referer")
    if origin is None and referer is not None and not _is_own_origin(referer):
        return 403, "다른 출처(Referer)의 요청은 받지 않습니다"
    media_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media_type != "application/json":
        return 415, "Content-Type은 application/json이어야 합니다"
    if not hmac.compare_digest(headers.get(_CSRF_HEADER, "").encode(), _CSRF_TOKEN.encode()):
        return 403, "요청 토큰(X-Paper-CSRF)이 없거나 낡았습니다 — 페이지를 새로고침하세요"
    return None


class _RequestOriginGuard:
    """모든 HTTP 요청을 `_request_rejection`에 통과시키는 ASGI 미들웨어.

    `BaseHTTPMiddleware`를 쓰지 않는다 — 본문을 읽지 않고 헤더만 보면 되고,
    핸들러가 스레드풀에서 도는 동안 미들웨어가 응답 스트림을 붙들 이유가 없다.
    """

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.inner(scope, receive, send)
            return
        headers = {
            key.decode("latin-1").lower(): value.decode("latin-1")
            for key, value in scope.get("headers") or ()
        }
        rejection = _request_rejection(scope.get("method", ""), scope.get("path", ""), headers)
        if rejection is None:
            await self.inner(scope, receive, send)
            return
        status, reason = rejection
        log.warning("요청 거부 %s %s — %s (Host=%r, Origin=%r)", scope.get("method"),
                    scope.get("path"), reason, headers.get("host"), headers.get("origin"))
        response = JSONResponse({"ok": False, "error": reason}, status_code=status,
                                headers={"Cache-Control": "no-store"})
        await response(scope, receive, send)


app.add_middleware(_RequestOriginGuard)


# ─── 핸들러는 이벤트 루프를 붙들지 않는다 (2026-11-12) ──────────────────────
#
# 라우트 핸들러 27개가 전부 `async def`였는데 안에서는 동기 I/O(pykrx, sqlite,
# Private API HTTP, 60초 서브프로세스, 120초 Ollama)를 그대로 불렀다. 스캔 하나가
# 도는 동안 화면 전체와 `/api/health`가 멈췄고, ops_probe는 그것을 「8080 죽음」으로
# 기록했다.
#
# 규칙: **I/O를 하는 핸들러는 plain `def`다** — FastAPI가 스레드풀에서 돌린다.
# `async def`로 남기는 것은 아무것도 기다리지 않는 `/`와 `/api/health`뿐이다
# (tests/test_paper_ui.py가 AST로 이 목록을 고정한다). 본문이 필요한 POST는 아래
# 의존성이 루프에서 본문만 읽어 넘기고, 핸들러 자체는 스레드풀에서 돈다.
async def _json_body(request: Request) -> dict | None:
    """요청 본문을 JSON 객체로 읽는다. 못 읽거나 객체가 아니면 None."""
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 — 깨진 본문의 종류를 가리지 않는다
        return None
    return body if isinstance(body, dict) else None


def _invalid_json() -> JSONResponse:
    return JSONResponse({"error": "invalid json"}, status_code=400)


# ─── 입력 검증 (2026-11-12) ──────────────────────────────────────────────────
#
# 매수·매도·IPO 기록은 화면이 보낸 `name`·`price`를 그대로 DB에 넣었다. 그 값은
# 다시 화면(innerHTML)과 텔레그램 리포트로 나간다 — `<img onerror=…>` 같은 이름이
# 한 번 들어가면 볼 때마다 실행된다. `int("3.9")`는 조용히 3이 되고, JSON의
# `NaN`·`Infinity`는 `float()`를 그대로 통과해 장부를 망가뜨린다.
#
# **고쳐서 받지 않고 거부한다.** 꺾쇠만 지우고 저장하면 사람이 넣은 것과 다른 값이
# 조용히 남는다. 화면의 출력 이스케이프(`esc()`)와 겹치는 방어다 — 한쪽이 빠져도
# 다른 쪽이 막는다.
_TICKER_RE = TICKER_RE                            # KRX 단축코드(영문 혼용 코드 포함) — krx_ticker가 정한다
_DATE_RE = re.compile(r"\d{8}|\d{4}-\d{2}-\d{2}")
_MAX_NAME_LENGTH = 100
_MAX_NOTES_LENGTH = 1000
_MAX_QUANTITY = 2**31 - 1
_MAX_MONEY = 10**15
_MAX_FACTOR_KEYS = 40


class _BadInput(ValueError):
    """요청 본문이 받아들일 수 없는 값일 때. 메시지는 사용자에게 그대로 간다."""


def _clean_text(value, *, field: str, maximum: int, required: bool = False,
                allow_markup: bool = False) -> str | None:
    """앞뒤 공백을 뗀 문자열. 제어문자·(이름류는) 꺾쇠가 있으면 거부한다."""
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise _BadInput(f"{field}은(는) 비울 수 없습니다")
        return None
    if not isinstance(value, str):
        raise _BadInput(f"{field}은(는) 문자열이어야 합니다")
    text = value.strip()
    if len(text) > maximum:
        raise _BadInput(f"{field}이(가) 너무 깁니다(최대 {maximum}자)")
    # Cc=제어(줄바꿈·NUL), Cs=짝 없는 서러게이트, Cf=서식(방향 뒤집기 U+202E 등), Co=사용자 영역.
    # 메모(allow_markup)는 사람이 쓰는 글이라 이모지 결합자(Cf)와 부등호까지는 받는다 —
    # 화면에 나갈 때 esc()가 무해하게 만든다. 이름류에는 올 이유가 없으므로 거부한다.
    banned = {"Cc", "Cs"} if allow_markup else {"Cc", "Cs", "Cf", "Co"}
    for ch in text:
        if unicodedata.category(ch) in banned:
            raise _BadInput(f"{field}에 제어문자를 쓸 수 없습니다")
        if not allow_markup and ch in "<>":
            raise _BadInput(f"{field}에 꺾쇠(< >)를 쓸 수 없습니다")
    return text


def _clean_number(value, *, field: str, allow_zero: bool = False,
                  required: bool = True) -> float | None:
    """유한한 양수. bool·문자열·NaN·Infinity를 거부한다."""
    if value is None and not required:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _BadInput(f"{field}은(는) 숫자여야 합니다")
    number = float(value)
    if not math.isfinite(number):
        raise _BadInput(f"{field}은(는) 유한한 숫자여야 합니다")
    if number < 0 or (number == 0 and not allow_zero) or number > _MAX_MONEY:
        raise _BadInput(f"{field}이(가) 허용 범위를 벗어났습니다")
    return number


def _clean_quantity(value) -> int:
    """1 이상의 정수. 3.0은 3으로 받되(JS Number) 3.9는 거부한다 — 내림하지 않는다."""
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= _MAX_QUANTITY:
        raise _BadInput("수량은 1 이상의 정수여야 합니다")
    return value


def _clean_ticker(value) -> str:
    ticker = value.strip().upper() if isinstance(value, str) else ""
    if _TICKER_RE.fullmatch(ticker) is None:
        raise _BadInput("종목코드는 6자리(첫 자리 숫자, 나머지 숫자·영문 대문자)여야 합니다")
    return ticker


def _clean_slot(value):
    """슬롯은 이름(문자열)이나 id(양의 정수)로 온다."""
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return _clean_text(value, field="slot", maximum=50, required=True)


def _validated_order(body: dict, *, with_name: bool = True) -> dict:
    """매수·매도 본문 → 검증된 값. 받아들일 수 없으면 `_BadInput`.

    매도는 이름을 저장하지 않는다(`with_name=False`) — 폼에 남아 있던 이름 때문에
    보유 정리가 막히면 안 된다.
    """
    return {
        "slot": _clean_slot(body.get("slot")),
        "ticker": _clean_ticker(body.get("ticker")),
        "name": (_clean_text(body.get("name"), field="종목명", maximum=_MAX_NAME_LENGTH)
                 if with_name else None),
        "quantity": _clean_quantity(body.get("quantity")),
        "price": _clean_number(body.get("price"), field="단가"),
        "notes": _clean_text(body.get("notes"), field="메모", maximum=_MAX_NOTES_LENGTH,
                             allow_markup=True),
    }


def _clean_date(value, *, field: str) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str) or _DATE_RE.fullmatch(value.strip()) is None:
        raise _BadInput(f"{field}은(는) YYYYMMDD 형식이어야 합니다")
    return value.strip()


def _clean_factors(value) -> dict | None:
    """IPO factors — 한 겹짜리 {이름: 숫자|문자열|bool|null}만 받는다."""
    if value is None:
        return None
    if not isinstance(value, dict) or len(value) > _MAX_FACTOR_KEYS:
        raise _BadInput("factors는 객체여야 합니다")
    out: dict[str, object] = {}
    for key, item in value.items():
        name = _clean_text(key, field="factors 키", maximum=50, required=True)
        if item is None or isinstance(item, bool):
            out[name] = item
        elif isinstance(item, (int, float)):
            if not math.isfinite(float(item)):
                raise _BadInput(f"factors.{name}은(는) 유한한 숫자여야 합니다")
            out[name] = item
        else:
            out[name] = _clean_text(item, field=f"factors.{name}", maximum=200)
    return out


def _validated_ipo_subscription(body: dict) -> dict:
    subscribed = body.get("subscribed", True)
    if not isinstance(subscribed, bool):
        raise _BadInput("subscribed는 true/false여야 합니다")
    score = body.get("score")
    if score is not None and (isinstance(score, bool) or not isinstance(score, (int, float))
                              or not math.isfinite(float(score))):
        raise _BadInput("score는 유한한 숫자여야 합니다")
    return {
        "name": _clean_text(body.get("name"), field="종목명", maximum=_MAX_NAME_LENGTH,
                            required=True),
        "sub_start": _clean_date(body.get("sub_start"), field="sub_start"),
        "sub_end": _clean_date(body.get("sub_end"), field="sub_end"),
        "listing_date": _clean_date(body.get("listing_date"), field="listing_date"),
        "grade": _clean_text(body.get("grade"), field="등급", maximum=8),
        "score": score,
        "factors": _clean_factors(body.get("factors")),
        "subscribed": subscribed,
        "alloc_amount": _clean_number(body.get("alloc_amount"), field="배정 금액",
                                      allow_zero=True, required=False),
    }


def _bad_input(exc: _BadInput) -> JSONResponse:
    return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


def _private_client() -> PrivateDataClient:
    return PrivateDataClient()


def _paper_slot_id(slot: object) -> int:
    if _PAPER_WRITE_CLIENT is None:
        raise RuntimeError("Paper Private client is unavailable")
    value = str(slot or "").strip()
    slots = _PAPER_WRITE_CLIENT.list_paper_slots()
    match = next(
        (
            item
            for item in slots
            if str(item.get("id")) == value or str(item.get("name", "")) == value
        ),
        None,
    )
    if match is None:
        raise ValueError("Paper slot was not found")
    return int(match["id"])


def _execute_paper_ui_write(
    action: str,
    *,
    source_event_id: object,
    slot: object,
    ticker: str,
    quantity: int,
    price: float,
    name: str | None = None,
    notes: str | None = None,
) -> dict[str, object]:
    if _PAPER_WRITE_EXECUTOR is None:
        raise RuntimeError("Paper Private executor is unavailable")
    slot_id = _paper_slot_id(slot)
    event_id = str(source_event_id or "").strip()
    try:
        uuid.UUID(event_id)
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError("Paper order event ID is required") from exc
    identity = build_paper_trade_write_identity(
        caller="paper-ui",
        operation=f"paper.{action}",
        slot_id=slot_id,
        actor_id="local-paper-ui",
        source_event_id=event_id,
        item_key="single-order",
    )
    execution = _PAPER_WRITE_EXECUTOR.execute(
        caller="paper-ui",
        action=action,
        slot_id=slot_id,
        identity=identity,
        user_approved=True,
        policy_approved=False,
        ticker=ticker,
        name=name,
        quantity=quantity,
        price=price,
        notes=notes,
    )
    return {**execution.result, "replayed": execution.replayed}


# ─── Private 읽기: API 먼저, 실패하면 직접 DB — 그리고 **그 사실을 남긴다** ──
#
# 2026-11-12 — 「API 먼저 → 예외면 paper_db 직접」이 읽기 함수 여덟 개에 복사돼
# 있었고, 폴백은 예외 종류만 적힌 로그 한 줄로 끝났다. 그날 운영 로그에서
# performance 호출 90건 중 90건이 폴백이었다: 클라이언트의 필드 검증이 서버 응답과
# 어긋나 ValueError가 났는데, 화면은 멀쩡히 떴으므로 **Private 경계를 통째로
# 우회하는 상태가 아무에게도 보이지 않았다.** 이제 한 곳(`_private_first`)을 지나고,
# 폴백은 건수·마지막 사유·시각이 남아 `/api/health`의 `private_read_fallbacks`로 나간다.
_READ_STATS_LOCK = threading.Lock()
_READ_STATS: dict[str, dict[str, object]] = {}


def _note_private_read(reader: str, exc: Exception | None) -> None:
    with _READ_STATS_LOCK:
        stats = _READ_STATS.setdefault(
            reader, {"api_calls": 0, "fallbacks": 0, "last_reason": None, "last_at": None})
        stats["api_calls"] = int(stats["api_calls"]) + 1
        if exc is not None:
            stats["fallbacks"] = int(stats["fallbacks"]) + 1
            stats["last_reason"] = f"{type(exc).__name__}: {exc}"[:200]
            stats["last_at"] = datetime.now().isoformat(timespec="seconds")


def _read_fallback_summary() -> dict[str, object]:
    """폴백이 있었던 읽기만 추린 요약. 메모리 값만 읽는다(health가 부른다)."""
    with _READ_STATS_LOCK:
        readers = {name: dict(stats) for name, stats in _READ_STATS.items()
                   if stats["fallbacks"]}
    return {"total": sum(int(s["fallbacks"]) for s in readers.values()), "readers": readers}


def _private_first(reader: str, api_call, local_call):
    """Private API가 켜져 있으면 먼저 묻는다. 실패하면 직접 DB로 내려가되 기록한다.

    잡는 예외는 이전과 같다 — `PrivateAPIError`(연결·인증·서버 오류)와 클라이언트
    검증이 내는 `ValueError`.
    """
    if private_api_enabled():
        try:
            result = api_call(_private_client())
        except (PrivateAPIError, ValueError) as exc:
            _note_private_read(reader, exc)
            log.warning("Private API %s fallback: %s: %s", reader, type(exc).__name__,
                        str(exc)[:200])
        else:
            _note_private_read(reader, None)
            return result
    return local_call()


def _list_portfolios() -> list[dict]:
    return _private_first("portfolio", lambda c: c.list_paper_portfolios(), pdb.list_portfolios)


def _list_positions(slot=None) -> list[dict]:
    return _private_first("position", lambda c: c.list_paper_positions(slot=slot),
                          lambda: pdb.list_positions(slot=slot))


def _local_slots() -> list[dict]:
    out = []
    for slot in pdb.list_slots():
        summary = pdb.slot_summary(slot["id"]) or {}
        out.append(
            {
                **slot,
                "n_positions": summary.get("n_positions", 0),
                "n_trades": summary.get("n_trades", 0),
            }
        )
    return out


def _list_slots() -> list[dict]:
    return _private_first("slot", lambda c: c.list_paper_slots(), _local_slots)


def _list_trades(slot=None, *, limit: int = 100) -> list[dict]:
    # 주의: 클라이언트는 limit을 1000으로 제한한다. `limit=100000`으로 부르는 곳
    # (api_trades의 전체 이력)은 **매번** ValueError로 폴백한다 — 이제 health에 보인다.
    return _private_first("trade", lambda c: c.list_paper_trades(slot=slot, limit=limit),
                          lambda: pdb.list_trades(slot=slot, limit=limit))


def _list_ipo_records() -> list[dict]:
    return _private_first("IPO records", lambda c: c.list_paper_ipo_records(), pdb.ipo_list)


def _list_ipo_stats() -> list[dict]:
    return _private_first("IPO stats", lambda c: c.list_paper_ipo_stats(), pdb.ipo_stats)


def _get_performance() -> list[dict]:
    return _private_first("performance", lambda c: c.list_paper_performance(),
                          pdb.performance_stats)


def _local_myquant_tags() -> dict:
    import trade_analytics as ta

    # 성과 집계이므로 **품질 규칙을 적용한 표본**을 쓴다(2026-08-31). 원본을 쓰면
    # 가격 오류로 강제 청산된 건이 태그 성과에 섞인다 — 지금은 태그가 붙은 거래가
    # 없어 결과가 같지만, 태깅이 쌓이기 시작하면 조용히 오염된다.
    roundtrips, _ = ta.roundtrips_for_analysis(pdb.list_trades(limit=100000))
    return {
        "tags": ta.tag_performance(roundtrips),
        "text": ta.format_tag_performance(roundtrips),
    }


def _get_myquant_tags() -> dict:
    return _private_first("myquant-tags", lambda c: c.get_paper_myquant_tags(),
                          _local_myquant_tags)


# ─── IPO봇 API (v3.29) ────────────────────────────────────────────────────────


# 스캔 실행은 POST, 조회는 GET이다(2026-11-12). 이전에는 GET 한 번이 60초짜리
# 서브프로세스를 띄워서, 다른 사이트의 `<img src=".../api/ipo/scan">` 한 줄로도
# 돌릴 수 있었다. GET은 이 프로세스가 마지막으로 돌린 결과를 읽기만 한다.
_IPO_SCAN_LOCK = threading.Lock()
_IPO_SCAN_LAST: dict[str, object] = {"items": None, "scanned_at": None}


@app.get("/api/ipo/scan")
def api_ipo_scan_last():
    """마지막 스캔 결과(읽기 전용). 아직 돌린 적 없으면 items가 null이다."""
    return JSONResponse(dict(_IPO_SCAN_LAST))


@app.post("/api/ipo/scan")
def api_ipo_scan():
    """ipo_bot scan 실행 → JSON 반환."""
    import subprocess

    # 겹쳐 누르면 60초짜리 프로세스가 누른 만큼 뜬다 — 하나만 돌린다.
    if not _IPO_SCAN_LOCK.acquire(blocking=False):
        return JSONResponse({"error": "이미 스캔이 진행 중입니다"}, status_code=409)
    try:
        result = subprocess.run(
            [sys.executable, str(PROJECT / "scripts" / "ipo_bot.py"), "scan", "--json"],
            capture_output=True,
            text=True,
            timeout=60,
            cwd=str(PROJECT),
        )
        if result.returncode == 0 and result.stdout.strip():
            items = json.loads(result.stdout)
            if isinstance(items, list):
                _IPO_SCAN_LAST.update(
                    items=items, scanned_at=datetime.now().isoformat(timespec="seconds"))
            return JSONResponse(items)
        return JSONResponse(
            {"error": result.stderr[:500] or "scan 실패"}, status_code=500
        )
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)
    finally:
        _IPO_SCAN_LOCK.release()


@app.get("/api/ipo/records")
def api_ipo_records():
    return JSONResponse(_list_ipo_records())


@app.post("/api/ipo/subscribe")
def api_ipo_subscribe(body: dict | None = Depends(_json_body)):
    """페이퍼 청약 등록/토글."""
    if body is None:
        return _invalid_json()
    locked = _write_lock_response()
    if locked is not None:
        return locked
    # 종목명·주관사는 DART/KIND/38에서 긁어 온 값이 화면을 거쳐 되돌아온다 — 검증한다.
    try:
        record = _validated_ipo_subscription(body)
    except _BadInput as exc:
        return _bad_input(exc)
    return JSONResponse(pdb.ipo_upsert(**record))


@app.post("/api/ipo/close")
def api_ipo_close(body: dict | None = Depends(_json_body)):
    """상장 결과 입력 — listing_price 기록 + 수익률 계산."""
    if body is None:
        return _invalid_json()
    locked = _write_lock_response()
    if locked is not None:
        return locked
    # 여기서 name은 저장할 값이 아니라 **이미 있는 기록을 찾는 열쇠**다. 글자를 가리거나
    # 공백을 떼면 텔레그램 경로가 만든 기록(이름 검증 이전 것 포함)을 닫지 못한다 —
    # 문자열인지와 길이만 본다. 조회는 매개변수 바인딩이라 값이 SQL로 해석되지 않는다.
    name = body.get("name")
    if not isinstance(name, str) or not name or len(name) > 4 * _MAX_NAME_LENGTH:
        return _bad_input(_BadInput("종목명은 비울 수 없습니다"))
    try:
        listing_price = _clean_number(body.get("listing_price"), field="상장가")
    except _BadInput as exc:
        return _bad_input(exc)
    result = pdb.ipo_close(name=name, listing_price=listing_price)
    if result is None:
        return JSONResponse({"error": "종목을 찾을 수 없습니다"}, status_code=404)
    return JSONResponse(result)


@app.get("/api/ipo/stats")
def api_ipo_stats():
    return JSONResponse(_list_ipo_stats())


@app.get("/api/ipo/strategy")
def api_ipo_strategy():
    """v3.61: IPO 매도 전략 — `wiki/투자/IPO_매도전략.md`에서 읽는다.

    **기록된 수익률이 어느 기준인지 화면에서 보여야 한다.** 전략 A(상장 당일
    종가)와 B(당일 고가)는 같은 종목에서도 수치가 크게 달라진다. 기준을 안 밝히면
    나중에 서로 다른 기준의 수치가 한 표에 섞인다.
    """
    try:
        import ipo_settlement as ipos

        strategy = ipos.current_strategy()
        basis = ipos.strategy_basis(strategy)
        return JSONResponse({
            **basis,
            "source": str(ipos.WIKI_RELATIVE),
            "options": {k: v[0] for k, v in ipos.STRATEGY_BASIS.items()},
        })
    except Exception as e:
        log.exception("IPO 매도전략 조회 실패")
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/paper/portfolios")
def api_portfolios():
    return JSONResponse(_list_portfolios())


@app.get("/api/paper/slots")
def api_slots():
    return JSONResponse(_list_slots())


@app.get("/api/paper/positions")
def api_positions(slot: str | None = None):
    return JSONResponse(_list_positions(slot=slot))


@app.get("/api/paper/trades")
def api_trades(slot: str | None = None, limit: int = 100):
    """거래 내역 + 매도 행의 라운드트립 손익·품질 제외 사유(2026-10-27).

    매도 기록엔 종목명이 비어 있는 경우가 많아 매수 기록에서 채운다. 주석을 붙이다
    실패하면 원래 행을 그대로 돌려준다 — 거래 내역이 안 보이는 것보다 낫다.
    """
    trades = _list_trades(slot=slot, limit=limit)
    try:
        import paper_view as pv
        import trade_analytics as ta

        everything = _list_trades(limit=100000)
        kept, excluded = ta.roundtrips_for_analysis(everything)
        trades = pv.annotate_trades(trades, kept + excluded, excluded, pv.name_map(everything))
    except Exception:  # noqa: BLE001
        log.exception("거래 내역 주석 실패 — 원본으로 응답")
    return JSONResponse(trades)


def _load_bot_intraday_state() -> dict:
    """봇의 장중 상태(피크·직전 폴링가)를 읽기만 한다. 없으면 빈 값.

    `saved_at`은 파일이 마지막으로 쓰인 시각(epoch 초)이다. `px`에는 종목별 시각이
    없어서, 폴링가가 얼마나 묵었는지는 이 값으로만 알 수 있다 — 봇이 상태를 한 번에
    통째로 쓰므로 각 가격은 **적어도** 그만큼 묵었다.
    """
    try:
        path = PATHS.private_state_file("intraday_peaks.json")
        d = json.loads(path.read_text(encoding="utf-8"))
        saved_at = path.stat().st_mtime
        if "peaks" in d or "px" in d:
            return {"peaks": d.get("peaks") or {}, "px": d.get("px") or {},
                    "saved_at": saved_at}
        return {"peaks": d, "px": {}, "saved_at": saved_at}
    except Exception:  # noqa: BLE001
        return {"peaks": {}, "px": {}, "saved_at": None}


def _valuation() -> dict:
    """보유 포지션 시세 평가 + 슬롯별 현금·주식·합계(2026-10-27).

    시세는 네이버 실시간(봇과 같은 소스) → 실패하면 봇이 마지막으로 폴링한 가격 →
    그것도 없으면 장부가. 어느 쪽인지 행마다 `price_source`로 밝힌다.
    """
    from concurrent.futures import ThreadPoolExecutor

    import exit_rules
    import paper_view as pv

    slots = _list_slots()
    positions = [p for p in _list_positions()
                 if int(p.get("quantity") or 0) > 0 and float(p.get("avg_price") or 0) > 0]
    state = _load_bot_intraday_state()
    tickers = sorted({p["ticker"] for p in positions})
    with ThreadPoolExecutor(max_workers=8) as ex:
        live = dict(zip(tickers, ex.map(_naver_realtime_price, tickers)))
    rows = []
    for p in positions:
        price, source = live.get(p["ticker"]), "realtime"
        if not price:
            price, source = state["px"].get(p["ticker"]), "bot_poll"
        if not price:
            source = "book"
        peak = state["peaks"].get(exit_rules.peak_key(p["slot_id"], p["ticker"], p["avg_price"]))
        rows.append({**pv.position_view(p, float(price) if price else None, peak),
                     "price_source": source})
    seed = 0.0
    try:
        seed = float(_list_portfolios()[0]["seed_capital"]) * sum(
            float(s.get("allocation_pct") or 0) for s in slots)
    except Exception:  # noqa: BLE001
        log.warning("시드 자본 조회 실패", exc_info=True)
    # 2026-11-12 — 시세를 못 얻은 종목 수를 **합계 옆에** 내보낸다. 행에는 `*`가 붙지만
    # 「총 평가자산 / 시드 대비」에는 아무 표시가 없어서, 장부가(=손익 0)로 채운 합계가
    # 시세로 잰 합계처럼 읽혔다. 폴링가는 종목별 시각이 없어 상태 파일의 나이를 함께 준다.
    n_unpriced = sum(1 for r in rows if r["price_source"] == "book")
    n_bot_poll = sum(1 for r in rows if r["price_source"] == "bot_poll")
    saved_at = state.get("saved_at")
    return {"slots": pv.slot_equity(slots, rows), "positions": rows, "seed": round(seed),
            "win_rate": pv.win_rate(_get_performance()),
            "n_positions": len(rows), "n_unpriced": n_unpriced, "n_bot_poll": n_bot_poll,
            "bot_poll_age_min": (max(0, round((time.time() - float(saved_at)) / 60))
                                 if n_bot_poll and saved_at else None)}


@app.get("/api/paper/valuation")
def api_valuation():
    try:
        return JSONResponse(_valuation())
    except Exception as e:  # noqa: BLE001
        log.exception("평가 조회 실패")
        return JSONResponse({"error": str(e)}, status_code=500)


def _naver_realtime_price(ticker: str):
    """네이버 polling 실시간 현재가. 실패 시 None.

    telegram_bot과 같은 소스를 쓴다 — 매수 화면이 봇과 다른 가격을 보여주면
    사람이 어느 쪽을 믿어야 할지 알 수 없다.
    """
    import json as _json
    from urllib.request import Request, urlopen

    urls = (
        "https://polling.finance.naver.com/api/realtime/domestic/stock/{t}",
        "https://polling.finance.naver.com/api/realtime?query=SERVICE_ITEM:{t}",
    )
    for url in urls:
        try:
            import exit_rules
            req = Request(url.format(t=ticker), headers={"User-Agent": "Mozilla/5.0"})
            with urlopen(req, timeout=3) as r:
                price = exit_rules.parse_naver_price(_json.loads(r.read().decode("utf-8")))
            if price:
                return float(price)
        except Exception:  # noqa: BLE001
            continue
    return None


@app.get("/api/paper/quote/{ticker}")
def api_quote(ticker: str):
    """현재가 조회 — 네이버 실시간 우선, 실패 시 pykrx 최근 영업일 종가.

    v3.54: **어느 쪽인지 함께 돌려준다.** 이전에는 일봉 종가를 "현재가"라는 이름으로
    돌려주고 있었다. 그 값을 그대로 진입가로 기록하면 장중에 실제로는 살 수 없었던
    가격에 산 것이 된다 — 자동 매수에서 −678만원짜리 사고를 낸 것과 같은 형태다.
    수동 매수는 사람이 보고 정하므로 막지 않되, **무엇을 보고 있는지는 밝힌다.**
    """
    live = _naver_realtime_price(str(ticker).strip())
    if live:
        name = str(ticker)
        try:
            from pykrx import stock
            name = stock.get_market_ticker_name(str(ticker).strip())
        except Exception:  # noqa: BLE001
            pass
        return JSONResponse({"ticker": str(ticker), "name": name, "price": live,
                             "source": "realtime", "stale": False})
    try:
        from pykrx import stock
        from datetime import datetime, timedelta

        end = datetime.now()
        start = end - timedelta(days=10)
        df = stock.get_market_ohlcv(
            start.strftime("%Y%m%d"), end.strftime("%Y%m%d"), str(ticker).strip()
        )
        if df is None or len(df) == 0:
            return JSONResponse({"error": "데이터 없음"}, status_code=404)
        for col in ("종가", "Close", "close"):
            if col in df.columns:
                price = float(df[col].iloc[-1])
                # 종목명도 같이
                try:
                    name = stock.get_market_ticker_name(str(ticker).strip())
                except Exception:
                    name = str(ticker)
                return JSONResponse(
                    {
                        "ticker": str(ticker),
                        "name": name,
                        "price": price,
                        "source": "daily_close",
                        "stale": True,
                    }
                )
        return JSONResponse({"error": "종가 컬럼 없음"}, status_code=500)
    except Exception as e:
        log.warning(f"quote 실패 {ticker}: {e}")
        return JSONResponse({"error": str(e)}, status_code=410)


@app.get("/api/paper/chart-data/{ticker}")
def api_chart_data(ticker: str, days: int = 180):
    """v3.20: pykrx OHLCV → JSON. Plotly 캔들차트 데이터.

    응답: {ticker, name, dates, opens, highs, lows, closes, volumes}
    days 기본 180 (~6개월). 실패 시 410.
    """
    try:
        from pykrx import stock
        from datetime import datetime, timedelta

        end = datetime.now()
        start = end - timedelta(days=int(days * 1.6) + 14)  # 비영업일 여유
        df = stock.get_market_ohlcv(
            start.strftime("%Y%m%d"), end.strftime("%Y%m%d"), str(ticker).strip()
        )
        if df is None or len(df) == 0:
            return JSONResponse({"error": "데이터 없음"}, status_code=404)

        # 컬럼 — 한글/영어 모두 지원
        col_map = {}
        for src_col, dst_col in [
            ("시가", "open"),
            ("고가", "high"),
            ("저가", "low"),
            ("종가", "close"),
            ("거래량", "volume"),
            ("Open", "open"),
            ("High", "high"),
            ("Low", "low"),
            ("Close", "close"),
            ("Volume", "volume"),
        ]:
            if src_col in df.columns and dst_col not in col_map:
                col_map[dst_col] = src_col
        if not all(k in col_map for k in ("open", "high", "low", "close")):
            return JSONResponse(
                {"error": f"OHLC 컬럼 없음 — {list(df.columns)}"},
                status_code=500,
            )

        # 최근 days 개로 잘라내기
        df = df.tail(int(days))

        try:
            name = stock.get_market_ticker_name(str(ticker).strip())
        except Exception:
            name = str(ticker)

        return JSONResponse(
            {
                "ticker": str(ticker),
                "name": name,
                "dates": [d.strftime("%Y-%m-%d") for d in df.index],
                "opens": [float(x) for x in df[col_map["open"]]],
                "highs": [float(x) for x in df[col_map["high"]]],
                "lows": [float(x) for x in df[col_map["low"]]],
                "closes": [float(x) for x in df[col_map["close"]]],
                "volumes": (
                    [float(x) for x in df[col_map["volume"]]]
                    if "volume" in col_map
                    else []
                ),
                "n": len(df),
            }
        )
    except Exception as e:
        log.warning(f"chart-data 실패 {ticker}: {e}")
        return JSONResponse({"error": str(e)}, status_code=410)


def _slot_hard_stop_reason(slot) -> str | None:
    """슬롯 일일 손실 한도로 매수가 막혀 있으면 사유, 아니면 None.

    모듈·상태 파일이 없으면 None(허용)을 돌려준다. 한도를 '판정하지 못한 것'과
    '한도에 걸린 것'은 다르며, 전자로 매수를 막으면 원인 모를 차단이 된다.
    """
    try:
        import slot_hard_stop
        return slot_hard_stop.guard_buy(str(slot))
    except Exception as exc:  # noqa: BLE001
        log.warning("일일 한도 확인 실패(매수 허용): %s", exc)
        return None


@app.post("/api/paper/buy")
def api_buy(body: dict | None = Depends(_json_body)):
    if body is None:
        return _invalid_json()
    locked = _write_lock_response()
    if locked is not None:
        return locked

    slot = body.get("slot")
    ticker = str(body.get("ticker") or "").strip()
    name = body.get("name")
    quantity = body.get("quantity")
    price = body.get("price")
    notes = body.get("notes")
    source_event_id = body.get("source_event_id")

    if not slot or not ticker or quantity is None or price is None:
        return JSONResponse(
            {"error": "필수 인자: slot, ticker, quantity, price"},
            status_code=400,
        )
    try:
        order = _validated_order(body)
    except _BadInput as exc:
        return _bad_input(exc)
    slot, ticker, name = order["slot"], order["ticker"], order["name"]
    quantity, price, notes = order["quantity"], order["price"], order["notes"]

    # v3.48 — 슬롯 일일 손실 한도. 막힌 슬롯은 신규 매수만 거부하고
    # 보유 종목의 손절·트레일링은 건드리지 않는다(매도는 항상 허용).
    blocked = _slot_hard_stop_reason(slot)
    if blocked:
        return JSONResponse({"error": blocked}, status_code=409)

    try:
        if _PAPER_WRITE_EXECUTOR is None:
            out = pdb.record_buy(
                slot=slot,
                ticker=ticker,
                name=name,
                quantity=int(quantity),
                price=float(price),
                notes=notes,
            )
        else:
            out = _execute_paper_ui_write(
                "buy",
                source_event_id=source_event_id,
                slot=slot,
                ticker=ticker,
                name=name,
                quantity=int(quantity),
                price=float(price),
                notes=notes,
            )
        return JSONResponse({"ok": True, **out})
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    except Exception as e:
        log.exception("buy 실패")
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


@app.post("/api/paper/sell")
def api_sell(body: dict | None = Depends(_json_body)):
    if body is None:
        return _invalid_json()
    locked = _write_lock_response()
    if locked is not None:
        return locked

    slot = body.get("slot")
    ticker = str(body.get("ticker") or "").strip()
    quantity = body.get("quantity")
    price = body.get("price")
    notes = body.get("notes")
    source_event_id = body.get("source_event_id")

    if not slot or not ticker or quantity is None or price is None:
        return JSONResponse(
            {"error": "필수 인자: slot, ticker, quantity, price"},
            status_code=400,
        )
    try:
        order = _validated_order(body, with_name=False)
    except _BadInput as exc:
        return _bad_input(exc)
    slot, ticker = order["slot"], order["ticker"]
    quantity, price, notes = order["quantity"], order["price"], order["notes"]

    try:
        if _PAPER_WRITE_EXECUTOR is None:
            out = pdb.record_sell(
                slot=slot,
                ticker=ticker,
                quantity=int(quantity),
                price=float(price),
                notes=notes,
            )
        else:
            out = _execute_paper_ui_write(
                "sell",
                source_event_id=source_event_id,
                slot=slot,
                ticker=ticker,
                quantity=int(quantity),
                price=float(price),
                notes=notes,
            )
        return JSONResponse({"ok": True, **out})
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    except Exception as e:
        log.exception("sell 실패")
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


@app.get("/api/paper/quant-snapshot")
def api_quant_snapshot(months: int = 24):
    """v3.23: 콴텍봇 거시 국면 스냅샷 (LLM 무호출, 결정론).

    응답: {phase_kr, phase_us, cli_kr_level, ..., consensus_phase, confidence,
           needs_recheck, summary_text}
    """
    try:
        import quant_bot as qb

        if months < 18:
            months = 18
        elif months > 60:
            months = 60
        snap = qb.snapshot(months=months)
        return JSONResponse(
            {
                "phase_kr": snap.phase_kr,
                "phase_us": snap.phase_us,
                "cli_kr_level": snap.cli_kr_level,
                "cli_kr_momentum": snap.cli_kr_momentum,
                "cli_us_level": snap.cli_us_level,
                "cli_us_momentum": snap.cli_us_momentum,
                "bsi_trend": snap.bsi_trend,
                "consensus_phase": snap.consensus_phase,
                "confidence": snap.confidence,
                "needs_recheck": snap.needs_recheck,
                "summary_text": qb.format_snapshot(snap),
                # **국면은 미검증이다(2026-09-02).** 화면이 판정만 보여주면
                # 사람은 검증된 것으로 읽는다 — 근거를 같이 내보낸다.
                "validation": qb.validation_note(),
                "months": months,
            }
        )
    except Exception as e:
        log.exception("quant-snapshot 실패")
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/paper/quant-recommend")
def api_quant_recommend(
    top_n: int | None = None,
    market: str = "KOSPI200",
    phase_override: str | None = None,
    months: int = 24,
):
    """v3.23: 콴텍봇 phase별 Top N 종목 추천. 결정론 z-score 가중합.

    응답: {phase, confidence, weights, recommendations: [...], snapshot: {...}}
    """
    try:
        import quant_bot as qb

        if months < 18:
            months = 18
        elif months > 60:
            months = 60
        snap = qb.snapshot(months=months)
        phase = phase_override if phase_override in qb.PHASES else snap.consensus_phase
        if not phase:
            return JSONResponse(
                {
                    "phase": None,
                    "confidence": snap.confidence,
                    "needs_recheck": snap.needs_recheck,
                    "weights": None,
                    "recommendations": [],
                    "error": "거시 국면 미확정 — ECOS/FRED 키 또는 네트워크 점검",
                    "snapshot": {
                        "phase_kr": snap.phase_kr,
                        "phase_us": snap.phase_us,
                        "summary_text": qb.format_snapshot(snap),
                    },
                }
            )
        weights_all = qb.parse_phase_weights_from_wiki()
        recs = qb.recommend_top_n(
            phase=phase,
            market=market,
            top_n=top_n,
            weights=weights_all,
        )
        return JSONResponse(
            {
                "phase": phase,
                "confidence": snap.confidence,
                "needs_recheck": snap.needs_recheck,
                "weights": weights_all.get(phase),
                "recommendations": [
                    {
                        "ticker": r.ticker,
                        "name": r.name,
                        "composite_score": r.composite_score,
                        "current_price": r.current_price,
                        "z_factors": r.z_factors,
                        "raw_factors": r.raw_factors,
                    }
                    for r in recs
                ],
                "snapshot": {
                    "phase_kr": snap.phase_kr,
                    "phase_us": snap.phase_us,
                    "summary_text": qb.format_snapshot(snap),
                },
                "market": market,
                "phase_override": phase_override,
            }
        )
    except Exception as e:
        log.exception("quant-recommend 실패")
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/paper/kium-scan")
def api_kium_scan(
    top_n: int = 10, market: str = "KOSPI200", with_crash_signals: bool = True
):
    """v3.19: 키움봇 모멘텀 스캔 + 크래시 감지를 paper_ui에서 직접 호출.

    응답: {"results": [...], "crash_signals": {...}, "weight": {...}}
    또는 raw 텍스트 출력의 구조화 버전 (UI가 표·경고·비중 분리 렌더링).
    """
    try:
        from kium_bot import (
            scan_universe,
            fetch_kospi_close,
            fetch_vkospi_latest,
            detect_crash_signals,
            compute_weight_recommendation,
        )

        results = scan_universe(market=market, top_n=int(top_n))
        crash = None
        weight = None
        if with_crash_signals:
            try:
                kospi_close = fetch_kospi_close()
                crash = detect_crash_signals(
                    kospi_close=kospi_close, top_results=results
                )
                vkospi_v = fetch_vkospi_latest()
                weight = compute_weight_recommendation(
                    vkospi=vkospi_v, kospi_close=kospi_close
                )
            except Exception as e:
                log.warning(f"crash_signals 계산 실패 — 결과만: {e}")
        return JSONResponse(
            {
                "results": results,
                "crash_signals": crash,
                "weight": weight,
                "market": market,
                "top_n": top_n,
            }
        )
    except Exception as e:
        log.exception("kium-scan 실패")
        return JSONResponse({"error": str(e)}, status_code=500)


# ─── 나만의 퀀트 (v3.47) ─────────────────────────────


# 스캔 실행은 POST, 조회는 GET이다(2026-11-12). 이전에는
# `GET /api/paper/myquant-scan?refresh=true`가 당일 캐시를 지우고 수 분짜리 스캔을
# 돌렸다 — 주소 한 줄(`<img src>`)로 실행되는 부작용이었다. GET은 당일 캐시 파일을
# 읽기만 하고, 캐시가 없어도 스캔을 시작하지 않는다.
_MYQUANT_SCAN_LOCK = threading.Lock()


def _myquant_cache_path() -> Path:
    """entry_backtest.scan_current가 쓰는 당일 캐시와 같은 경로."""
    return PATHS.private_state_dir / f"myquant_scan_{datetime.now().strftime('%Y%m%d')}.json"


@app.get("/api/paper/myquant-scan")
def api_myquant_scan_cached():
    """당일 스캔 캐시(읽기 전용). 없으면 items가 null이고 `cached`가 false다."""
    try:
        import entry_backtest as eb

        try:
            items = json.loads(_myquant_cache_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            items = None
        return JSONResponse(
            {
                "items": items,
                "cached": items is not None,
                "slot": MYQUANT_SLOT,
                "conditions": list(eb.SCAN_CONDITIONS),
            }
        )
    except Exception as e:
        log.exception("myquant-scan 캐시 조회 실패")
        return JSONResponse({"error": str(e)}, status_code=500)


@app.post("/api/paper/myquant-scan")
def api_myquant_scan(market: str = "1028", refresh: bool = False):
    """entry_backtest 진입 조건으로 현재 유니버스 스캔(당일 캐시, 수 분 소요 가능).

    응답: {"items": [{ticker,name,price,matched,features}], "slot": "마이퀀트"}
    """
    # 스캔 둘이 같은 캐시 파일을 동시에 쓰지 않게 한다. 기다리게 하지 않고 바로 알린다.
    if not _MYQUANT_SCAN_LOCK.acquire(blocking=False):
        return JSONResponse({"error": "이미 스캔이 진행 중입니다"}, status_code=409)
    try:
        import entry_backtest as eb

        if refresh:
            _myquant_cache_path().unlink(missing_ok=True)
        items = eb.scan_current(market_code=market)
        return JSONResponse(
            {
                "items": items,
                "slot": MYQUANT_SLOT,
                "conditions": list(eb.SCAN_CONDITIONS),
            }
        )
    except Exception as e:
        log.exception("myquant-scan 실패")
        return JSONResponse({"error": str(e)}, status_code=500)
    finally:
        _MYQUANT_SCAN_LOCK.release()


@app.get("/api/paper/myquant-tags")
def api_myquant_tags():
    """마이퀀트 태그별 실현 성과 (buy notes의 MQ[...] 기준)."""
    try:
        return JSONResponse(_get_myquant_tags())
    except Exception as e:
        log.exception("myquant-tags 실패")
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/performance")
def api_performance():
    """v3.31: 슬롯별 실현 성과 통계 (승률·수익률·MDD·샤프)."""
    try:
        return JSONResponse(_get_performance())
    except Exception as e:
        log.exception("performance 조회 실패")
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/signal/accuracy")
def api_signal_accuracy(horizon: int = 5):
    """v3.48: 기술적 신호 적중률(탭 B). 저장된 결과만 집계한다.

    가격 조회·결과 채우기는 `signal_review.py`(매일 스케줄)가 소유한다.
    UI 요청이 외부 API를 때리면 화면이 느려지고 장중에 값이 흔들린다.
    """
    try:
        import signal_review as sv
        outcomes = sv.load_outcomes()
        summary = sv.summarize(outcomes.values(), horizon=int(horizon))
        # **지평별로 고른다 — summarize와 같은 규칙.** 리뷰(2026-09-02)에서
        # 카드는 125건인데 표는 「평가된 신호 없음」·상태줄은 「평가 0건」이었다.
        # 같은 응답 안에서 세 숫자가 서로 다른 규칙을 쓰고 있었다.
        key = f"ret_{int(horizon)}d"
        # 홀딩유지는 채점 대상이 아니다(2026-09-16) — 건수도 summary.hold로만 나간다.
        scored = [o for o in outcomes.values() if sv.is_scored(o)]
        pending = sum(1 for o in scored if o.get(key) is None)
        recent = sorted(
            (o for o in scored if o.get(key) is not None),
            key=lambda o: str(o.get("at") or ""), reverse=True,
        )[:30]
        return JSONResponse({"summary": summary, "pending": pending,
                             "evaluated": len(scored) - pending, "recent": recent})
    except Exception as e:
        log.exception("신호 적중률 조회 실패")
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/strategy/compare")
def api_strategy_compare():
    """v3.49: 전략별 성과 비교(탭 A). 완결 라운드트립을 축별로 집계한다.

    진입 전략 태그 커버리지도 함께 돌려준다 — 커버리지가 0이면
    "전략별 비교"라는 말 자체가 성립하지 않으므로 화면이 그 사실을 먼저 말해야 한다.
    """
    try:
        import strategy_compare as sc
        kept, excluded = sc.load_roundtrips_with_exclusions()
        return JSONResponse(sc.overview(kept, excluded=excluded))
    except Exception as e:
        log.exception("전략 비교 조회 실패")
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/benchmark")
def api_benchmark(rf: float = 0.0):
    """v3.52: 일간 자산곡선 · 코스피 대비 비교(탭 E).

    완결 거래 순서가 아니라 **달력 위의 하루**를 단위로 자산을 센다. 그래야
    보유 중 평가손실이 MDD에 잡히고, √252 연환산이 의미를 가진다.
    """
    try:
        import equity_curve as ec
        ev = ec.report(rf_annual=float(rf))
        ev["verdict"] = ec.verdict(ev)
        return JSONResponse(ev)
    except Exception as e:
        log.exception("벤치마크 비교 조회 실패")
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/ops")
def api_ops():
    """운영 상태(v3.67). **최신 기록을 읽을 뿐 다시 재지 않는다.**

    재는 것은 `ops_probe.py`(launchd 15분)다. 화면이 열릴 때마다 lsof·health를
    돌리면 열 때마다 다른 답이 나오고, 언제 잰 것인지가 사라진다. 여기서는
    「언제 쟀고 그때 무엇이 깨져 있었나」만 보인다.
    """
    try:
        import ops_probe as op
        path = op.latest_path()
        if not path.exists():
            return JSONResponse({"record": None,
                                 "how": "scripts/agent_services.sh install-ops-probe",
                                 "note": "아직 한 번도 재지 않았습니다"})
        record = json.loads(path.read_text(encoding="utf-8"))
        return JSONResponse({"record": record, "failing": record.get("failing", []),
                             "how": "scripts/ops_probe.py --dry"})
    except Exception as e:
        log.exception("ops 조회 실패")
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/paper/phase-validation")
def api_phase_validation():
    """탭 C — 국면 판정이 검증됐는가. **원장을 읽을 뿐 다시 재지 않는다.**

    측정은 `phase_factor_eval.py --family --record`가 한다(수 분 걸린다).
    화면이 매번 재면 열 때마다 숫자가 흔들리고, 언제 잰 것인지도 사라진다.
    """
    try:
        import phase_factor_eval as pfe

        ledger = PATHS.private_state_file(pfe.VALIDATION_FILE)
        record = pfe.latest_validation(ledger)
        return JSONResponse({
            "record": record,
            "line": pfe.validation_line(record),
            "measured_at": (record or {}).get("at"),
            "how": "scripts/phase_factor_eval.py --family --record",
        })
    except Exception as e:
        log.exception("phase-validation 실패")
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/failure-analysis")
def api_failure_analysis(llm: int = 0):
    """v3.58: 실패 원인 분석(탭 D).

    **원인을 지목해 주지 않는다.** 축별로 갈라 본 뒤, 각 칸이 라벨을 무작위로
    섞었을 때와 구분되는지를 함께 낸다. 63건짜리 표본에서는 무작위로 갈라도
    그럴듯한 차이가 나오기 때문이다(2026-08-29 실측: 무작위 4분할의 '최고 그룹'
    승률 중앙값 50.0%).

    LLM 총평은 기본으로 끄고(`llm=1`) 켠다 — 로컬 모델 호출이 수십 초 걸리고,
    총평이 없어도 수치는 그대로 나와야 한다.
    """
    try:
        import failure_analysis as fa
        import trade_analytics as ta

        trades = pdb.list_trades(limit=100000)
        rts, dropped = ta.roundtrips_for_analysis(trades)
        phase_map = ta.merged_phase_map()
        result = fa.findings(
            rts, trades,
            axes={
                "섹터": ("cross", ta.sector_label),
                "슬롯": ("cross", lambda r: r.get("slot") or "?"),
                "보유기간": ("outcome", _hold_bucket),
                "국면": ("time", lambda r: ta.phase_label(r, phase_map)),
                "청산사유": ("tauto", lambda r: r.get("reason") or "?"),
            },
            stop_fn=ta.stop_loss_diagnosis,
            whipsaw_fn=ta.whipsaw,
            concentration_fn=ta.loss_concentration,
            slippage_fn=ta.slippage_comparison)
        result["excluded"] = len(dropped)
        result["text"] = fa.format_findings(result)
        result["narrative"] = ""
        if llm and rts:
            # 실패해도 수치는 유지한다 — 총평은 부가물이지 본체가 아니다.
            result["narrative"] = ta.llm_summary(rts, None, trades,
                                                 n_excluded=len(dropped))
        return JSONResponse(result)
    except Exception as e:
        log.exception("실패 원인 분석 조회 실패")
        return JSONResponse({"error": str(e)}, status_code=500)


def _hold_bucket(r: dict) -> str:
    """보유기간 구간. 못 읽은 값을 0일로 넣지 않는다."""
    d = r.get("hold_days")
    if d is None:
        return "미상"
    if d <= 1:
        return "1일 이하"
    if d <= 5:
        return "2~5일"
    if d <= 20:
        return "6~20일"
    return "21일 이상"


# ─── HTML 페이지 ────────────────────────────────────


# 2026-11-12 — 화면은 `paper_ui_static/`의 세 파일이다(index.html · app.css · app.js).
# 이전에는 2,300줄짜리 파이썬 문자열 `HTML_PAGE` 하나였다: JS에 문법 검사도 편집기
# 지원도 닿지 않았고, 화면 한 줄을 고치면 서버 코드의 diff에 섞였다.
#
# **세 파일은 처음 쓸 때 한 번에 읽어 프로세스가 사는 동안 그대로 쓴다.** 이 트리는
# 서비스가 떠 있는 채로 고쳐진다 — 파이썬은 재시작 전까지 옛 코드인데 화면만 요청마다
# 새 파일을 읽으면, 새 화면이 옛 서버에 없는 API를 부르는 조합이 생긴다. 화면과 서버는
# 같은 시점의 것이어야 한다. 고친 화면을 보려면 서비스를 재시작한다.
STATIC_DIR = Path(__file__).resolve().parent / "paper_ui_static"
_STATIC_MEDIA_TYPES = {
    "index.html": "text/html; charset=utf-8",
    "app.css": "text/css; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
}
_STATIC_LOCK = threading.Lock()
_STATIC_BUNDLE: dict[str, str] | None = None

# 브라우저가 화면·스크립트를 캐시에 두면 재시작 뒤에도 옛 app.js가 새 서버에 붙는다.
_NO_STORE = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}


def _static_bundle() -> dict[str, str]:
    """화면 세 파일의 내용. 한 번 읽은 뒤에는 메모리에서 준다."""
    global _STATIC_BUNDLE
    if _STATIC_BUNDLE is None:
        with _STATIC_LOCK:
            if _STATIC_BUNDLE is None:
                _STATIC_BUNDLE = {
                    name: (STATIC_DIR / name).read_text(encoding="utf-8")
                    for name in _STATIC_MEDIA_TYPES
                }
    return _STATIC_BUNDLE


@app.get("/", response_class=HTMLResponse)
async def index():
    # 토큰은 이 응답에만 실린다. 캐시에 남으면 재시작 뒤 낡은 토큰이 되살아난다.
    page = _static_bundle()["index.html"].replace(_CSRF_PLACEHOLDER, _CSRF_TOKEN)
    return HTMLResponse(page, headers=_NO_STORE)


@app.get("/static/{name}")
async def static_file(name: str):
    """app.css · app.js만 준다. 경로를 조립하지 않는다 — 이름이 목록에 없으면 404다."""
    if name == "index.html" or name not in _STATIC_MEDIA_TYPES:
        return JSONResponse({"error": "not found"}, status_code=404, headers=_NO_STORE)
    return Response(_static_bundle()[name], media_type=_STATIC_MEDIA_TYPES[name],
                    headers=_NO_STORE)


def _write_mode() -> str:
    if _WRITE_LOCK_REASON is not None:
        return "locked"
    return "private-api" if _PAPER_WRITE_EXECUTOR is not None else "direct"


@app.get("/api/health")
async def health():
    # 메모리에 있는 값만 읽는다 — 이 핸들러는 무엇도 기다리지 않는다.
    return {"ok": True, "service": "paper_ui", "version": "v3.35",
            "writes": _write_mode(), "write_lock_reason": _WRITE_LOCK_REASON,
            "private_read_fallbacks": _read_fallback_summary()}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=PAPER_UI_PORT)
    args = parser.parse_args()

    # 로깅을 먼저 잡는다 — 잠금 사유가 형식 없는 stderr 한 줄로 묻히지 않게.
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(message)s")
    _configure_allowed_hosts(args.host, args.port)
    _static_bundle()  # 화면 파일이 없으면 첫 요청이 아니라 여기서 바로 드러난다
    _start_paper_write_runtime()
    _seed_if_this_process_writes()

    log.info(f"📑 Paper Trading UI: http://{args.host}:{args.port}")
    log.info("   쓰기: %s", _write_mode())
    log.info(f"   DB: {pdb.DEFAULT_DB_PATH}")
    log.info(f"   Seed: {pdb.DEFAULT_SEED_KRW:,}원, Fee: {pdb.DEFAULT_FEE_BPS}bp")

    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
