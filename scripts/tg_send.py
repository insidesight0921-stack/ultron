"""tg_send.py — 봇 프로세스 안의 공용 발송 (순수 분할 + 얇은 발송 경계)

**왜 필요한가 (2026-11-12).** `for uid in ALLOWED_IDS: await bot.send_message(...)`
루프가 telegram_bot.py에 20곳 넘게 복사돼 있었고, 복사본마다 빠진 것이 달랐다.

  - **분할 없음.** 4096자를 넘기면 텔레그램은 잘라 보내지 않고 메시지 **전체를 거절**한다.
  - **서식 거절에 대책 없음.** `parse_mode="Markdown"`으로 보낸 글에 짝 안 맞는
    `_`·`*`가 하나라도 있으면 역시 전체 거절이다. 뉴스 제목·종목명은 이스케이프돼
    있지 않다. 경고 로그 한 줄만 남고 알림은 사라졌다.
  - **보냈는지 모른다.** 호출부는 성공 여부를 받지 못해, 예약작업은 발송 **전에**
    "보냄"으로 표시했다. 거절된 뉴스는 이미 본 기사로 기록돼 다시 오지 않았다.

그래서 한 곳에 둔다: 분할 → 서식 거절이면 **평문으로 다시** → 수신자별 성공/실패를
돌려준다. 한 수신자의 실패가 다른 수신자·호출부를 죽이지 않는다(예외를 올리지 않는다).

`telegram` 패키지를 import하지 않는다 — bot처럼 생긴 객체(`send_message` 코루틴)만
있으면 되므로 테스트는 가짜 bot으로 돈다. 봇 프로세스 밖(launchd 스크립트)의 발송은
`telegram_notify`가 맡는다.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Iterable, Optional

_log = logging.getLogger("tg_send")

TELEGRAM_MAX = 4096


# ─── 순수 ────────────────────────────────────────────


def tg_len(text: str) -> int:
    """텔레그램이 세는 길이(UTF-16 코드 유닛). 이모지는 2로 센다.

    한도 4096은 파이썬 글자 수가 아니다. 글자 수로 4096에 맞춘 조각에 이모지가
    섞이면 한도를 넘어 거절된다.
    """
    return len(text.encode("utf-16-le")) // 2


def _cut(line: str, limit: int) -> tuple[str, str]:
    """한 줄이 통째로 너무 길 때만 쓴다 — 앞에서부터 `limit` 유닛까지."""
    used = 0
    for i, ch in enumerate(line):
        width = 2 if ord(ch) > 0xFFFF else 1
        if used + width > limit:
            return line[:i], line[i:]
        used += width
    return line, ""


def split_for_telegram(text: str, limit: int = TELEGRAM_MAX) -> list[str]:
    """긴 글을 한도 이하 조각으로 나눈다. **줄 경계를 우선 지킨다.**"""
    if tg_len(text) <= limit:
        return [text]
    parts: list[str] = []
    current = ""
    for line in text.splitlines(keepends=True):
        if tg_len(current) + tg_len(line) > limit:
            if current:
                parts.append(current)
            while tg_len(line) > limit:
                head, line = _cut(line, limit)
                parts.append(head)
            current = line
        else:
            current += line
    if current:
        parts.append(current)
    return parts


def is_parse_error(exc: BaseException) -> bool:
    """서식(엔티티) 파싱 거절인가. 평문으로 다시 보내면 통과하는 종류만 고른다.

    네트워크 오류·차단(403)·길이 초과는 평문으로 바꿔도 똑같이 실패하므로 아니다.
    """
    text = str(exc).lower()
    return ("can't parse entities" in text
            or "can't find end of" in text
            or "unsupported start tag" in text
            or (type(exc).__name__ == "BadRequest" and "entit" in text))


@dataclass(frozen=True)
class SendResult:
    """수신자 단위 집계. `parts`는 텔레그램이 실제로 받은 조각 수."""
    ok: int = 0               # 모든 조각을 받은 수신자
    failed: int = 0           # 한 조각이라도 못 받은 수신자
    parts: int = 0            # 받은 조각 수(전 수신자 합)
    plain_fallbacks: int = 0  # 서식이 거절돼 평문으로 다시 보낸 조각 수

    @property
    def delivered(self) -> bool:
        """누구에게든 **무언가는 도착했다.**

        "보냄" 표시의 기준이다. 조각 일부만 간 경우도 도착으로 본다 — 안 그러면
        다음 재시도가 이미 간 앞 조각을 또 보낸다(1분 주기 잡이면 수십 번).
        """
        return self.parts > 0

    def __add__(self, other: "SendResult") -> "SendResult":
        return SendResult(self.ok + other.ok, self.failed + other.failed,
                          self.parts + other.parts,
                          self.plain_fallbacks + other.plain_fallbacks)


# ─── 발송 경계 ───────────────────────────────────────


async def send_text(bot: Any, chat_id: Any, text: str, *,
                    parse_mode: Optional[str] = None,
                    reply_markup: Any = None,
                    what: str = "알림",
                    logger: Optional[logging.Logger] = None,
                    limit: int = TELEGRAM_MAX,
                    **kwargs) -> SendResult:
    """한 수신자에게 보낸다. **예외를 올리지 않는다.**

    - 4096 한도로 나눠 보낸다. 버튼(`reply_markup`)은 **마지막 조각**에만 붙인다.
    - `parse_mode`로 보냈다가 서식 거절이면 그 조각을 평문으로 다시 보낸다.
      서식이 깨진 채로라도 내용이 가는 편이, 통째로 사라지는 것보다 낫다.
    - 한 조각이 실패하면 거기서 멈춘다(뒤 조각만 가면 읽을 수 없다).
    """
    log = logger or _log
    if not text:
        return SendResult()
    parts = split_for_telegram(text, limit)
    sent = fallbacks = 0
    for i, part in enumerate(parts):
        extra = dict(kwargs)
        if reply_markup is not None and i == len(parts) - 1:
            extra["reply_markup"] = reply_markup
        try:
            if parse_mode:
                try:
                    await bot.send_message(
                        chat_id=chat_id, text=part, parse_mode=parse_mode, **extra)
                except Exception as exc:  # noqa: BLE001
                    if not is_parse_error(exc):
                        raise
                    log.warning("%s 서식 거절(chat=%s) — 평문으로 다시 보냅니다: %s",
                                what, chat_id, exc)
                    await bot.send_message(chat_id=chat_id, text=part, **extra)
                    fallbacks += 1
            else:
                await bot.send_message(chat_id=chat_id, text=part, **extra)
            sent += 1
        except Exception as exc:  # noqa: BLE001 — 한 수신자의 실패로 호출부를 죽이지 않는다
            log.warning("%s 발송 실패(chat=%s, 조각 %d/%d): %s",
                        what, chat_id, i + 1, len(parts), exc)
            return SendResult(ok=0, failed=1, parts=sent, plain_fallbacks=fallbacks)
    return SendResult(ok=1, failed=0, parts=sent, plain_fallbacks=fallbacks)


async def broadcast(bot: Any, chat_ids: Iterable[Any], text: str, *,
                    parse_mode: Optional[str] = None,
                    reply_markup: Any = None,
                    what: str = "알림",
                    logger: Optional[logging.Logger] = None,
                    **kwargs) -> SendResult:
    """여러 수신자에게 같은 글을 보낸다. 한 명이 실패해도 나머지는 받는다."""
    total = SendResult()
    for chat_id in list(chat_ids):
        total = total + await send_text(
            bot, chat_id, text, parse_mode=parse_mode, reply_markup=reply_markup,
            what=what, logger=logger, **kwargs)
    return total
