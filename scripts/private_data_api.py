#!/usr/bin/env python3
"""Authenticated loopback-only skeleton for the Private Data API.

This process exposes only explicitly implemented Private domains.  Write
domains remain default-disabled and require explicit writer injection plus a
validated common activation permit.
It keeps its port, token, router, and storage implementation separate from the
Shareable API.  Only allowlisted paper reads are present; generic file/SQL and
all writes remain absent.
"""

from __future__ import annotations

import argparse
import hmac
import ipaddress
import json
import logging
import os
import uuid
from collections.abc import Mapping

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import JSONResponse

from private_paper_write_contract import (
    normalize_paper_slot_id,
    validate_paper_trade_write_intent,
)
from private_schedule_write_contract import (
    normalize_schedule_chat_id,
    validate_schedule_write_intent,
)
from private_write_contract import (
    MAX_PAYLOAD_BYTES,
    WriteContractError,
    validate_write_intent,
)
from private_write_readiness import (
    backup_freshness_status,
    require_private_write_activation_permit,
)
from private_read_store import (
    PrivateReadStoreError,
    get_paper_myquant_tags,
    get_paper_performance,
    list_paper_ipo_records,
    list_paper_ipo_stats,
    list_paper_portfolios,
    list_paper_positions,
    list_paper_slots,
    list_paper_trades,
    list_schedule_events,
    list_watchlist_items,
    normalize_chat_id,
)
from service_ports import PAPER_UI_PORT, SHAREABLE_API_PORT
from storage_paths import PATHS

# 이 서비스에는 로그가 없었다(access log는 토큰이 섞일 수 있어 끈다). 그래서 저장소
# 오류가 503이 될 때 서버 쪽에 한 줄도 남지 않았고, 소비자는 예외 클래스 이름만
# 적은 뒤 조용히 SQLite를 직접 읽었다 — 경계 우회가 흔적 없는 정상 동작이 됐다.
# 요청 본문·토큰·행 내용은 남기지 않는다. 경로와 원인 예외만 남긴다.
log = logging.getLogger("private_data_api")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8091
API_VERSION = "v1"
TOKEN_ENV = "AI_AGENT_PRIVATE_API_TOKEN"
# 8091이 다른 서비스 포트에 뜨지 않게 막는다. 8082는 Tapnow, 11434는 Ollama.
RESERVED_SERVICE_PORTS = {PAPER_UI_PORT, 8082, SHAREABLE_API_PORT, 11434}
MAX_WRITE_REQUEST_BYTES = MAX_PAYLOAD_BYTES + 4_096


def validate_bind_host(host: str) -> str:
    value = str(host or "").strip()
    if value == "localhost":
        return value
    try:
        if ipaddress.ip_address(value).is_loopback:
            return value
    except ValueError:
        pass
    raise ValueError("Private Data API는 loopback 주소에만 바인딩할 수 있습니다.")


def validate_private_token(token: str) -> str:
    value = str(token or "")
    if len(value) < 32:
        raise ValueError("Private API token은 32자 이상이어야 합니다.")
    if any(character.isspace() for character in value):
        raise ValueError("Private API token에는 공백을 넣을 수 없습니다.")
    if value.lower() in {"change-me", "changeme", "example", "test-token"}:
        raise ValueError("Private API token placeholder는 사용할 수 없습니다.")
    return value


def validate_private_port(port: int) -> int:
    value = int(port)
    if not 1 <= value <= 65535:
        raise ValueError("port는 1~65535 범위여야 합니다.")
    if value in RESERVED_SERVICE_PORTS:
        raise ValueError(
            "Private Data API는 기존 서비스와 다른 포트를 사용해야 합니다."
        )
    return value


def resolve_private_token(environ: Mapping[str, str] | None = None) -> str:
    source = os.environ if environ is None else environ
    token = validate_private_token(source.get(TOKEN_ENV, ""))
    telegram_token = str(source.get("TELEGRAM_BOT_TOKEN", ""))
    if telegram_token and hmac.compare_digest(token, telegram_token):
        raise ValueError("Private API token은 Telegram token과 분리해야 합니다.")
    return token


def _duplicate_safe_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate JSON field")
        value[key] = item
    return value


async def _write_json(request: Request) -> dict[str, object]:
    content_type = request.headers.get("Content-Type", "").split(";", 1)[0].lower()
    if content_type != "application/json":
        raise HTTPException(status_code=415, detail="application/json is required")
    content_length = request.headers.get("Content-Length")
    if content_length:
        try:
            length = int(content_length)
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail="Invalid Content-Length"
            ) from exc
        if length < 0:
            raise HTTPException(status_code=400, detail="Invalid Content-Length")
        if length > MAX_WRITE_REQUEST_BYTES:
            raise HTTPException(
                status_code=413, detail="Private write request is too large"
            )
    chunks = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_WRITE_REQUEST_BYTES:
            raise HTTPException(
                status_code=413, detail="Private write request is too large"
            )
        chunks.append(chunk)
    raw = b"".join(chunks)
    try:
        payload = json.loads(
            raw.decode("utf-8"), object_pairs_hook=_duplicate_safe_object
        )
    except (UnicodeDecodeError, ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON body") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object")
    return payload


def _write_error(exc: WriteContractError) -> HTTPException:
    if exc.code == "payload_too_large":
        status_code = 413
    elif exc.code in {
        "invalid_ticker",
        "invalid_name",
        "invalid_paper_payload",
        "invalid_paper_slot",
        "invalid_paper_ticker",
        "invalid_paper_quantity",
        "invalid_paper_money",
        "invalid_schedule_title",
        "invalid_schedule_time",
        "invalid_schedule_payload",
        "invalid_schedule_pre_notify",
        "invalid_schedule_rrule",
        "invalid_schedule_event",
    }:
        status_code = 422
    elif exc.code in {"approval_not_found", "paper_slot_not_found"}:
        status_code = 404
    elif exc.code in {
        "idempotency_conflict",
        "identifier_conflict",
        "scope_conflict",
        "version_conflict",
        "approval_required",
        "approval_terminal",
        "paper_insufficient_capital",
        "paper_position_not_found",
        "paper_quantity_exceeds_position",
        "paper_negative_proceeds",
    }:
        status_code = 409
    elif exc.code == "writes_disabled":
        status_code = 503
    else:
        status_code = 400
    return HTTPException(
        status_code=status_code,
        detail={"code": exc.code, "message": str(exc)},
    )


def _record_response(record) -> dict[str, object]:
    return {
        "request_id": record.request_id,
        "approval_id": record.approval_id,
        "operation": record.operation,
        "state": record.state,
        "expected_version": record.expected_version,
        "resource_version": record.resource_version,
        "result": record.result,
        "replayed": record.replayed,
    }


def _preflight_response(record) -> dict[str, object]:
    return {
        "exists": record.exists,
        "request_id": record.request_id,
        "approval_id": record.approval_id,
        "operation": record.operation,
        "state": record.state,
        "expected_version": record.expected_version,
        "current_version": record.current_version,
        "result": record.result,
    }


def _uuid_header(request: Request, name: str) -> str:
    value = request.headers.get(name, "")
    if not value:
        raise HTTPException(status_code=400, detail=f"{name} is required")
    try:
        return str(uuid.UUID(value))
    except (ValueError, TypeError, AttributeError) as exc:
        raise HTTPException(status_code=400, detail=f"{name} must be a UUID") from exc


def _schedule_scope_header(request: Request) -> str:
    try:
        return normalize_schedule_chat_id(request.headers.get("X-AI-Agent-Chat-ID", ""))
    except WriteContractError as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc


def _paper_scope_header(request: Request) -> int:
    raw = request.headers.get("X-AI-Agent-Paper-Slot-ID", "").strip()
    try:
        if not raw.isdigit():
            raise WriteContractError(
                "invalid_paper_slot", "Paper slot scope is invalid"
            )
        slot_id = normalize_paper_slot_id(int(raw))
        if raw != str(slot_id):
            raise WriteContractError(
                "invalid_paper_slot", "Paper slot scope is invalid"
            )
        return slot_id
    except WriteContractError as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc


async def _require_empty_write_body(request: Request) -> None:
    body = await request.body()
    if body:
        raise HTTPException(status_code=400, detail="Request body is not supported")


def _intent_fields(body: dict[str, object], request: Request) -> dict[str, object]:
    return {
        "operation": body["operation"],
        "request_id": request.headers.get("X-Request-ID", ""),
        "idempotency_key": request.headers.get("Idempotency-Key", ""),
        "approval_id": request.headers.get("X-Approval-ID", ""),
        "expected_version": body["expected_version"],
        "payload": body["payload"],
    }


def _watchlist_intent(body: dict[str, object], request: Request, scope: object):
    return validate_write_intent(**_intent_fields(body, request))


def _schedule_intent(body: dict[str, object], request: Request, chat_id: object):
    return validate_schedule_write_intent(
        chat_id=chat_id, **_intent_fields(body, request)
    )


def _paper_intent(body: dict[str, object], request: Request, slot_id: object):
    intent = validate_paper_trade_write_intent(**_intent_fields(body, request))
    if intent.slot_id != slot_id:
        raise WriteContractError(
            "scope_conflict",
            "Paper payload slot differs from request scope",
        )
    return intent


def register_write_routes(
    app: FastAPI,
    prefix: str,
    writer,
    *,
    dependencies: list,
    label: str,
    build_intent,
    read_scope=None,
) -> None:
    """한 쓰기 도메인의 intents·preflight·approve·reject·apply 5개 라우트를 등록한다.

    2026-11-12까지 watchlist·schedule·paper가 같은 104줄을 세 번 복사해 갖고 있었다
    (`create_app` 복잡도 89의 대부분). 도메인마다 다른 것은 셋뿐이라 그것만 인자로 받는다.
      - ``build_intent(body, request, scope)``: 도메인 계약으로 intent를 검증·생성
      - ``read_scope(request)``: 범위 헤더(일정=chat, paper=slot). watchlist는 없다(None)
      - ``label``: 503 문구에 들어가는 도메인 이름
    URL·메서드·상태 코드·본문·헤더 검사 순서는 복사본 시절과 같다.
    """
    unavailable = f"Private {label} write store is unavailable"

    def scope_of(request: Request) -> dict[str, object]:
        return {} if read_scope is None else {"scope_value": read_scope(request)}

    def guarded(call):
        try:
            return call()
        except WriteContractError as exc:
            raise _write_error(exc) from exc
        except Exception as exc:
            # 원인은 `log_server_side_failures`가 `__cause__`에서 읽어 남긴다.
            raise HTTPException(status_code=503, detail=unavailable) from exc

    @app.post(f"{prefix}/intents", dependencies=dependencies)
    async def private_write_intent(request: Request):
        body = await _write_json(request)
        if set(body) != {"operation", "expected_version", "payload"}:
            raise HTTPException(
                status_code=400, detail="Invalid private write envelope"
            )
        scope = scope_of(request)
        record = guarded(
            lambda: writer.submit(
                build_intent(body, request, scope.get("scope_value"))
            )
        )
        return JSONResponse(
            _record_response(record), status_code=200 if record.replayed else 202
        )

    @app.post(f"{prefix}/preflight", dependencies=dependencies)
    async def private_write_preflight(request: Request) -> dict[str, object]:
        await _require_empty_write_body(request)
        scope = scope_of(request)
        request_id = _uuid_header(request, "X-Request-ID")
        approval_id = _uuid_header(request, "X-Approval-ID")
        return guarded(
            lambda: _preflight_response(
                writer.preflight(
                    operation=request.headers.get("X-Write-Operation", ""),
                    request_id=request_id,
                    approval_id=approval_id,
                    idempotency_key=request.headers.get("Idempotency-Key", ""),
                    **scope,
                )
            )
        )

    def transition_route(action: str):
        async def private_write_transition(request: Request) -> dict[str, object]:
            await _require_empty_write_body(request)
            scope = scope_of(request)
            approval_id = _uuid_header(request, "X-Approval-ID")
            request_id = _uuid_header(request, "X-Request-ID")
            return guarded(
                lambda: _record_response(
                    getattr(writer, action)(
                        approval_id, request_id=request_id, **scope
                    )
                )
            )

        return private_write_transition

    for action in ("approve", "reject", "apply"):
        app.post(f"{prefix}/approvals/{action}", dependencies=dependencies)(
            transition_route(action)
        )


def _register_collection_read(
    app: FastAPI,
    path: str,
    reader,
    *,
    key: str | None,
    unavailable: str,
    dependencies: list,
) -> None:
    """목록 읽기 라우트 하나. ``key``가 None이면 reader 결과를 그대로 돌려준다."""

    @app.get(path, dependencies=dependencies)
    def private_collection_read() -> dict[str, object]:
        try:
            items = reader()
        except PrivateReadStoreError as exc:
            raise HTTPException(status_code=503, detail=unavailable) from exc
        return items if key is None else {key: items, "count": len(items)}


def _require_enabled_writer(label: str, writer, active: bool) -> None:
    if not active:
        return
    if writer is None:
        raise ValueError(f"{label} writer is required when writes are enabled")
    if not bool(getattr(writer, "writes_enabled", False)):
        raise ValueError(f"{label} writer must explicitly enable mutations")


def _validate_write_activation(
    *,
    watchlist: tuple[object, bool],
    schedule: tuple[object, bool],
    paper: tuple[object, bool],
    write_activation_permit,
    paper_write_activation_permit,
) -> None:
    """쓰기를 켠 도메인마다 writer와 그 DB에 묶인 활성화 permit을 요구한다."""
    _require_enabled_writer("watchlist", *watchlist)
    _require_enabled_writer("schedule", *schedule)
    _require_enabled_writer("Paper trade", *paper)
    for writer, active in (watchlist, schedule):
        if active:
            require_private_write_activation_permit(
                write_activation_permit,
                database_path=getattr(writer, "db_path", None),
            )
    if write_activation_permit is not None and not (watchlist[1] or schedule[1]):
        raise ValueError("write activation permit requires enabled writes")
    if paper[1]:
        require_private_write_activation_permit(
            paper_write_activation_permit,
            database_path=getattr(paper[0], "db_path", None),
        )
    elif paper_write_activation_permit is not None:
        raise ValueError("Paper write activation permit requires enabled Paper writes")


def create_app(
    token: str,
    *,
    watchlist_reader=None,
    schedule_reader=None,
    paper_portfolio_reader=None,
    paper_position_reader=None,
    paper_slot_reader=None,
    paper_trade_reader=None,
    paper_ipo_record_reader=None,
    paper_ipo_stat_reader=None,
    paper_performance_reader=None,
    paper_myquant_tag_reader=None,
    watchlist_writer=None,
    enable_watchlist_writes: bool = False,
    schedule_writer=None,
    enable_schedule_writes: bool = False,
    paper_trade_writer=None,
    enable_paper_trade_writes: bool = False,
    write_activation_permit=None,
    paper_write_activation_permit=None,
) -> FastAPI:
    expected_token = validate_private_token(token)
    read_schedule = schedule_reader or list_schedule_events
    watchlist_writes_active = bool(enable_watchlist_writes)
    schedule_writes_active = bool(enable_schedule_writes)
    paper_trade_writes_active = bool(enable_paper_trade_writes)
    writes_active = (
        watchlist_writes_active or schedule_writes_active or paper_trade_writes_active
    )
    _validate_write_activation(
        watchlist=(watchlist_writer, watchlist_writes_active),
        schedule=(schedule_writer, schedule_writes_active),
        paper=(paper_trade_writer, paper_trade_writes_active),
        write_activation_permit=write_activation_permit,
        paper_write_activation_permit=paper_write_activation_permit,
    )
    app = FastAPI(
        title="Ultron Private Data API",
        version=API_VERSION,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    def require_private_auth(request: Request) -> None:
        authorization = request.headers.get("Authorization", "")
        scheme, separator, supplied = authorization.partition(" ")
        valid = (
            bool(separator)
            and scheme.lower() == "bearer"
            and bool(supplied)
            # 바이트로 비교한다. `compare_digest(str, str)`은 비ASCII 문자에서
            # TypeError를 내, 한글이 섞인 헤더가 401이 아니라 500이 됐다.
            and hmac.compare_digest(
                supplied.encode("utf-8", "surrogatepass"),
                expected_token.encode("utf-8"),
            )
        )
        if not valid:
            raise HTTPException(
                status_code=401,
                detail="Private API authentication required",
                headers={"WWW-Authenticate": "Bearer"},
            )

    def reject_private_query(request: Request) -> None:
        if request.query_params:
            raise HTTPException(
                status_code=400,
                detail="Private API query parameters are not supported",
            )

    @app.middleware("http")
    async def private_no_store(request: Request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(HTTPException)
    async def log_server_side_failures(request: Request, exc: HTTPException):
        # 5xx는 **원인과 함께** 서버 로그에 남긴다. 경로는 고정 문자열이라(쿼리는
        # 거부한다) 개인 정보가 없다. 본문·헤더는 적지 않는다.
        if exc.status_code >= 500:
            cause = exc.__cause__
            log.error(
                "%s %s → %d (%s)", request.method, request.url.path,
                exc.status_code, type(cause).__name__ if cause else exc.detail,
                exc_info=cause if cause is not None else None,
            )
        return await http_exception_handler(request, exc)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {
            "status": "ok",
            "service": "private_data_api",
            "version": API_VERSION,
            "boundary": "private-auth-required",
        }

    private_dependencies = [
        Depends(require_private_auth),
        Depends(reject_private_query),
    ]

    @app.get("/v1/private/status", dependencies=private_dependencies)
    async def private_status() -> dict[str, object]:
        capabilities = [
            "watchlist:read",
            "schedule:read",
            "paper:portfolio:read",
            "paper:positions:read",
            "paper:slots:read",
            "paper:trades:read",
            "paper:ipo:read",
            "paper:performance:read",
            "paper:myquant-tags:read",
        ]
        if watchlist_writes_active:
            capabilities.append("watchlist:write-contract")
        if schedule_writes_active:
            capabilities.append("schedule:write-contract")
        if paper_trade_writes_active:
            capabilities.append("paper:trades:write-contract")
        return {
            "status": "ok",
            "boundary": "private-only",
            "storage_layout": PATHS.layout,
            "capabilities": capabilities,
            "writes_enabled": writes_active,
        }

    _register_collection_read(
        app,
        "/v1/private/watchlist",
        watchlist_reader or list_watchlist_items,
        key="items",
        unavailable="Private watchlist is unavailable",
        dependencies=private_dependencies,
    )

    def _schedule_response(
        request: Request, *, upcoming_only: bool
    ) -> dict[str, object]:
        try:
            chat_id = normalize_chat_id(request.headers.get("X-AI-Agent-Chat-ID", ""))
        except PrivateReadStoreError as exc:
            raise HTTPException(
                status_code=400,
                detail="Private schedule scope is required",
            ) from exc
        try:
            events = read_schedule(chat_id, upcoming_only=upcoming_only)
        except PrivateReadStoreError as exc:
            raise HTTPException(
                status_code=503,
                detail="Private schedule is unavailable",
            ) from exc
        return {
            "events": events,
            "count": len(events),
            "scope": "upcoming" if upcoming_only else "all",
        }

    @app.get("/v1/private/schedule/events", dependencies=private_dependencies)
    def private_schedule_events(request: Request) -> dict[str, object]:
        return _schedule_response(request, upcoming_only=False)

    @app.get("/v1/private/schedule/events/upcoming", dependencies=private_dependencies)
    def private_schedule_upcoming(request: Request) -> dict[str, object]:
        return _schedule_response(request, upcoming_only=True)

    for path, reader, key, unavailable in (
        (
            "portfolios",
            paper_portfolio_reader or list_paper_portfolios,
            "portfolios",
            "Private paper portfolios are unavailable",
        ),
        (
            "positions",
            paper_position_reader or list_paper_positions,
            "positions",
            "Private paper positions are unavailable",
        ),
        (
            "slots",
            paper_slot_reader or list_paper_slots,
            "slots",
            "Private paper slots are unavailable",
        ),
        (
            "trades",
            paper_trade_reader or list_paper_trades,
            "trades",
            "Private paper trades are unavailable",
        ),
        (
            "ipo/records",
            paper_ipo_record_reader or list_paper_ipo_records,
            "records",
            "Private paper IPO records are unavailable",
        ),
        (
            "ipo/stats",
            paper_ipo_stat_reader or list_paper_ipo_stats,
            "stats",
            "Private paper IPO stats are unavailable",
        ),
        (
            "performance",
            paper_performance_reader or get_paper_performance,
            "performance",
            "Private paper performance is unavailable",
        ),
        (
            "myquant-tags",
            paper_myquant_tag_reader or get_paper_myquant_tags,
            None,
            "Private paper MyQuant tags are unavailable",
        ),
    ):
        _register_collection_read(
            app,
            f"/v1/private/paper/{path}",
            reader,
            key=key,
            unavailable=unavailable,
            dependencies=private_dependencies,
        )

    if watchlist_writes_active:
        register_write_routes(
            app,
            "/v1/private/watchlist/write",
            watchlist_writer,
            dependencies=private_dependencies,
            label="watchlist",
            build_intent=_watchlist_intent,
        )
    if schedule_writes_active:
        register_write_routes(
            app,
            "/v1/private/schedule/write",
            schedule_writer,
            dependencies=private_dependencies,
            label="schedule",
            build_intent=_schedule_intent,
            read_scope=_schedule_scope_header,
        )
    if paper_trade_writes_active:
        register_write_routes(
            app,
            "/v1/private/paper/write",
            paper_trade_writer,
            dependencies=private_dependencies,
            label="Paper",
            build_intent=_paper_intent,
            read_scope=_paper_scope_header,
        )

    return app


def _create_runtime_app(token: str, runtime_bundle):
    if runtime_bundle is None:
        return create_app(token)
    app_kwargs = {
        "watchlist_writer": runtime_bundle.build_api_writer(),
        "enable_watchlist_writes": True,
        "write_activation_permit": runtime_bundle.activation_permit,
    }
    if runtime_bundle.schedule_writes_enabled:
        app_kwargs.update(
            schedule_writer=runtime_bundle.build_schedule_api_writer(),
            enable_schedule_writes=True,
        )
    if runtime_bundle.paper_writes_enabled:
        app_kwargs.update(
            paper_trade_writer=runtime_bundle.build_paper_api_writer(),
            enable_paper_trade_writes=True,
            paper_write_activation_permit=runtime_bundle.paper_activation_permit,
        )
    return create_app(token, **app_kwargs)


def load_runtime_bundle_or_lock(loader=None):
    """쓰기 활성화 번들을 읽는다 → (번들, None) 또는 (None, 잠금 사유).

    **쓰기 준비 검사가 실패해도 읽기는 띄운다.** 예전에는 여기서 프로세스를 끝냈다.
    그러면 읽기 라우트까지 사라지고 launchd가 10초마다 다시 띄우는 것을 반복한다 —
    백업 잡이 두 번 실패하거나 Mac이 하루 넘게 꺼져 있었다는 이유만으로 관심종목·
    일정·페이퍼 조회가 전부 죽었다. 텔레그램 봇은 2026-08-28에 같은 문제를 "쓰기만
    잠그고 기동"으로 고쳤고, 여기도 같은 규칙으로 맞춘다.

    번들 없이 만든 앱에는 쓰기 라우트가 등록되지 않는다 — 잠긴 동안의 쓰기 요청은
    404로 실패하고(조용히 성공하지 않는다), `/v1/private/status`는 쓰기 불가를 말한다.
    바인드 주소·포트·토큰 오류는 여전히 기동을 막는다 — 그건 읽기도 안전하지 않다.
    """
    try:
        if loader is not None:
            return loader(), None
        from private_write_runtime import load_private_write_runtime_bundle

        return load_private_write_runtime_bundle(), None
    except (ValueError, RuntimeError) as exc:
        return None, f"{type(exc).__name__}: {str(exc)[:300]}"


def _warn_if_backup_is_stale() -> None:
    """최근 검증 백업이 없으면 **경고만** 남긴다 — 기동도 쓰기도 막지 않는다.

    2026-11-12까지는 24시간 안의 백업이 쓰기 활성화의 기동 조건이었다. 기동 순간에만
    재는 조건이라 몇 주째 떠 있는 프로세스에는 아무것도 보장하지 않았고, 백업 잡이
    밀리면 재시작이 곧 장애가 됐다. 상시 감시는 `backup_freshness_status()`를 주기적으로
    부르는 쪽(ops_probe)의 일이다.
    """
    try:
        backup = backup_freshness_status()
    except Exception:  # noqa: BLE001 — 경고를 내려다 서비스를 못 띄우면 본말전도다
        log.warning("백업 신선도 확인 자체가 실패했다", exc_info=True)
        return
    if backup["ok"]:
        log.info("백업 확인: %s", backup["detail"])
    else:
        log.warning("백업 경고(쓰기는 잠그지 않는다): %s", backup["detail"])


def main() -> int:
    try:
        from dotenv import load_dotenv

        load_dotenv(PATHS.project / ".env")
    except ImportError:
        pass

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s [%(name)s] %(levelname)s %(message)s")
    try:
        host = validate_bind_host(args.host)
        port = validate_private_port(args.port)
        token = resolve_private_token()
    except ValueError as exc:
        parser.error(str(exc))
    except RuntimeError as exc:
        parser.error(str(exc))
    runtime_bundle, lock_reason = load_runtime_bundle_or_lock()
    if lock_reason:
        log.error("쓰기 잠금 상태로 시작한다(읽기 전용): %s", lock_reason)
    _warn_if_backup_is_stale()
    app = _create_runtime_app(token, runtime_bundle)
    # 인증 헤더는 기본 access log에 나오지 않지만 query string은 그대로 기록된다.
    # 잘못된 query-token 요청도 비밀값을 남기지 않도록 access log를 끈다.
    uvicorn.run(app, host=host, port=port, access_log=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
