"""핸들러 진입 가드 — 화이트리스트 · 빈 메시지 · 콜백 응답 실패 (hermetic).

**2026-11-12.** 세 가지가 실제로 뚫려 있었다.

1. paper 승인 콜백(키움·콴텍·IPO)이 `ALLOWED_IDS`를 보지 않았다. 버튼 데이터의 uid와
   누른 사람이 같은지만 비교했다.
2. 수정된 메시지는 `update.message`가 None이라 `handle_text`가 AttributeError로 죽었다.
3. 등록된 전역 오류 핸들러가 없었다.
"""
from __future__ import annotations

import ast
import asyncio
import logging
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test-token")
os.environ.setdefault("ALLOWED_TELEGRAM_USER_ID", "1")

import tg_guard  # noqa: E402
import telegram_bot as tb  # noqa: E402

OWNER, STRANGER = 1, 666


class _Message:
    def __init__(self, text=""):
        self.text = text
        self.replies: list[str] = []

    async def reply_text(self, text, **kwargs):
        self.replies.append(text)
        return self


class _Query:
    def __init__(self, data, *, answer_fails=False):
        self.data = data
        self.message = _Message()
        self.answers: list = []
        self.answer_fails = answer_fails
        self.from_user = None

    async def answer(self, *args, **kwargs):
        if self.answer_fails:
            raise RuntimeError("Query is too old and response timeout expired")
        self.answers.append((args, kwargs))

    async def edit_message_reply_markup(self, reply_markup=None):
        return None


def _callback_update(data, user=OWNER, **kw):
    query = _Query(data, **kw)
    query.from_user = SimpleNamespace(id=user)
    return SimpleNamespace(update_id=1, callback_query=query,
                           effective_user=SimpleNamespace(id=user, username="u"))


@pytest.fixture(autouse=True)
def _whitelist(monkeypatch):
    monkeypatch.setattr(tb, "ALLOWED_IDS", {OWNER})


# ─── 순수 ────────────────────────────────────────────


def test_an_empty_whitelist_allows_nobody():
    """`if ALLOWED_IDS and uid not in ALLOWED_IDS`는 목록이 비면 전원 허용이었다."""
    update = SimpleNamespace(effective_user=SimpleNamespace(id=OWNER))
    assert tg_guard.is_allowed(update, {OWNER}) is True
    assert tg_guard.is_allowed(update, set()) is False
    assert tg_guard.is_allowed(SimpleNamespace(effective_user=None), {OWNER}) is False


def test_button_data_is_parsed_without_raising():
    cb = tg_guard.parse_owned("kium_paper:approve:1:2026-W46", "kium_paper")
    assert (cb.action, cb.uid, cb.period) == ("approve", 1, "2026-W46")
    for bad in (None, "", "kium_paper:approve", "kium_paper:approve:abc:2026-W46",
                "quant_paper:approve:1:2026-11", "kium_paper:approve:1:"):
        assert tg_guard.parse_owned(bad, "kium_paper") is None


def test_the_log_line_never_carries_the_message_text():
    update = SimpleNamespace(update_id=5, message=_Message("내 계좌 비밀"),
                             effective_user=SimpleNamespace(id=OWNER))
    line = tg_guard.describe(update)
    assert "비밀" not in line and "id=5" in line and "user=1" in line


# ─── 명령·메시지 ─────────────────────────────────────


def test_an_edited_message_is_ignored_instead_of_crashing(monkeypatch):
    """수정된 메시지는 `update.message`가 None이다 — 예전에는 AttributeError였다."""
    monkeypatch.setattr(
        tb, "route", lambda *a: (_ for _ in ()).throw(AssertionError("라우터를 불렀다")))
    update = SimpleNamespace(
        update_id=1, message=None, edited_message=_Message("고친 글"),
        effective_message=_Message("고친 글"),
        effective_user=SimpleNamespace(id=OWNER, username="u"),
        effective_chat=SimpleNamespace(id=99))

    asyncio.run(tb.handle_text(update, None))            # 예외 없이 끝난다

    assert update.effective_message.replies == []


def test_a_stranger_gets_the_same_refusal_everywhere():
    for handler in (tb.handle_text, tb.cmd_status, tb.cmd_test_quant, tb.cmd_params):
        message = _Message("안녕")
        update = SimpleNamespace(
            update_id=1, message=message, effective_message=message,
            effective_user=SimpleNamespace(id=STRANGER, username="x"),
            effective_chat=SimpleNamespace(id=5))
        asyncio.run(handler(update, SimpleNamespace(args=[])))
        assert message.replies == [tg_guard.DENY_TEXT], handler.__name__


def test_a_stranger_without_a_user_object_is_refused_not_crashed():
    message = _Message("채널 글")
    update = SimpleNamespace(update_id=1, message=message, effective_message=message,
                             effective_user=None, effective_chat=SimpleNamespace(id=5))
    asyncio.run(tb.cmd_test_kium(update, SimpleNamespace(args=[])))
    assert message.replies == [tg_guard.DENY_TEXT]


def test_a_router_failure_is_reported_not_answered_by_another_bot(monkeypatch):
    """라우터가 판단을 못 했으면 지식봇으로 흘려보내지 않는다."""
    class _Notice:
        edits: list = []

        async def edit_text(self, text, **kwargs):
            self.edits.append(text)

    notice = _Notice()

    class _Msg(_Message):
        message_id = 1

        async def reply_text(self, text, **kwargs):
            return notice

    monkeypatch.setattr(tb.agent_bot, "is_compound_command", lambda text: False)
    monkeypatch.setattr(tb, "route", lambda text, history: {
        "tool": "knowledge_bot", "args": {"query": text}, "mode": "accurate",
        "router_failed": True})
    monkeypatch.setattr(
        tb, "knowledge_run",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("지식봇을 불렀다")))
    update = SimpleNamespace(
        update_id=1, message=_Msg("내일 3시 회의 잡아줘"),
        effective_user=SimpleNamespace(id=OWNER, username="u"),
        effective_chat=SimpleNamespace(id=4242))

    asyncio.run(tb.handle_text(update, None))

    assert notice.edits[-1] == "라우터가 응답하지 않습니다 — 잠시 후 다시 시도해 주세요"
    assert tb.memory.history("4242") == []               # 대화 기록에도 남기지 않는다


# ─── 버튼 ────────────────────────────────────────────

PAPER_CALLBACKS = [
    ("kium_paper", "handle_kium_paper_callback", "2026-W46"),
    ("quant_paper", "handle_quant_paper_callback", "2026-11"),
    ("ipo_paper", "handle_ipo_paper_callback", "2026-W46"),
]


@pytest.mark.parametrize("prefix,handler,period", PAPER_CALLBACKS)
@pytest.mark.parametrize("action", ["approve", "skip"])
def test_a_removed_user_cannot_use_an_old_approval_button(
        monkeypatch, prefix, handler, period, action):
    """버튼의 uid와 누른 사람이 같아도, 허용 목록에 없으면 아무 일도 일어나지 않는다."""
    def forbidden(*args, **kwargs):
        raise AssertionError("허용되지 않은 사용자의 버튼이 처리됐다")

    monkeypatch.setattr(tb, "_list_runtime_paper_slots", forbidden)
    monkeypatch.setattr(tb._pdb, "list_slots", forbidden)
    update = _callback_update(f"{prefix}:{action}:{STRANGER}:{period}", user=STRANGER)

    asyncio.run(getattr(tb, handler)(update, None))

    query = update.callback_query
    assert query.message.replies == []
    assert query.answers == [((tg_guard.DENY_TEXT,), {"show_alert": True})]


@pytest.mark.parametrize("prefix,handler,period", PAPER_CALLBACKS)
def test_another_users_button_is_refused(prefix, handler, period):
    update = _callback_update(f"{prefix}:approve:999:{period}", user=OWNER)
    asyncio.run(getattr(tb, handler)(update, None))
    assert update.callback_query.message.replies == ["다른 사용자의 버튼입니다."]


@pytest.mark.parametrize("prefix,handler,period", PAPER_CALLBACKS)
def test_malformed_button_data_is_dropped_quietly(prefix, handler, period):
    update = _callback_update(f"{prefix}:approve:not-a-number:{period}", user=OWNER)
    asyncio.run(getattr(tb, handler)(update, None))
    assert update.callback_query.message.replies == []


def test_a_failed_answer_does_not_stop_the_handler():
    """오래된 버튼은 answer()가 실패한다 — 그래도 본 처리는 해야 한다."""
    update = _callback_update("kium_paper:approve:999:2026-W46", answer_fails=True)
    asyncio.run(tb.handle_kium_paper_callback(update, None))
    assert update.callback_query.message.replies == ["다른 사용자의 버튼입니다."]


@pytest.mark.parametrize("handler,data", [
    ("handle_param_callback", "param:apply:vix.calm:15.7"),
    ("handle_vkospi_threshold_callback", "vkospi_th:apply:77.8:20.0"),
])
def test_ledger_buttons_are_closed_when_the_whitelist_is_empty(monkeypatch, handler, data):
    monkeypatch.setattr(tb, "ALLOWED_IDS", set())
    update = _callback_update(data, user=OWNER)
    asyncio.run(getattr(tb, handler)(update, None))
    assert update.callback_query.message.replies == []


# ─── 전역 오류 핸들러 ────────────────────────────────


def test_an_unhandled_error_is_logged_with_its_traceback(caplog):
    try:
        raise ValueError("터졌다")
    except ValueError as exc:
        err = exc
    update = SimpleNamespace(update_id=77, message=_Message("비밀 메모"),
                             effective_user=SimpleNamespace(id=OWNER))

    with caplog.at_level(logging.ERROR, logger="telegram_bot"):
        asyncio.run(tb._on_error(update, SimpleNamespace(error=err)))

    record = caplog.records[-1]
    assert record.exc_info and record.exc_info[1] is err
    assert "id=77" in record.getMessage() and "비밀" not in record.getMessage()


def test_the_error_handler_is_registered():
    """함수만 있고 등록이 없으면 영원히 안 불린다(`main()`은 테스트에서 안 돈다)."""
    src = (Path(__file__).resolve().parents[1] / "scripts" / "telegram_bot.py").read_text(
        encoding="utf-8")
    registered = [
        node.args[0].id for node in ast.walk(ast.parse(src))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and node.func.attr == "add_error_handler" and node.args
        and isinstance(node.args[0], ast.Name)]
    assert registered == ["_on_error"]


def test_every_update_handler_goes_through_a_guard():
    """새 핸들러를 가드 없이 등록하면 여기서 걸린다."""
    src = (Path(__file__).resolve().parents[1] / "scripts" / "telegram_bot.py").read_text(
        encoding="utf-8")
    tree = ast.parse(src)
    registered = set()
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
            continue
        if node.func.id in ("CommandHandler", "MessageHandler") and len(node.args) > 1:
            target = node.args[1]
        elif node.func.id == "CallbackQueryHandler" and node.args:
            target = node.args[0]
        else:
            continue
        if isinstance(target, ast.Name):
            registered.add(target.id)
    guarded = set()
    for node in tree.body:
        if isinstance(node, ast.AsyncFunctionDef):
            for deco in node.decorator_list:
                if (isinstance(deco, ast.Call) and isinstance(deco.func, ast.Name)
                        and deco.func.id in ("_authorized_cmd", "_authorized_cb")):
                    guarded.add(node.name)
    assert registered and registered <= guarded, sorted(registered - guarded)
