"""tg_guard.py — 핸들러 진입 가드 (화이트리스트 · 빈 메시지 · 콜백 응답 실패)

**왜 필요한가 (2026-11-12).** 핸들러마다 진입부를 손으로 복사했고, 복사본마다 달랐다.

  - 명령 핸들러는 `is_authorized` → `update.message.reply_text(...)`. 그런데 **수정된
    메시지**는 `update.message`가 None이다(`edited_message`로 온다). 보낸 글을 고치기만
    해도 `AttributeError`가 났다.
  - paper 승인 콜백 셋(키움·콴텍·IPO)은 **화이트리스트를 아예 보지 않았다.** 버튼에
    박힌 uid와 누른 사람의 id가 같은지만 비교했다 — 허용 목록에서 뺀 사용자도 예전
    버튼으로 매매를 승인할 수 있었다.
  - 파라미터·VKOSPI 콜백은 `if ALLOWED_IDS and uid not in ALLOWED_IDS`였다. 목록이
    비면 **전원 허용**이 된다. 비었을 때 닫혀 있어야 한다.
  - `query.answer()`가 실패하면(버튼이 오래돼 만료 등) 본 처리가 시작도 못 했다.

`telegram` 패키지를 import하지 않는다. update처럼 생긴 객체만 있으면 되므로 테스트는
가짜로 돈다. 누가 허용인지는 호출자가 콜러블로 넘긴다 — 허용 목록은 봇 설정이
정하고(테스트가 갈아 끼운다), 이 모듈은 순서만 지킨다.
"""
from __future__ import annotations

import functools
import logging
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Optional

_log = logging.getLogger("tg_guard")

DENY_TEXT = "접근 권한이 없습니다."


# ─── 순수 ────────────────────────────────────────────


def user_id(update: Any) -> Optional[int]:
    """누른/보낸 사람의 id. 없으면 None(채널 글·익명 관리자 등)."""
    user = getattr(update, "effective_user", None)
    uid = getattr(user, "id", None)
    return int(uid) if isinstance(uid, int) else None


def is_allowed(update: Any, allowed: Iterable[int]) -> bool:
    """허용 목록에 있는 사용자인가. **목록이 비면 아무도 허용하지 않는다.**"""
    uid = user_id(update)
    return uid is not None and uid in set(allowed or ())


@dataclass(frozen=True)
class OwnedCallback:
    """`<prefix>:<action>:<uid>:<period>` 꼴 버튼 데이터."""
    action: str
    uid: int
    period: str


def parse_owned(data: Optional[str], prefix: str) -> Optional[OwnedCallback]:
    """승인 버튼 데이터를 읽는다. 형식이 틀리면 None — 예외를 올리지 않는다.

    period(`2026-W46`, `2026-11`, `…-test`)에는 `:`이 없다. 그래도 뒤쪽을 통째로
    period로 본다 — 잘라 버리면 다른 기간 키와 같아질 수 있다.
    """
    parts = (data or "").split(":", 3)
    if len(parts) < 4 or parts[0] != prefix or not parts[1] or not parts[3]:
        return None
    try:
        uid = int(parts[2])
    except ValueError:
        return None
    return OwnedCallback(action=parts[1], uid=uid, period=parts[3])


def describe(update: Any) -> str:
    """로그용 한 줄. **메시지 본문은 넣지 않는다**(개인 데이터)."""
    kind = ("callback" if getattr(update, "callback_query", None) is not None
            else "message" if getattr(update, "message", None) is not None
            else "edited" if getattr(update, "edited_message", None) is not None
            else "other")
    return (f"id={getattr(update, 'update_id', '?')} kind={kind} "
            f"user={user_id(update) if update is not None else None}")


# ─── 얇은 경계 ───────────────────────────────────────


async def safe_answer(query: Any, text: Optional[str] = None, **kwargs) -> bool:
    """`query.answer()`의 실패를 삼킨다. 응답은 로딩 표시를 끄는 것일 뿐이다.

    오래된 버튼은 "query is too old"로 실패한다. 그렇다고 승인 처리를 시작도
    못 하면, 사용자는 버튼을 눌렀는데 아무 일도 없는 것만 본다.
    """
    try:
        if text is None:
            await query.answer(**kwargs)
        else:
            await query.answer(text, **kwargs)
        return True
    except Exception:  # noqa: BLE001
        _log.debug("콜백 응답 실패 — 계속 진행", exc_info=True)
        return False


async def _reply_denied(update: Any) -> None:
    message = getattr(update, "effective_message", None) or getattr(update, "message", None)
    if message is None:
        return
    try:
        await message.reply_text(DENY_TEXT)
    except Exception:  # noqa: BLE001 — 거부 안내가 실패해도 거부는 유지된다
        _log.debug("거부 안내 실패", exc_info=True)


def command(action: str, *, authorized: Callable[[Any], bool],
            on_deny: Optional[Callable[[Any, str], None]] = None):
    """명령·메시지 핸들러 가드.

    1. 허용 사용자가 아니면 기록하고 같은 문구로 거절한다.
    2. `update.message`가 없으면(수정된 메시지·채널 글) **조용히 무시한다** —
       핸들러 본문은 `update.message`가 있다고 믿어도 된다.
    """
    def decorator(fn):
        @functools.wraps(fn)
        async def wrapper(update, ctx, *args, **kwargs):
            if not authorized(update):
                if on_deny is not None:
                    on_deny(update, action)
                await _reply_denied(update)
                return None
            if getattr(update, "message", None) is None:
                _log.debug("메시지 없는 업데이트 무시 [%s] %s", action, describe(update))
                return None
            return await fn(update, ctx, *args, **kwargs)
        return wrapper
    return decorator


def callback(action: str, *, authorized: Callable[[Any], bool],
             on_deny: Optional[Callable[[Any, str], None]] = None):
    """버튼(CallbackQuery) 핸들러 가드.

    허용 여부를 **먼저** 본다 — 그다음에 응답한다. 응답 실패는 삼키고 본문으로 간다.
    """
    def decorator(fn):
        @functools.wraps(fn)
        async def wrapper(update, ctx, *args, **kwargs):
            query = getattr(update, "callback_query", None)
            if query is None:
                return None
            if not authorized(update):
                if on_deny is not None:
                    on_deny(update, action)
                await safe_answer(query, DENY_TEXT, show_alert=True)
                return None
            await safe_answer(query)
            return await fn(update, ctx, *args, **kwargs)
        return wrapper
    return decorator
