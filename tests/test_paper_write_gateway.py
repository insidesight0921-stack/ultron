"""페이퍼 원장 쓰기의 단일 통로 `_paper_write` — **실행 경로**를 탄다.

**2026-11-12.** "executor가 없으면 직접 쓰기, 있으면 Private API" 분기가 telegram_bot에
7벌 복사돼 있었고 복사본마다 달랐다.

  - 장중 모니터와 두 승인 콜백은 직접 쓰기(SQLite)를 이벤트 루프 위에서 했다.
  - 대기 큐 체결은 `notes`를 위치 인자로 넘겼다 — `record_buy`의 여섯 번째 자리는
    `fees`다. 메모가 수수료 자리에 들어갔다.

소스 검사(`test_paper_trade_identity`)는 "호출부가 통로를 쓴다"까지만 본다. 통로가
약속을 지키는지는 여기서 실제로 불러 본다.
"""
from __future__ import annotations

import asyncio
import os
import threading
from types import SimpleNamespace

import pytest

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test-token")
os.environ.setdefault("ALLOWED_TELEGRAM_USER_ID", "1")

import telegram_bot as tb  # noqa: E402

COMMON = dict(caller="telegram-kium", slot_id=2, actor_id=1, source_event_id=9001,
              item_key="buy-0", ticker="005930", quantity=3, price=70_000.0,
              notes="[AUTO] 시험", user_approved=True, policy_approved=False)


def _forbidden(*args, **kwargs):
    raise AssertionError("executor가 있는데 원본 DB에 직접 썼다")


def test_with_an_executor_the_direct_writer_is_never_reached(monkeypatch):
    seen = {}

    class Executor:
        def execute(self, **kwargs):
            seen.update(kwargs, thread=threading.current_thread().name)
            return SimpleNamespace(result={"side": "buy"}, replayed=False)

    monkeypatch.setattr(tb, "_PRIVATE_PAPER_WRITE_EXECUTOR", Executor())
    monkeypatch.setattr(tb, "_direct_paper_write", _forbidden)

    asyncio.run(tb._paper_buy(_forbidden, name="삼성전자", **COMMON))

    assert seen["action"] == "buy" and seen["identity"].operation == "paper.buy"
    assert seen["identity"].caller == "telegram-kium" and seen["identity"].slot_id == 2
    assert (seen["ticker"], seen["name"], seen["quantity"], seen["price"]) == (
        "005930", "삼성전자", 3, 70_000.0)
    assert seen["user_approved"] is True and seen["policy_approved"] is False
    assert seen["thread"] != threading.current_thread().name


def test_without_an_executor_a_buy_goes_through_the_lock_with_notes_as_notes(monkeypatch):
    """`notes`가 `fees` 자리에 꽂히지 않는다 — 대기 큐 체결이 그랬다."""
    calls = []

    def record_buy(slot, ticker, name, quantity, price, fees=None, notes=None):
        calls.append(dict(slot=slot, ticker=ticker, name=name, quantity=quantity,
                          price=price, fees=fees, notes=notes,
                          thread=threading.current_thread().name))

    monkeypatch.setattr(tb, "_PRIVATE_PAPER_WRITE_EXECUTOR", None)
    monkeypatch.setattr(tb, "_PRIVATE_WRITE_LOCKED", False)

    asyncio.run(tb._paper_buy(record_buy, name=None, **COMMON))

    call = calls[0]
    assert call["fees"] is None and call["notes"] == "[AUTO] 시험"
    assert call["name"] == "005930"                      # 이름을 모르면 티커로 채운다
    assert call["thread"] != threading.current_thread().name   # 루프 밖에서 쓴다


def test_a_sell_has_no_name_argument(monkeypatch):
    calls = []

    def record_sell(slot, ticker, quantity, price, fees=None, notes=None):
        calls.append((slot, ticker, quantity, price, fees, notes))

    monkeypatch.setattr(tb, "_PRIVATE_PAPER_WRITE_EXECUTOR", None)
    monkeypatch.setattr(tb, "_PRIVATE_WRITE_LOCKED", False)

    asyncio.run(tb._paper_sell(record_sell, **{**COMMON, "item_key": "sell-0"}))

    assert calls == [(2, "005930", 3, 70_000.0, None, "[AUTO] 시험")]


def test_the_lock_still_refuses_a_buy_and_still_lets_an_exit_through(monkeypatch):
    """통로로 모았다고 잠금 규칙(매수 fail-closed · 청산 fail-open)이 바뀌면 안 된다."""
    written = []

    def record_buy(*args, **kwargs):
        written.append("buy")

    def record_sell(*args, **kwargs):
        written.append("sell")

    monkeypatch.setattr(tb, "_PRIVATE_PAPER_WRITE_EXECUTOR", None)
    monkeypatch.setattr(tb, "_PRIVATE_WRITE_LOCKED", True)
    monkeypatch.setattr(tb, "_PRIVATE_WRITE_LOCK_REASON", "시험")

    with pytest.raises(tb.PrivateWriteLocked):
        asyncio.run(tb._paper_buy(record_buy, name="삼성전자", **COMMON))
    asyncio.run(tb._paper_sell(record_sell, **COMMON))

    assert written == ["sell"]


def test_only_the_gateway_decides_between_the_executor_and_the_direct_path():
    """복사본이 다시 생기면 여기서 걸린다."""
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1] / "scripts" / "telegram_bot.py").read_text(
        encoding="utf-8")
    lines = [ln.strip() for ln in src.splitlines()]
    # 통로 1곳 + `_execute_private_paper_write`의 방어 검사 1곳
    assert lines.count("if _PRIVATE_PAPER_WRITE_EXECUTOR is None:") == 2
