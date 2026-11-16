"""tg_send — 분할 · 서식 거절 시 평문 재발송 · 보낸 뒤에 "보냄" (hermetic).

**2026-11-12.** 예약 뉴스가 조용히 사라지는 경로를 따라가 보니 순서가 거꾸로였다.

    실행 → mark_fired(오늘 실행됨) → send_message(parse_mode="Markdown", 분할 없음)

`news_bot.format_digest`는 제목을 이스케이프하지 않는다. 짝 안 맞는 `_` 하나, 또는
4096자 초과면 텔레그램이 메시지 **전체**를 거절한다. 그때 남는 것은 경고 로그 한
줄이고, 작업은 이미 "실행됨", 기사는 이미 "본 기사"다 — 다시 오지 않는다.
"""
from __future__ import annotations

import asyncio
import os
from datetime import datetime
from types import SimpleNamespace

import pytest

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test-token")
os.environ.setdefault("ALLOWED_TELEGRAM_USER_ID", "1")

import tg_send  # noqa: E402


class BadRequest(Exception):
    """telegram.error.BadRequest와 이름·문구가 같은 가짜."""


class FakeBot:
    """`send_message`를 기록한다. `reject`가 참을 돌려주면 그 호출은 실패한다."""

    def __init__(self, reject=None):
        self.calls: list[dict] = []
        self.sent: list[dict] = []
        self.reject = reject or (lambda call: None)

    async def send_message(self, **kwargs):
        self.calls.append(kwargs)
        exc = self.reject(kwargs)
        if exc:
            raise exc
        self.sent.append(kwargs)


def _markdown_is_rejected(call):
    if call.get("parse_mode"):
        return BadRequest("Can't parse entities: can't find end of the entity "
                          "starting at byte offset 42")
    return None


# ─── 분할 (순수) ─────────────────────────────────────


def test_a_short_text_is_one_piece():
    assert tg_send.split_for_telegram("안녕") == ["안녕"]


def test_a_long_text_is_split_on_line_boundaries():
    text = "\n".join(f"{i:04d} " + "가" * 95 for i in range(100))      # 약 10,000자
    parts = tg_send.split_for_telegram(text)
    assert len(parts) >= 3
    assert all(tg_send.tg_len(p) <= tg_send.TELEGRAM_MAX for p in parts)
    assert "".join(parts) == text                 # 잃어버린 글자가 없다
    assert all(p.endswith("\n") for p in parts[:-1])     # 줄 중간에서 끊지 않았다


def test_a_single_overlong_line_is_cut_by_length():
    parts = tg_send.split_for_telegram("가" * 9000)
    assert [len(p) for p in parts] == [4096, 4096, 808]


def test_emoji_count_double_the_way_telegram_counts_them():
    """한도는 UTF-16 유닛이다 — 글자 수로 4096을 맞추면 이모지가 섞일 때 넘친다."""
    text = "📰" * 3000                              # 3,000자지만 6,000유닛
    assert tg_send.tg_len(text) == 6000
    parts = tg_send.split_for_telegram(text)
    assert all(tg_send.tg_len(p) <= tg_send.TELEGRAM_MAX for p in parts)
    assert "".join(parts) == text


def test_parse_errors_are_told_apart_from_other_failures():
    assert tg_send.is_parse_error(BadRequest("Can't parse entities: ..."))
    assert not tg_send.is_parse_error(BadRequest("Message is too long"))
    assert not tg_send.is_parse_error(TimeoutError("timed out"))
    assert not tg_send.is_parse_error(RuntimeError("Forbidden: bot was blocked by the user"))


# ─── 발송 ────────────────────────────────────────────


def test_rejected_markdown_is_resent_as_plain_text():
    bot = FakeBot(_markdown_is_rejected)

    result = asyncio.run(tg_send.send_text(bot, 1, "*제목* snake_case", parse_mode="Markdown"))

    assert result.ok == 1 and result.delivered and result.plain_fallbacks == 1
    assert [c.get("parse_mode") for c in bot.calls] == ["Markdown", None]
    assert bot.sent[0]["text"] == "*제목* snake_case"      # 내용은 그대로 간다


def test_a_non_parse_failure_is_not_retried_as_plain_text():
    """평문으로 바꿔도 똑같이 실패할 것을 두 번 보내지 않는다."""
    bot = FakeBot(lambda call: TimeoutError("timed out"))

    result = asyncio.run(tg_send.send_text(bot, 1, "글", parse_mode="Markdown"))

    assert result.failed == 1 and not result.delivered
    assert len(bot.calls) == 1


def test_a_long_message_goes_out_in_pieces_with_the_button_on_the_last():
    bot = FakeBot()
    text = "\n".join("줄" * 100 for _ in range(100))

    result = asyncio.run(tg_send.send_text(bot, 1, text, reply_markup="KB"))

    assert result.ok == 1 and result.parts == len(bot.sent) >= 3
    assert [("reply_markup" in c) for c in bot.sent] == [False] * (len(bot.sent) - 1) + [True]


def test_one_blocked_recipient_does_not_stop_the_others():
    bot = FakeBot(lambda call: RuntimeError("Forbidden") if call["chat_id"] == 2 else None)

    result = asyncio.run(tg_send.broadcast(bot, [1, 2, 3], "공지"))

    assert (result.ok, result.failed) == (2, 1)
    assert [c["chat_id"] for c in bot.sent] == [1, 3]


def test_nobody_reached_is_reported_not_raised():
    bot = FakeBot(lambda call: RuntimeError("network down"))

    result = asyncio.run(tg_send.broadcast(bot, [1, 2], "공지"))

    assert (result.ok, result.failed, result.delivered) == (0, 2, False)


def test_extra_options_reach_the_bot():
    bot = FakeBot()
    asyncio.run(tg_send.send_text(bot, 1, "글", disable_web_page_preview=True))
    assert bot.sent[0]["disable_web_page_preview"] is True


def test_an_empty_text_sends_nothing():
    bot = FakeBot()
    assert asyncio.run(tg_send.broadcast(bot, [1], "")).delivered is False
    assert bot.calls == []


# ─── 예약작업: 보낸 뒤에 "보냄" ──────────────────────

import telegram_bot as tb  # noqa: E402

NOW_DAY = datetime.now().strftime("%Y-%m-%d")


@pytest.fixture
def dispatch(monkeypatch):
    """예약 1건(#7 news). 실행·표시·기사 기록을 전부 가로챈다."""
    state = {"fired": [], "seen": [], "runs": 0, "msg": "📰 *뉴스* [제목_하나](http://x)"}

    def run_action(action, *, seen_sink=None):
        state["runs"] += 1
        if seen_sink is not None:
            seen_sink(["http://x"])
        return state["msg"]

    import news_bot

    monkeypatch.setattr(tb, "ALLOWED_IDS", {1})
    monkeypatch.setattr(tb._asch, "due_now", lambda now: [
        SimpleNamespace(id=7, action="news")])
    monkeypatch.setattr(tb._asch, "mark_fired",
                        lambda sched_id, now: state["fired"].append(sched_id))
    monkeypatch.setattr(tb, "_run_action", run_action)
    monkeypatch.setattr(news_bot, "record_seen", lambda links: state["seen"].append(links))
    tb._DISPATCH_UNSENT.clear()
    yield state
    tb._DISPATCH_UNSENT.clear()


def _dispatch(bot):
    asyncio.run(tb.action_dispatch_job(SimpleNamespace(bot=bot)))


def test_a_digest_with_a_stray_underscore_still_arrives(dispatch):
    """이 케이스가 2026-11-12 전에는 통째로 사라졌다."""
    bot = FakeBot(_markdown_is_rejected)

    _dispatch(bot)

    assert [c["text"] for c in bot.sent] == [dispatch["msg"]]
    assert dispatch["fired"] == [7]
    assert dispatch["seen"] == [["http://x"]]


def test_nothing_is_marked_when_nobody_received_it(dispatch):
    """전송이 전부 실패하면 '실행됨'도 '본 기사'도 남기지 않는다."""
    _dispatch(FakeBot(lambda call: TimeoutError("timed out")))

    assert dispatch["fired"] == []
    assert dispatch["seen"] == []


def test_the_next_tick_resends_without_running_the_bot_again(dispatch, monkeypatch):
    """재시도는 재전송이다 — 수집·요약을 1분마다 다시 돌리지 않는다."""
    _dispatch(FakeBot(lambda call: TimeoutError("timed out")))
    monkeypatch.setattr(tb, "_dispatch_retry_delay", lambda attempts: 0.0)
    tb._DISPATCH_UNSENT[(7, NOW_DAY)]["next_try"] = 0.0
    bot = FakeBot()

    _dispatch(bot)

    assert dispatch["runs"] == 1
    assert len(bot.sent) == 1 and dispatch["fired"] == [7]
    assert dispatch["seen"] == [["http://x"]]
    assert tb._DISPATCH_UNSENT == {}


def test_a_failed_send_backs_off_before_the_next_attempt(dispatch):
    failing = FakeBot(lambda call: TimeoutError("timed out"))
    _dispatch(failing)
    _dispatch(failing)                      # 바로 다음 틱 — 아직 기다리는 중

    assert len(failing.calls) == 1
    assert [tb._dispatch_retry_delay(n) for n in (1, 2, 3, 10)] == [60, 120, 240, 900]


def test_an_action_that_raises_is_marked_so_it_does_not_loop(dispatch, monkeypatch):
    def boom(action, *, seen_sink=None):
        raise RuntimeError("수집 실패")

    monkeypatch.setattr(tb, "_run_action", boom)
    bot = FakeBot()

    _dispatch(bot)

    assert dispatch["fired"] == [7] and bot.calls == []


def test_an_oversized_digest_is_split_instead_of_rejected(dispatch):
    dispatch["msg"] = "\n".join("• 기사 제목 " + "가" * 80 for _ in range(120))
    bot = FakeBot()

    _dispatch(bot)

    assert len(bot.sent) >= 3 and dispatch["fired"] == [7]


def test_broadcast_helper_defaults_to_the_allowed_users(monkeypatch):
    monkeypatch.setattr(tb, "ALLOWED_IDS", {5, 6})
    bot = FakeBot()

    result = asyncio.run(tb._broadcast(SimpleNamespace(bot=bot), "공지", what="시험"))

    assert result.ok == 2 and sorted(c["chat_id"] for c in bot.sent) == [5, 6]


# ─── news_bot: 본 기사 기록을 미룬다 ─────────────────


def test_news_run_hands_the_seen_links_to_the_sink_instead_of_saving(monkeypatch):
    import news_bot as nb

    art = nb.Article(source="S", title="T", link="http://a", raw_summary="요약", lang="ko")
    saved, sunk = [], []
    monkeypatch.setattr(nb, "collect", lambda sources, per_source: [art])
    monkeypatch.setattr(nb, "load_seen", lambda: ["http://old"])
    monkeypatch.setattr(nb, "save_seen", saved.append)

    msg, arts = nb.run(summarize=False, seen_sink=sunk.append)

    assert msg and arts == [art]
    assert saved == []                               # 아직 저장하지 않았다
    assert sunk == [["http://old", "http://a"]]


def test_record_seen_merges_with_what_is_on_disk_now(monkeypatch):
    """미루는 사이 다른 실행이 목록을 갱신했을 수 있다 — 덮지 않고 합친다."""
    import news_bot as nb

    saved = []
    monkeypatch.setattr(nb, "load_seen", lambda: ["http://old", "http://other"])
    monkeypatch.setattr(nb, "save_seen", saved.append)

    nb.record_seen(["http://old", "http://a"])

    assert saved == [["http://old", "http://other", "http://a"]]
