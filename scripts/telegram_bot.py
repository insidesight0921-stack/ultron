#!/usr/bin/env python3
"""
텔레그램 봇 — 폰에서 어디서든 RAG/메모/URL/파일 + 마스터 라우팅 + 멀티턴.

4단계 진입 — 라우팅 아키텍처:
  사용자 메시지 (텍스트, URL/파일/슬래시 명령 제외)
    → 직전 대화 history 가져옴
    → router.route(query, history)  [Gemma 4 26B MoE, JSON 출력]
    → tool 실행 (knowledge_bot OR respond_directly)
    → 응답 + history에 새 턴 추가

기능:
- 텍스트 → 라우터 → knowledge_bot(31B Dense) 또는 즉답
- 슬래시 명령:
    /start  /help  /ping  /status  /clear (대화 메모리 초기화)
    /note   /notes [N]   /search <키워드>
- URL 자동 인식 — http(s) 메시지 → trafilatura 본문 추출 → raw/inbox/
- 파일 업로드 — .md/.txt/.pdf + 코드(.py/.js/.ts/.go/.rs/.java/.sh/.sql/.yaml/.json 등) → raw/inbox/
- ALLOWED_TELEGRAM_USER_ID 화이트리스트 (필수)
- chat_id 단위 멀티턴 메모리 (in-memory, 봇 재시작 시 휘발)
- 4096자 초과 답변 자동 분할

환경변수 (.env):
  TELEGRAM_BOT_TOKEN          BotFather에서 받은 토큰
  ALLOWED_TELEGRAM_USER_ID    본인 user_id (콤마 구분으로 여러 명 가능)
"""

from __future__ import annotations
import asyncio
import concurrent.futures
import threading
import json
import logging
from typing import Optional
import os
import re
import sys
import tempfile
import time
import unicodedata
from datetime import datetime as _DT

try:
    from zoneinfo import ZoneInfo

    _KST = ZoneInfo("Asia/Seoul")
except Exception:
    _KST = None
from pathlib import Path

from dotenv import load_dotenv

PROJECT = Path(__file__).resolve().parent.parent
# `.env`는 **import 시점에** 읽어야 한다 — 아래에서 import하는 모듈들이 로드되면서
# 환경변수를 상수로 굳힌다(`exit_rules.STOP_PCT`, `paper_db.DEFAULT_SEED_KRW` …).
# main()으로 미루면 손절선 같은 값이 조용히 기본값으로 돌아간다.
# 읽기만 하고, 값이 없다고 여기서 죽지는 않는다(검증은 `load_config` → `main`).
# `ULTRON_SKIP_DOTENV=1`이면 건너뛴다 — 환경 없는 import를 시험할 때 쓴다.
if os.environ.get("ULTRON_SKIP_DOTENV", "").strip() != "1":
    load_dotenv(PROJECT / ".env")

# 공용 모듈
sys.path.insert(0, str(PROJECT / "scripts"))
from storage_paths import PATHS  # noqa: E402
from ask import LLM_MODEL  # noqa: E402  (지식봇 내부에서도 사용)
from inbox import (
    save_to_inbox,
    extract_url_content,
    extract_pdf_text,
    VAULT,
)  # noqa: E402
from memory import ChatMemory  # noqa: E402
from router import route, MASTER_MODEL  # noqa: E402
from knowledge_bot import run as knowledge_run  # noqa: E402
from schedule_bot import run as schedule_run  # noqa: E402
from finance_bot import run as finance_run  # noqa: E402
from invest_bot import run as invest_run  # noqa: E402
from watchlist_bot import run as watchlist_run  # noqa: E402
from telegram_write_identity import (  # noqa: E402
    build_schedule_write_identity,
    build_watchlist_write_identity,
)
from paper_trade_identity import build_paper_trade_write_identity  # noqa: E402
from private_write_runtime import (  # noqa: E402
    PrivateWriteRuntimeError,
    load_private_write_runtime_bundle,
)
from private_write_cutover import PrivateWriteCutoverError  # noqa: E402
from private_write_readiness import PrivateWriteReadinessError  # noqa: E402
import telegram_notify  # noqa: E402  # v3.56 기동 실패 알림(봇과 독립)
import tg_send as _tg  # noqa: E402  # 공용 발송(분할·평문 재발송·성공 집계)
import tg_guard as _guard  # noqa: E402  # 핸들러 진입 가드(화이트리스트·빈 메시지)
import rebalance_exec as _rx  # noqa: E402  # 승인 실행 흐름(키움·콴텍 공용)
from service_ports import PAPER_UI_URL  # noqa: E402
from tg_send import TELEGRAM_MAX, split_for_telegram  # noqa: E402,F401  (기존 이름 유지)
from kium_bot import run as kium_run, scan_universe as kium_scan  # noqa: E402
from quant_bot import (
    run as quant_run,
    recommend_bundle as quant_recommend_bundle,
)  # noqa: E402  # v3.22 콴텍봇
from ipo_bot import (
    fetch_ipo_schedule,
    run as ipo_run,
    scan_upcoming as ipo_scan,
    diagnose_scan as ipo_diagnose_scan,       # v3.56 침묵 실패 구분
    missing_factors as ipo_missing_factors,   # v3.56 무엇이 비었는지
)  # noqa: E402  # v3.26 IPO봇
import signal_bot  # noqa: E402  # v3.40 기술적 신호 봇
import idle_cash  # noqa: E402  # v3.57 유휴 슬롯 자본 파킹
from news_bot import run as news_run  # noqa: E402  # v3.41 뉴스봇
import agent_bot  # noqa: E402  # v3.42 범용 에이전트
import action_scheduler as _asch  # noqa: E402  # v3.43 봇작업 예약
import research_bot as _research  # noqa: E402  # v3.44 RAG미스 웹폴백
import system_info as _sysinfo  # noqa: E402  # v3.45 봇 자기/시스템 인식
import paper_analytics as _panalytics  # noqa: E402  # v3.46 paper 성과 리포트
import strategy_feedback as _sfeedback  # noqa: E402  # v3.46 성과→비중 제안(추천 전용)
import paper_db as _pdb  # noqa: E402  # v3.29 paper trading 승인
from inbox_bot import run as inbox_bot_run  # noqa: E402
from coding_bot import run as coding_run  # noqa: E402

from telegram import Update, InlineKeyboardMarkup, InlineKeyboardButton  # noqa: E402
from telegram.ext import (  # noqa: E402
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# ─── 설정 ────────────────────────────────────────────

# **import만으로는 죽지 않는다(2026-11-12).** 예전에는 토큰·허용 ID가 없으면 모듈
# 최상단에서 `sys.exit`했다. 테스트·도구가 이 모듈을 import하는 것만으로 프로세스가
# 끝났고, 그래서 테스트마다 가짜 환경변수를 먼저 심어야 했다. 검증과 종료는
# `main()`이 `load_config()`로 한다.
#
# import 시점의 값은 "환경에 있으면 그 값, 없으면 닫힌 기본값"이다. 허용 목록이
# 비어 있으면 아무도 통과하지 못한다(`is_authorized`) — 열린 채로 뜨지 않는다.


class ConfigError(RuntimeError):
    """봇을 띄울 수 없는 설정. 메시지는 사용자에게 그대로 보여준다."""


def parse_allowed_ids(raw: str) -> set[int]:
    """"1, 2,3" → {1, 2, 3}(순수). 숫자가 아니면 ValueError."""
    return {int(x.strip()) for x in (raw or "").split(",") if x.strip()}


def load_config(environ=None) -> "tuple[str, set[int]]":
    """(토큰, 허용 user_id 집합). 빠졌거나 틀리면 `ConfigError`."""
    env = os.environ if environ is None else environ
    token = str(env.get("TELEGRAM_BOT_TOKEN", "")).strip()
    raw_allowed = str(env.get("ALLOWED_TELEGRAM_USER_ID", "")).strip()
    if not token:
        raise ConfigError("TELEGRAM_BOT_TOKEN 미설정. .env 확인.")
    if not raw_allowed:
        raise ConfigError("ALLOWED_TELEGRAM_USER_ID 미설정. 보안상 화이트리스트 필수.")
    try:
        allowed = parse_allowed_ids(raw_allowed)
    except ValueError:
        raise ConfigError(
            f"ALLOWED_TELEGRAM_USER_ID 파싱 실패 (숫자 콤마 구분): {raw_allowed!r}") from None
    if not allowed:
        raise ConfigError("ALLOWED_TELEGRAM_USER_ID에 유효한 ID 없음.")
    return token, allowed


TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
RAW_ALLOWED = os.getenv("ALLOWED_TELEGRAM_USER_ID", "").strip()
try:
    ALLOWED_IDS: set[int] = parse_allowed_ids(RAW_ALLOWED)
except ValueError:
    ALLOWED_IDS = set()      # 틀린 값이면 닫아 둔다. main()이 이유를 말하고 끝낸다.

WIKI = VAULT / "wiki"
RAW_INBOX = VAULT / "raw" / "inbox"

URL_RE = re.compile(r"^https?://\S+", re.IGNORECASE)

MAX_FILE_BYTES = 20 * 1024 * 1024
# 텍스트 첨부 — 그대로 읽음
TEXT_FILE_EXTS = {".md", ".txt"}
# 코드 첨부 (B-3, v3.13) — UTF-8 텍스트로 읽음. 추후 coding_bot 입력으로도 활용 가능
CODE_FILE_EXTS = {
    ".py",
    ".js",
    ".ts",
    ".tsx",
    ".jsx",
    ".mjs",
    ".cjs",
    ".go",
    ".rs",
    ".rb",
    ".java",
    ".kt",
    ".swift",
    ".c",
    ".cc",
    ".cpp",
    ".cxx",
    ".h",
    ".hpp",
    ".sh",
    ".bash",
    ".zsh",
    ".sql",
    ".html",
    ".css",
    ".scss",
    ".yaml",
    ".yml",
    ".toml",
    ".json",
    ".xml",
    ".ini",
    ".cfg",
    ".dockerfile",
}
# PDF — pdfminer로 텍스트 추출
PDF_FILE_EXTS = {".pdf"}
ALLOWED_FILE_EXTS = TEXT_FILE_EXTS | CODE_FILE_EXTS | PDF_FILE_EXTS

# 라우터에 넘길 직전 N턴 (왕복 = user+assistant 2턴)
ROUTER_HISTORY_TURNS = 6
KNOWLEDGE_HISTORY_TURNS = 6

# 멀티턴 메모리 (chat_id 단위)
memory = ChatMemory(max_turns=12)

# 로깅 — 설정은 `main()`에서 한다. import만으로 루트 로거를 바꾸지 않는다.
log = logging.getLogger("telegram_bot")


def _configure_logging() -> None:
    logging.basicConfig(
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        level=logging.INFO,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("telegram.ext.Updater").setLevel(logging.WARNING)
    logging.getLogger("apscheduler").setLevel(logging.WARNING)
    logging.getLogger("trafilatura").setLevel(logging.WARNING)
    logging.getLogger("pdfminer").setLevel(logging.WARNING)

# main()에서만 설정한다. bundle 환경키가 없으면 계속 None이며 기존 직접 쓰기를 유지한다.
_PRIVATE_WRITE_CLIENT = None
_PRIVATE_WRITE_EXECUTOR = None
_PRIVATE_SCHEDULE_WRITE_EXECUTOR = None
_PRIVATE_PAPER_WRITE_CLIENT = None
_PRIVATE_PAPER_WRITE_EXECUTOR = None


def _list_runtime_paper_slots() -> list[dict]:
    if _PRIVATE_PAPER_WRITE_CLIENT is not None:
        return _PRIVATE_PAPER_WRITE_CLIENT.list_paper_slots()
    return _pdb.list_slots()


def _list_runtime_paper_positions(slot=None) -> list[dict]:
    if _PRIVATE_PAPER_WRITE_CLIENT is not None:
        return _PRIVATE_PAPER_WRITE_CLIENT.list_paper_positions(slot=slot)
    return _pdb.list_positions(slot=slot)


def _runtime_paper_slot_summary(slot_id: int) -> dict | None:
    if _PRIVATE_PAPER_WRITE_CLIENT is not None:
        return next(
            (
                slot
                for slot in _PRIVATE_PAPER_WRITE_CLIENT.list_paper_slots()
                if int(slot["id"]) == int(slot_id)
            ),
            None,
        )
    return _pdb.slot_summary(slot_id)


def _post_exit_snapshot(
    slot_id: int, cash_before: float, positions_before: list[dict], sold: set
) -> tuple[float, list[dict]]:
    """청산 **뒤**의 (슬롯 현금, 보유 포지션). 신규 매수 예산은 이 값으로 잡는다.

    청산 전 스냅샷으로 예산을 잡으면 방금 판 금액이 보유에 남고 현금에는 안 잡힌다.
    목표 비중에 맞춰져 있던 슬롯은 예산이 0이 되어 신규 매수가 조용히 사라졌고(키움),
    현금만 다시 읽던 쪽은 판 금액이 현금·보유에 두 번 잡혔다(콴텍).

    재조회가 실패하면 **작게 잡히는 쪽**으로 물러난다 — 현금은 청산 전 값, 보유는
    판 종목만 뺀 목록. 예산이 줄 뿐 늘지는 않는다.
    """
    try:
        refreshed = _runtime_paper_slot_summary(int(slot_id))
        cash = (
            float(refreshed.get("current_capital", cash_before))
            if refreshed
            else float(cash_before or 0)
        )
    except Exception:
        log.warning("청산 후 슬롯 현금 재조회 실패 — 청산 전 값 사용", exc_info=True)
        cash = float(cash_before or 0)
    try:
        positions = _list_runtime_paper_positions(slot=int(slot_id))
    except Exception:
        log.warning("청산 후 포지션 재조회 실패 — 판 종목만 제외", exc_info=True)
        positions = [p for p in (positions_before or []) if p.get("ticker") not in sold]
    return cash, positions


async def _execute_private_paper_write(
    *,
    caller: str,
    action: str,
    slot_id: int,
    actor_id: object,
    source_event_id: object,
    item_key: object,
    ticker: str,
    quantity: int,
    price: float,
    name: str | None = None,
    notes: str | None = None,
    user_approved: bool,
    policy_approved: bool,
):
    if _PRIVATE_PAPER_WRITE_EXECUTOR is None:
        raise RuntimeError("Private Paper write executor is unavailable")
    identity = build_paper_trade_write_identity(
        caller=caller,
        operation=f"paper.{action}",
        slot_id=slot_id,
        actor_id=actor_id,
        source_event_id=source_event_id,
        item_key=item_key,
    )
    return await asyncio.to_thread(
        _PRIVATE_PAPER_WRITE_EXECUTOR.execute,
        caller=caller,
        action=action,
        slot_id=slot_id,
        identity=identity,
        user_approved=user_approved,
        policy_approved=policy_approved,
        ticker=ticker,
        name=name,
        quantity=quantity,
        price=price,
        notes=notes,
    )


class PrivateWriteLocked(RuntimeError):
    """Private write 경로를 쓸 수 없는 상태에서 원본 DB 직접 쓰기를 막는다."""


_PRIVATE_WRITE_LOCKED = False
_PRIVATE_WRITE_LOCK_REASON = ""

# 기동 게이트가 막는 것은 **쓰기**여야 한다 (2026-08-28 결정).
#
# 이전에는 번들 로딩이 실패하면 봇 프로세스 자체가 죽었다. 그런데 장 중 손절·익절
# 모니터가 이 프로세스 안에서 돈다. 데이터를 지키려는 가드가 **손절 감시를 꺼서
# 더 큰 위험을 만들고** 있었다. 이제 봇은 뜨고 쓰기만 잠근다.
#
# 다만 executor를 None으로 두는 것만으로는 부족하다. 폴백 경로가 `_pdb`로 **원본
# DB에 직접** 쓰기 때문에, 그대로 두면 번들이 끄겠다고 선언한 통로
# (`direct_db_fallback_disabled`)가 오히려 활짝 열린다. 그래서 잠금 상태에서는
# 직접 쓰기도 거부한다.
#
#   executor 있음            → 정상 경로
#   executor 없음 + 잠금 아님 → 직접 쓰기 (Private write 미도입 환경)
#   executor 없음 + 잠금      → **거부**


# 잠금이 막는 것은 **새 위험을 만드는 쓰기**다(2026-08-31 정정).
#
# 처음엔 매수·청산을 가리지 않고 전부 막았다. 그 결과 실제로 이런 로그가 남았다.
#
#   09:08:50 익절 기록 실패 010120: Private write 잠금 — 직접 쓰기 거부
#
# **청산까지 막으면 안 된다.** 이 프로젝트의 기존 원칙이 그렇다 — 매수는
# fail-closed(모르면 사지 않는다), 청산은 fail-open(못 팔면 손실이 커진다).
# 잠금의 목적은 "복구 가능한 백업 없이 **새 포지션을 만들지 않는 것**"이지
# 이미 가진 포지션을 정리하지 못하게 하는 것이 아니다. 게이트가 막으려던 위험보다
# 게이트가 만든 위험이 커지는 순간이다(같은 이유로 봇 기동 자체는 막지 않는다).
_EXIT_WRITERS = ("record_sell",)


def _direct_paper_write(fn, *args, **kwargs):
    """executor가 없을 때의 직접 쓰기. 잠금 상태에서 **매수만** 거부한다."""
    is_exit = getattr(fn, "__name__", "") in _EXIT_WRITERS
    if _PRIVATE_WRITE_LOCKED:
        if not is_exit:
            raise PrivateWriteLocked(
                f"Private write 잠금 — 신규 매수 거부 ({_PRIVATE_WRITE_LOCK_REASON})")
        log.warning("Private write 잠금 중이나 **청산은 기록한다** — "
                    "막으면 손실이 커진다 (사유: %s)", _PRIVATE_WRITE_LOCK_REASON)
    return fn(*args, **kwargs)


async def _paper_write(direct_fn, *, action: str, caller: str, slot_id: int,
                       actor_id: object, source_event_id: object, item_key: object,
                       ticker: str, quantity: int, price: float,
                       name: str | None = None, notes: str | None = None,
                       user_approved: bool, policy_approved: bool):
    """페이퍼 원장 쓰기의 **단일 통로** — executor가 있으면 Private API, 없으면 직접 쓰기.

    2026-11-12 전에는 "executor가 없으면 직접, 있으면 Private API" 분기가 7곳에
    복사돼 있었다. 복사본마다 달랐다 — 장중 모니터·승인 콜백은 직접 쓰기(SQLite)를
    **이벤트 루프 위에서** 했고, 대기 큐 체결은 `notes`를 위치 인자로 넘겨
    `record_buy`의 `fees` 자리에 꽂았다.

    - executor 판단은 여기 한 곳에서만 한다. 직접 쓰기는 executor가 없을 때만 닿고,
      잠금 검사(`_direct_paper_write`)를 반드시 거친다.
    - 어느 쪽이든 블로킹 구간은 스레드에서 돈다.
    - `direct_fn`(`_pdb.record_buy`/`_pdb.record_sell`)은 **호출부가 넘긴다.** "어느
      함수가 원장에 쓰는가"가 호출부에 보여야 `PAPER_DIRECT_WRITER_INVENTORY` 대조
      (`test_paper_trade_identity`)가 계속 호출부 단위로 감시할 수 있다.
    """
    if _PRIVATE_PAPER_WRITE_EXECUTOR is None:
        if action == "buy":
            args = (int(slot_id), ticker, name or ticker, quantity, price)
        else:
            args = (int(slot_id), ticker, quantity, price)
        return await asyncio.to_thread(
            _direct_paper_write, direct_fn, *args, notes=notes)
    return await _execute_private_paper_write(
        caller=caller, action=action, slot_id=int(slot_id), actor_id=actor_id,
        source_event_id=source_event_id, item_key=item_key, ticker=ticker,
        name=name, quantity=quantity, price=price, notes=notes,
        user_approved=user_approved, policy_approved=policy_approved)


async def _paper_buy(direct_fn, **kwargs):
    """매수 기록. `direct_fn`은 `_pdb.record_buy`."""
    return await _paper_write(direct_fn, action="buy", **kwargs)


async def _paper_sell(direct_fn, **kwargs):
    """매도 기록. `direct_fn`은 `_pdb.record_sell`."""
    return await _paper_write(direct_fn, action="sell", **kwargs)


def _start_private_write_runtime() -> None:
    """번들을 싣는다. 게이트가 막으면 **쓰기만 잠그고 봇은 계속 뜬다.**

    잡는 예외는 게이트가 내는 것만이다. 넓게 잡으면 코딩 오류까지 "게이트 때문"으로
    보여서 원인을 알 수 없게 된다 — 이미 `.env` 로딩에서 한 번 겪었다.
    """
    global _PRIVATE_WRITE_LOCKED, _PRIVATE_WRITE_LOCK_REASON
    try:
        _configure_private_write_runtime(load_private_write_runtime_bundle())
    except (PrivateWriteRuntimeError, PrivateWriteCutoverError,
            PrivateWriteReadinessError) as exc:
        _configure_private_write_runtime(None)
        _PRIVATE_WRITE_LOCKED = True
        _PRIVATE_WRITE_LOCK_REASON = str(exc)
        log.error("Private write 잠금 — 봇은 기동하되 쓰기를 막습니다: %s", exc)
        try:
            telegram_notify.send(
                "🔒 Private write 잠금\n"
                f"사유: {exc}\n\n"
                "봇은 정상 기동했고 조회·알림·장중 손절 모니터는 그대로 돕니다.\n"
                "**청산(손절·익절)은 계속 기록됩니다.** 신규 매수만 막힙니다.\n"
                "복구: python3 scripts/private_data_security.py all → 서비스 재시작")
        except Exception:  # noqa: BLE001
            log.warning("잠금 알림 발송 실패", exc_info=True)
        return
    _PRIVATE_WRITE_LOCKED = False
    _PRIVATE_WRITE_LOCK_REASON = ""


def _configure_private_write_runtime(runtime_bundle) -> None:
    global _PRIVATE_WRITE_CLIENT, _PRIVATE_WRITE_EXECUTOR
    global _PRIVATE_SCHEDULE_WRITE_EXECUTOR
    global _PRIVATE_PAPER_WRITE_CLIENT, _PRIVATE_PAPER_WRITE_EXECUTOR
    _PRIVATE_WRITE_CLIENT = None
    _PRIVATE_WRITE_EXECUTOR = None
    _PRIVATE_SCHEDULE_WRITE_EXECUTOR = None
    _PRIVATE_PAPER_WRITE_CLIENT = None
    _PRIVATE_PAPER_WRITE_EXECUTOR = None
    if runtime_bundle is None:
        return
    _PRIVATE_WRITE_CLIENT = runtime_bundle.build_client()
    _PRIVATE_WRITE_EXECUTOR = runtime_bundle.build_executor(_PRIVATE_WRITE_CLIENT)
    if runtime_bundle.schedule_writes_enabled:
        _PRIVATE_SCHEDULE_WRITE_EXECUTOR = runtime_bundle.build_schedule_executor(
            _PRIVATE_WRITE_CLIENT
        )
    if runtime_bundle.paper_writes_enabled:
        _PRIVATE_PAPER_WRITE_CLIENT = runtime_bundle.build_paper_client()
        _PRIVATE_PAPER_WRITE_EXECUTOR = runtime_bundle.build_paper_executor(
            _PRIVATE_PAPER_WRITE_CLIENT
        )


# ─── 유틸 ────────────────────────────────────────────


def is_authorized(update: Update) -> bool:
    user = update.effective_user
    return user is not None and user.id in ALLOWED_IDS


def deny_log(update: Update, action: str) -> None:
    user = update.effective_user
    uid = user.id if user else "?"
    uname = user.username if user else "?"
    log.warning(f"⛔ 접근 거부 [{action}] user_id={uid} username={uname}")


def _authorized_cmd(action: str):
    """명령·메시지 핸들러 가드(`tg_guard.command`).

    허용 사용자가 아니면 `deny_log` + 같은 거절 문구, `update.message`가 없으면
    (수정된 메시지 등) 조용히 무시한다. `is_authorized`·`deny_log`는 **부를 때** 찾는다 —
    테스트가 모듈 속성을 갈아 끼워도 따라간다.
    """
    return _guard.command(
        action,
        authorized=lambda update: is_authorized(update),
        on_deny=lambda update, act: deny_log(update, act))


def _authorized_cb(action: str):
    """버튼 핸들러 가드(`tg_guard.callback`). 화이트리스트를 먼저 보고, 응답 실패는 삼킨다."""
    return _guard.callback(
        action,
        authorized=lambda update: is_authorized(update),
        on_deny=lambda update, act: deny_log(update, act))


async def _broadcast(ctx, text: str, *, what: str, to=None, **kwargs) -> "_tg.SendResult":
    """허용 사용자 전원(또는 `to`)에게 보낸다. 분할·평문 재발송·실패 격리는 `tg_send`가 한다.

    돌려주는 `SendResult.delivered`가 "누구에게든 도착했다"이다 — 보냈다고 기록하는
    일은 이 값을 본 **뒤에** 한다.
    """
    return await _tg.broadcast(
        ctx.bot, ALLOWED_IDS if to is None else to, text,
        what=what, logger=log, **kwargs)


def format_sources(chunks: list[dict]) -> str:
    if not chunks:
        return ""
    lines = ["", "📚 참조한 노트"]
    for i, c in enumerate(chunks, 1):
        f = c["file"].replace("wiki/", "")
        sec = c.get("section", "")
        d = c.get("_distance", 0)
        lines.append(f"{i}. {f} :: {sec}  (거리 {d:.3f})")
    return "\n".join(lines)


def list_recent_wiki_notes(n: int = 10) -> list[Path]:
    if not WIKI.exists():
        return []
    files = [p for p in WIKI.rglob("*.md") if not p.name.startswith(".")]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return files[:n]


def search_wiki_titles(keyword: str, limit: int = 30) -> list[Path]:
    if not WIKI.exists() or not keyword:
        return []
    kw_nfc = unicodedata.normalize("NFC", keyword.lower())
    matches = []
    for p in WIKI.rglob("*.md"):
        if p.name.startswith("."):
            continue
        name_nfc = unicodedata.normalize("NFC", p.stem.lower())
        if kw_nfc in name_nfc:
            matches.append(p)
            if len(matches) >= limit:
                break
    return matches


# ─── 핸들러 ──────────────────────────────────────────

WELCOME = (
    "🤖 현준의 RAG 비서 (4단계 — 지식봇 + 일정봇 + 금융봇 + 투자봇)\n"
    "\n"
    "마스터 에이전트가 질문을 분석해서 적절한 도구로 위임합니다.\n"
    '직전 대화도 기억해 — "그거 더 자세히" 같은 후속 질문 가능.\n'
    "\n"
    "예시:\n"
    '  • "내 매매 청산 규칙은?" → 지식봇 (wiki RAG)\n'
    '  • "내일 오후 3시 콴텍봇 리뷰 잡아줘" → 일정봇 (등록 + 자동 알림)\n'
    '  • "VIX 지금 몇이야?" → 금융봇 (FRED)\n'
    '  • "지금 시장이 내 매매 원칙에 맞아?" → 금융봇 (지표 + Wiki 대조)\n'
    '  • "삼성전자 차트 봐줘" → 투자봇 (지표만, 빠름)\n'
    '  • "삼성전자 매수 조건 충족해?" → 투자봇 (원칙 대조 + 31B 평가)\n'
    '  • "...라고 메모해줘" / "기록해" → 메모봇 (raw/inbox/ 자동 저장)\n'
    '  • "이 함수 디버깅" / "파이썬 클래스 설계" → 코딩봇 (Qwen/Claude)\n'
    "\n"
    "🚀 fast 모드 / 🔍 accurate 모드 — 라우터가 입력 보고 자동 결정\n"
    "\n"
    "/help — 명령 목록\n"
    "/clear — 대화 메모리 초기화"
)

HELP = (
    "🧭 명령 목록\n"
    "\n"
    "📥 정보 입력\n"
    "/note <내용>      명시적 메모 저장 (라우팅 우회, 즉시)\n"
    '자연어 메모        "...라고 메모해줘" → 라우터가 inbox_bot으로 분기\n'
    "URL 그대로 전송   본문 추출 후 raw/inbox/ 저장\n"
    "파일 업로드        .md/.txt/.pdf + 코드(.py/.js/.ts 등) → raw/inbox/\n"
    "\n"
    "🔍 검색/조회\n"
    "/notes [N]        최근 정제된 wiki 노트 N개 (기본 10)\n"
    "/search <키워드>  wiki 제목 빠른 검색\n"
    "\n"
    "📅 일정\n"
    '자연어로 말해 — "다음주 화요일 오후 3시 콴텍봇 리뷰"\n'
    '반복: "매일 오전 7시 운동" / "매주 월수금 9시 리뷰"\n'
    '사전 알림: "내일 3시 회의 5분 전 알려줘"\n'
    '조회: "내 일정" / "다가오는 일정"\n'
    '삭제: "#3 삭제" / "3번 일정 지워줘"\n'
    "🔔 시각 도달 시 자동 푸시 (60초 주기 스캔, 12시간 grace)\n"
    "\n"
    "📊 경제 지표 / 시장 점검\n"
    '단일: "VIX 지금?", "환율 얼마야?", "기준금리"\n'
    '묶음: "경제 지표 보여줘" / "대시보드"\n'
    '원칙 대조: "지금 시장이 내 매매 원칙이랑 맞아?"\n'
    "\n"
    "📈 종목 분석 (단일 종목, 실주문 X)\n"
    '지표만: "삼성전자 차트" / "005930 분석"\n'
    '원칙 대조: "삼성전자 매수 조건 충족해?" / "내 원칙 기준 평가"\n'
    "\n"
    "💻 코딩 (Qwen2.5-Coder 로컬 + Claude API 하이브리드)\n"
    '설계: "파이썬 장바구니 클래스 설계"\n'
    '구현: "피보나치 N번째 함수 구현"\n'
    '디버깅: "이 에러 왜 나? TypeError ..."\n'
    '리뷰: "이 코드 리뷰해줘" + 파일 첨부\n'
    "\n"
    "🛠 시스템\n"
    "/start            시작 인사\n"
    "/help             이 도움말\n"
    "/ping             봇 살아있는지\n"
    "/status           인덱스/모델/일정 상태\n"
    "/clear            이 채팅의 대화 메모리 초기화\n"
    "/agent <명령>     도구를 조합해 다단계 수행(범용 에이전트)\n"
    '자연어 예약: "매일 8시 뉴스 보내", "자동작업 목록", "자동작업 2 삭제"\n'
    "\n"
    "그 외 모든 메시지는 마스터 라우터 → 적절한 도구로 처리\n"
)


@_authorized_cmd("/start")
async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(WELCOME)


@_authorized_cmd("/help")
async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(HELP)


@_authorized_cmd("/ping")
async def cmd_ping(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text("pong 🏓")


def _status_text(chat_id: str) -> str:
    """`/status` 본문. lancedb 연결·일정 DB 조회가 동기라 **스레드에서 부른다**."""
    try:
        import lancedb
        from ask import DB_PATH, TABLE_NAME

        db = lancedb.connect(str(DB_PATH))
        n = (
            db.open_table(TABLE_NAME).count_rows()
            if TABLE_NAME in db.table_names()
            else 0
        )
        inbox_count = len(list(RAW_INBOX.glob("*.md"))) if RAW_INBOX.exists() else 0
        my_turns = len(memory.history(chat_id))
        all_chats = len(memory.stats())
        # 일정봇 통계
        try:
            from schedule_bot import (
                list_events as _list_events,
                due_for_notification as _due,
            )

            all_events = _list_events(
                upcoming_only=False, limit=500, include_completed=True
            )
            upcoming_n = len(_list_events(upcoming_only=True, limit=100))
            recurring_n = sum(1 for e in all_events if e.get("rrule_freq"))
            pre_enabled_n = sum(1 for e in all_events if e.get("pre_notify_minutes"))
            pending_notify = len(_due(horizon_seconds=NOTIFY_HORIZON_SEC))
        except Exception:
            upcoming_n = -1
            recurring_n = -1
            pre_enabled_n = -1
            pending_notify = -1
        msg = (
            f"✅ 가동 중\n"
            f"• 인덱스: {n} chunks\n"
            f"• 마스터: {MASTER_MODEL} (라우팅)\n"
            f"• 하위: {LLM_MODEL} (지식봇/학습봇/금융봇/투자봇) + Qwen·Claude(coding)\n"
            f"• inbox 대기: {inbox_count}개 파일\n"
            f"• 다가오는 일정: {upcoming_n if upcoming_n >= 0 else '?'}개\n"
            f"• 반복 일정: {recurring_n if recurring_n >= 0 else '?'}건\n"
            f"• 사전 알림 사용: {pre_enabled_n if pre_enabled_n >= 0 else '?'}건\n"
            f"• 알림 대기: {pending_notify if pending_notify >= 0 else '?'}건\n"
            f"• 이 채팅 메모리: {my_turns}턴\n"
            f"• 활성 채팅 수: {all_chats}"
        )
    except Exception as e:
        msg = f"⚠️ 상태 확인 실패: {e}"
    return msg


@_authorized_cmd("/status")
async def cmd_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    msg = await asyncio.to_thread(_status_text, str(update.effective_chat.id))
    await update.message.reply_text(msg)


@_authorized_cmd("/clear")
async def cmd_clear(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """대화 메모리 초기화."""
    chat_id = str(update.effective_chat.id)
    cleared = memory.clear(chat_id)
    if cleared:
        await update.message.reply_text(
            f"🧹 대화 메모리 초기화 완료 ({cleared}턴 삭제)"
        )
    else:
        await update.message.reply_text("이 채팅에 저장된 대화가 없습니다.")
    log.info(f"🧹 /clear chat_id={chat_id} cleared={cleared}")


def _agent_tool_safe(fn):
    """에이전트 도구 래퍼 — 예외를 문자열로 변환(루프 graceful)."""

    def _w(args):
        try:
            r = fn(args)
            return r if isinstance(r, str) else str(r)
        except Exception as e:
            return f"오류: {e}"

    return _w


def _setup_agent_tools() -> None:
    """agent_bot에 안전 도구 + 기존 봇을 등록(봇 시작 시 1회)."""
    agent_bot.clear_tools()
    agent_bot.register_builtin_tools()  # read_file / list_files (샌드박스, 읽기)
    agent_bot.register_inbox_tool()  # write_inbox (raw/inbox 한정 쓰기)
    agent_bot.register_tool(
        agent_bot.Tool(
            "news",
            "IT/AI 뉴스 헤드라인+요약",
            _agent_tool_safe(lambda a: news_run()[0] or "신규 기사 없음"),
        )
    )
    agent_bot.register_tool(
        agent_bot.Tool(
            "signal_scan",
            "핵심 자산배분 기술적 매매 신호(1시간봉)",
            _agent_tool_safe(
                lambda a: signal_bot.run()[0] or "현재 actionable 신호 없음"
            ),
        )
    )
    agent_bot.register_tool(
        agent_bot.Tool(
            "ipo_scan",
            "향후 공모주 일정·매력지수 스캔",
            _agent_tool_safe(
                lambda a: ipo_run(action="scan", days_ahead=int(a.get("days", 30)))[0]
            ),
            args_hint='{"days": 30}',
        )
    )
    agent_bot.register_tool(
        agent_bot.Tool(
            "quant_phase",
            "거시 경기국면 진단(콴텍봇)",
            _agent_tool_safe(lambda a: quant_run(action="phase")[0]),
        )
    )
    agent_bot.register_tool(
        agent_bot.Tool(
            "rag_search",
            "내 위키(투자 원칙·노트)에서 검색·답변",
            _agent_tool_safe(
                lambda a: knowledge_run(a.get("query", ""), None, None, "fast")[0]
            ),
            args_hint='{"query": "리스크 관리 원칙"}',
        )
    )
    log.info(f"🤖 에이전트 도구 {len(agent_bot.list_tools())}개 등록")


@_authorized_cmd("/agent")
async def cmd_agent(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/agent <명령> — 도구를 조합해 다단계 수행(로컬 Gemma)."""
    task = " ".join(ctx.args).strip() if ctx.args else ""
    if not task:
        await update.message.reply_text(
            "사용법: /agent <명령>\n예: /agent 오늘 신호랑 IT 뉴스 같이 정리해줘"
        )
        return
    notice = await update.message.reply_text(
        "🤖 에이전트 작업 중... (다단계, 최대 1~2분)"
    )
    try:
        ans = await asyncio.to_thread(agent_bot.run, task)
    except Exception as e:
        log.exception("agent_bot 실패")
        await notice.edit_text(f"❌ 에이전트 오류: {e}")
        return
    await notice.edit_text((ans or "(빈 응답)")[:4000])


@_authorized_cmd("/note")
async def cmd_note(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:

    full = update.message.text or ""
    parts = full.split(maxsplit=1)
    content = parts[1].strip() if len(parts) > 1 else ""

    if not content:
        await update.message.reply_text(
            "사용법: /note <내용>\n\n"
            "예) /note 삼성전자 26.4Q 영업이익 컨센 상회. 다음 분기 가이던스 주목.\n"
            "여러 줄도 OK (Shift+Enter로 줄바꿈)."
        )
        return

    try:
        target = await asyncio.to_thread(
            save_to_inbox, content, "메모", "telegram /note"
        )
    except Exception as e:
        log.exception("inbox 저장 실패")
        await update.message.reply_text(f"❌ 저장 실패: {e}")
        return

    await update.message.reply_text(
        f"✅ 메모 저장됨\n"
        f"📁 {target.relative_to(VAULT)}\n"
        f"📏 {len(content)}자\n"
        f"\n"
        f"5분 idle 또는 30분 batch에 자동으로 정제 → wiki/에 인덱싱됩니다."
    )
    log.info(f"📝 /note 저장 user_id={update.effective_user.id} len={len(content)}")


@_authorized_cmd("/notes")
async def cmd_notes(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:

    args = ctx.args
    n = 10
    if args:
        try:
            n = max(1, min(50, int(args[0])))
        except ValueError:
            pass

    files = await asyncio.to_thread(list_recent_wiki_notes, n)   # 볼트 전체 rglob — 루프 밖에서
    if not files:
        await update.message.reply_text("wiki/ 에 노트 없음.")
        return

    now = time.time()
    lines = [f"📚 최근 wiki 노트 {len(files)}개\n"]
    for p in files:
        rel = p.relative_to(WIKI)
        age_sec = now - p.stat().st_mtime
        if age_sec < 3600:
            age = f"{int(age_sec / 60)}분 전"
        elif age_sec < 86400:
            age = f"{int(age_sec / 3600)}시간 전"
        else:
            age = f"{int(age_sec / 86400)}일 전"
        lines.append(f"• {rel}  ({age})")

    text = "\n".join(lines)
    for part in split_for_telegram(text):
        await update.message.reply_text(part)


@_authorized_cmd("/search")
async def cmd_search(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:

    args = ctx.args
    if not args:
        await update.message.reply_text(
            "사용법: /search <키워드>\n\n"
            "예) /search 모멘텀\n"
            "    /search IPO\n"
            "\n"
            "(제목만 검색합니다. 본문 검색은 그냥 질문 입력 → RAG 사용)"
        )
        return

    keyword = " ".join(args).strip()
    matches = await asyncio.to_thread(search_wiki_titles, keyword, 30)

    if not matches:
        await update.message.reply_text(f"'{keyword}' 일치 노트 없음.")
        return

    lines = [f"🔍 '{keyword}' 일치 노트 {len(matches)}개\n"]
    for p in matches:
        rel = p.relative_to(WIKI)
        lines.append(f"• {rel}")

    text = "\n".join(lines)
    for part in split_for_telegram(text):
        await update.message.reply_text(part)


# ─── URL 처리 ────────────────────────────────────────


async def handle_url(update: Update, url: str) -> None:
    notice = await update.message.reply_text("🌐 본문 추출 중...")
    try:
        result = await asyncio.to_thread(extract_url_content, url)
    except Exception as e:
        log.exception("URL 추출 예외")
        await notice.edit_text(f"❌ 추출 실패: {e}")
        return

    if not result:
        await notice.edit_text(
            "⚠️ 본문 추출 실패 — JS 렌더링이거나 차단됐을 수 있어.\n"
            "직접 텍스트로 복사해서 /note 로 보내봐."
        )
        return

    title, body = result
    full = f"# {title}\n\nURL: {url}\n\n---\n\n{body}"

    try:
        target = await asyncio.to_thread(
            save_to_inbox, full, title, f"telegram URL: {url}"
        )
    except Exception as e:
        log.exception("inbox 저장 실패")
        await notice.edit_text(f"❌ 저장 실패: {e}")
        return

    await notice.edit_text(
        f"✅ URL 저장됨\n"
        f"📰 {title}\n"
        f"📁 {target.relative_to(VAULT)}\n"
        f"📏 본문 {len(body)}자\n"
        f"\n"
        f"자동 정제되어 wiki/에 인덱싱됩니다."
    )
    log.info(
        f"🌐 URL 저장 user_id={update.effective_user.id} url={url[:80]} len={len(body)}"
    )


# ─── 파일 업로드 ─────────────────────────────────────


def _ext_to_lang(ext: str) -> str:
    """확장자를 코드블록 언어 힌트로. 알 수 없으면 빈 문자열."""
    ext = ext.lower().lstrip(".")
    return {
        "py": "python",
        "js": "javascript",
        "ts": "typescript",
        "tsx": "tsx",
        "jsx": "jsx",
        "mjs": "javascript",
        "cjs": "javascript",
        "go": "go",
        "rs": "rust",
        "rb": "ruby",
        "java": "java",
        "kt": "kotlin",
        "swift": "swift",
        "c": "c",
        "cc": "cpp",
        "cpp": "cpp",
        "cxx": "cpp",
        "h": "c",
        "hpp": "cpp",
        "sh": "bash",
        "bash": "bash",
        "zsh": "bash",
        "sql": "sql",
        "html": "html",
        "css": "css",
        "scss": "scss",
        "yaml": "yaml",
        "yml": "yaml",
        "toml": "toml",
        "json": "json",
        "xml": "xml",
        "ini": "ini",
        "cfg": "ini",
        "dockerfile": "dockerfile",
    }.get(ext, "")


@_authorized_cmd("document")
async def handle_document(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:

    doc = update.message.document
    if not doc:
        return

    fname = doc.file_name or "unknown"
    fsize = doc.file_size or 0
    ext = Path(fname).suffix.lower()

    if ext not in ALLOWED_FILE_EXTS:
        await update.message.reply_text(
            f"⚠️ 지원 안 함: {ext or '확장자 없음'}\n"
            f"허용: {', '.join(sorted(ALLOWED_FILE_EXTS))}"
        )
        return

    if fsize > MAX_FILE_BYTES:
        await update.message.reply_text(
            f"⚠️ 파일 너무 큼 ({fsize / 1024 / 1024:.1f}MB).\n"
            f"텔레그램 봇 API 한계 = {MAX_FILE_BYTES / 1024 / 1024:.0f}MB"
        )
        return

    notice = await update.message.reply_text(
        f"📥 다운로드 중... ({fname}, {fsize / 1024:.1f}KB)"
    )

    try:
        tg_file = await ctx.bot.get_file(doc.file_id)
        with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tmp:
            tmp_path = Path(tmp.name)
        await tg_file.download_to_drive(custom_path=str(tmp_path))
    except Exception as e:
        log.exception("파일 다운로드 실패")
        await notice.edit_text(f"❌ 다운로드 실패: {e}")
        return

    try:
        if ext in TEXT_FILE_EXTS or ext in CODE_FILE_EXTS:
            content = await asyncio.to_thread(
                lambda: tmp_path.read_text(encoding="utf-8", errors="replace")
            )
            kind = "코드" if ext in CODE_FILE_EXTS else "텍스트"
            extract_msg = f"{kind} {len(content)}자"
        elif ext == ".pdf":
            await notice.edit_text("📄 PDF 텍스트 추출 중...")
            content = await asyncio.to_thread(extract_pdf_text, tmp_path)
            if content is None:
                await notice.edit_text(
                    "⚠️ PDF 텍스트 추출 실패.\n"
                    "스캔된 PDF(이미지)는 OCR이 필요해 — 6단계에서 추가 예정."
                )
                tmp_path.unlink(missing_ok=True)
                return
            extract_msg = f"본문 {len(content)}자"
        else:
            await notice.edit_text(f"⚠️ 처리 안 됨: {ext}")
            tmp_path.unlink(missing_ok=True)
            return
    finally:
        tmp_path.unlink(missing_ok=True)

    if not content.strip():
        await notice.edit_text("⚠️ 빈 파일 — 저장 안 함.")
        return

    prefix = Path(fname).stem
    try:
        # 코드 파일은 코드블록으로 감싸서 refine_raw가 본문 그대로 보존하게
        if ext in CODE_FILE_EXTS:
            lang = _ext_to_lang(ext)
            body_block = f"```{lang}\n{content.rstrip()}\n```"
            full = f"# {prefix}\n\n원본 파일: {fname} (코드)\n\n---\n\n{body_block}"
        else:
            full = f"# {prefix}\n\n원본 파일: {fname}\n\n---\n\n{content.strip()}"
        target = await asyncio.to_thread(
            save_to_inbox, full, prefix, f"telegram file: {fname}"
        )
    except Exception as e:
        log.exception("inbox 저장 실패")
        await notice.edit_text(f"❌ 저장 실패: {e}")
        return

    await notice.edit_text(
        f"✅ 파일 저장됨\n"
        f"📎 {fname}\n"
        f"📁 {target.relative_to(VAULT)}\n"
        f"📏 {extract_msg}\n"
        f"\n"
        f"자동 정제되어 wiki/에 인덱싱됩니다."
    )
    log.info(
        f"📎 파일 저장 user_id={update.effective_user.id} name={fname} len={len(content)}"
    )


# ─── 일반 텍스트 → 라우터 ────────────────────────────


@_authorized_cmd("text")
async def handle_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:

    user = update.effective_user
    chat_id = str(update.effective_chat.id)
    text = (update.message.text or "").strip()
    if not text:
        return

    # URL 자동 인식 — 라우팅 전에 가로챔
    if URL_RE.match(text):
        url = text.split()[0]
        await handle_url(update, url)
        return

    log.info(f"💬 user_id={user.id} chat_id={chat_id} query={text[:80]!r}")

    # v3.42 — 복합(다단계) 명령은 /agent 없이 자동으로 에이전트에 위임
    if agent_bot.is_compound_command(text):
        log.info("🤖 복합 명령 감지 → 에이전트 자동 위임")
        notice = await update.message.reply_text("🤖 복합 명령 — 에이전트가 처리 중...")

        # v3.63 — 단계별 진행 표시(계획서 "복합 명령 UX"). 로컬 LLM을 단계마다
        # 부르므로 수십 초~수 분 걸리는데, 한 줄만 떠 있으면 멈춘 것과 구분되지
        # 않는다. 에이전트는 워커 스레드에서 돌므로 이벤트 루프로 넘겨서 편집한다.
        _loop = asyncio.get_running_loop()

        def _progress(step: int, total: int, label: str) -> None:
            async def _edit():
                try:
                    await notice.edit_text(
                        f"🤖 복합 명령 처리 중... [{step}/{total}] {label}")
                except Exception:  # noqa: BLE001 — 같은 문구 재편집 등. 표시 실패는 무시
                    pass
            future = asyncio.run_coroutine_threadsafe(_edit(), _loop)
            try:
                # 편집이 끝날 때까지 잠깐 기다린다 — 안 기다리면 마지막 단계
                # 표시가 **최종 답 편집보다 늦게 도착해 답을 덮어쓸 수 있다.**
                future.result(timeout=5)
            except Exception:  # noqa: BLE001
                # 타임아웃이면 **취소까지 해야 한다.** 대기만 포기하면 밀린
                # 편집이 나중에 도착해 최종 답을 덮어쓴다 — 위 주석이 막으려던
                # 바로 그 사고가 타임아웃 경로로 되살아난다.
                future.cancel()

        try:
            ans = await asyncio.to_thread(agent_bot.run, text, on_step=_progress)
            memory.add(chat_id, "user", text)
            memory.add(chat_id, "assistant", ans)
            await notice.edit_text((ans or "(빈 응답)")[:4000])
        except Exception as e:
            log.exception("자동 에이전트 위임 실패")
            await notice.edit_text(f"❌ 에이전트 오류: {e}")
        return

    # v3.64 — 한글 명령어는 CommandHandler로 등록할 수 없다(ASCII만 허용).
    # 여기서 먼저 걷어낸다. **LLM을 태우지 않는다** — 라우터가 "파라미터"를
    # 종목명으로 오해할 수 있고, 이미 그런 사고가 있었다(관심종목 문장 오인).
    _stripped = (text or "").strip()
    if _stripped in ("파라미터", "/파라미터", "파라미터 목록"):
        ctx.args = []
        await cmd_params(update, ctx)
        return
    if _stripped.startswith(("파라미터 ", "/파라미터 ")):
        ctx.args = _stripped.split()[1:]
        await cmd_params(update, ctx)
        return

    notice = await update.message.reply_text("🧭 라우팅 중...")

    # 1. 라우터 호출 (직전 N턴 history 포함)
    history = memory.history(chat_id, n=ROUTER_HISTORY_TURNS)
    try:
        action = await asyncio.to_thread(route, text, history)
    except Exception as e:
        log.exception("라우터 호출 실패")
        await notice.edit_text(f"❌ 라우팅 실패: {e}")
        return

    if action.get("router_failed"):
        # 라우터가 **판단하지 못했다**(모델 다운·시간 초과). 폴백 dict는 knowledge_bot을
        # 가리키지만 그건 판단이 아니다 — 그대로 흘려보내면 "일정 잡아줘"가 위키 검색
        # 답으로 돌아오고, 사용자는 봇이 못 알아들은 줄 안다. 못 알아들은 게 아니라
        # 판단을 못 한 것이므로 그렇게 말하고 끝낸다(mode 기록도 남기지 않는다).
        log.warning("라우터 실패 — 도구로 넘기지 않고 안내만 합니다")
        await notice.edit_text("라우터가 응답하지 않습니다 — 잠시 후 다시 시도해 주세요")
        return

    tool = action["tool"]
    args = action["args"]
    mode = action.get("mode", "accurate")
    # v3.64 — mode 판정을 기록한다. **정답은 재질문이 만든다**(mode_log 상단).
    # 기록 실패가 답변을 막지 않도록 통째로 감싼다.
    try:
        import mode_log as _ml

        _ml.append(MODE_LOG_FILE, _ml.row(
            text, llm_mode=action.get("llm_mode") or mode, final_mode=mode,
            tool=tool, at=_now_kst().isoformat(timespec="seconds"),
            overridden=bool(action.get("overridden")), user=str(chat_id)))
    except Exception:
        log.debug("mode 기록 실패", exc_info=True)
    mode_emoji = "🚀" if mode == "fast" else "🔍"

    # 2. 도구별 처리
    answer: str
    chunks: list[dict] = []

    if tool == "respond_directly":
        answer = args.get("answer", "").strip()
        if not answer:
            answer = "(빈 응답)"

    elif tool == "knowledge_bot":
        rewritten = args.get("query", text).strip() or text
        await notice.edit_text(
            f"{mode_emoji} wiki 검색 + 답변 생성 중... (q: {rewritten[:60]})"
        )
        try:
            kb_history = memory.history(chat_id, n=KNOWLEDGE_HISTORY_TURNS)
            answer, chunks = await asyncio.to_thread(
                knowledge_run, rewritten, kb_history, None, mode
            )
            # v3.44 — 위키에 충분한 근거가 없으면 웹 검색→정리→wiki 저장→답변
            # v3.45 — 단, 자기참조/개인 질문이면 웹으로 새지 않음(위키 답변 유지)
            if _research.rag_is_weak(chunks) and not _research.is_self_referential(
                rewritten
            ):
                await notice.edit_text(
                    f"{mode_emoji}🔎 위키에 없어 웹에서 검색·정리 중..."
                )
                answer = await asyncio.to_thread(
                    _research.research,
                    rewritten,
                    lambda prefix, content: save_to_inbox(
                        content, prefix=prefix, source="web_research"
                    ),
                )
                chunks = []
        except Exception as e:
            log.exception("knowledge_bot 실패")
            await notice.edit_text(f"❌ 지식봇 오류: {e}")
            return

    elif tool == "schedule_bot":
        sched_action = args.get("action", "")
        await notice.edit_text(f"{mode_emoji}📅 일정봇 처리 중... ({sched_action})")
        try:
            write_identity = None
            if sched_action in {"add", "delete", "complete"}:
                write_identity = build_schedule_write_identity(
                    update_id=update.update_id,
                    chat_id=update.effective_chat.id,
                    user_id=update.effective_user.id,
                    message_id=update.message.message_id,
                    action=sched_action,
                )
            schedule_args = {
                **args,
                "chat_id": chat_id,
                "write_identity": write_identity,
            }
            if (
                sched_action in {"add", "delete", "complete"}
                and _PRIVATE_SCHEDULE_WRITE_EXECUTOR is not None
            ):
                schedule_args.update(
                    write_executor=_PRIVATE_SCHEDULE_WRITE_EXECUTOR,
                    write_user_approved=True,
                )
            answer, chunks = await asyncio.to_thread(schedule_run, **schedule_args)
        except Exception as e:
            log.exception("schedule_bot 실패")
            await notice.edit_text(f"❌ 일정봇 오류: {e}")
            return

    elif tool == "finance_bot":
        fin_action = args.get("action", "")
        if fin_action == "compare_with_principles":
            await notice.edit_text(f"{mode_emoji} 지표 수집 + Wiki 원칙 대조 중...")
        else:
            await notice.edit_text(f"{mode_emoji} 지표 조회 중... ({fin_action})")
        try:
            answer, chunks = await asyncio.to_thread(finance_run, **args)
        except Exception as e:
            log.exception("finance_bot 실패")
            await notice.edit_text(f"❌ 금융봇 오류: {e}")
            return

    elif tool == "invest_bot":
        inv_action = args.get("action", "")
        ticker = args.get("ticker_or_name", "")
        if inv_action == "compare_with_rules":
            await notice.edit_text(
                f"{mode_emoji} {ticker} 차트 + 매매 원칙 대조 중..."
                if mode == "accurate"
                else f"{mode_emoji} {ticker} 빠른 지표 조회 중 (LLM 무호출)..."
            )
        else:
            await notice.edit_text(f"{mode_emoji} {ticker} 차트 분석 중...")
        try:
            answer, chunks = await asyncio.to_thread(invest_run, mode=mode, **args)
        except Exception as e:
            log.exception("invest_bot 실패")
            await notice.edit_text(f"❌ 투자봇 오류: {e}")
            return

    elif tool == "watchlist_bot":
        wl_action = args.get("action", "")
        await notice.edit_text(f"{mode_emoji}⭐ 관심종목 처리 중... ({wl_action})")
        try:
            write_identity = None
            if wl_action in {"add", "remove"}:
                write_identity = build_watchlist_write_identity(
                    update_id=update.update_id,
                    chat_id=update.effective_chat.id,
                    user_id=update.effective_user.id,
                    message_id=update.message.message_id,
                    action=wl_action,
                )
            watchlist_args = {**args, "write_identity": write_identity}
            if _PRIVATE_WRITE_CLIENT is not None:
                watchlist_args["private_client"] = _PRIVATE_WRITE_CLIENT
            if wl_action in {"add", "remove"} and _PRIVATE_WRITE_EXECUTOR is not None:
                watchlist_args.update(
                    write_executor=_PRIVATE_WRITE_EXECUTOR,
                    # add/remove를 요청한 동일한 사용자 메시지가 명시 승인 신호다.
                    write_user_approved=True,
                )
            answer, chunks = await asyncio.to_thread(watchlist_run, **watchlist_args)
        except Exception as e:
            log.exception("watchlist_bot 실패")
            await notice.edit_text(f"❌ 관심종목 처리 오류: {e}")
            return

    elif tool == "kium_bot":
        market = args.get("market", "KOSPI200")
        top_n = args.get("top_n", 10)
        await notice.edit_text(
            f"{mode_emoji}📊 키움봇 모멘텀 스캔 중... ({market}, Top {top_n})"
        )
        try:
            answer, chunks = await asyncio.wait_for(
                asyncio.to_thread(kium_run, **args),
                timeout=360,  # 첫 호출 OHLCV 직렬 fetch 최대 6분
            )
        except asyncio.TimeoutError:
            log.warning("kium_bot 타임아웃 (360s)")
            await notice.edit_text(
                "키움봇 타임아웃 (6분). KRX 서버 응답이 느립니다.\n"
                "캐시 없는 첫 실행은 최대 6분 걸립니다. 잠시 후 재시도해 주세요."
            )
            return
        except Exception as e:
            log.exception("kium_bot 실패")
            await notice.edit_text(f"❌ 키움봇 오류: {e}")
            return

    elif tool == "quant_bot":
        months = args.get("months", 24)
        action_q = args.get("action", "phase")
        timeout_q = (
            360 if action_q == "recommend" else 60
        )  # recommend는 OHLCV fetch로 최대 6분
        await notice.edit_text(
            f"{mode_emoji}🌐 콴텍봇 거시 국면 분석 중... ({months}M)"
        )
        try:
            # 월간 잡과 같은 전용 경로 — 멈춘 호출이 공용 풀에 쌓이지 않게(2026-10-28)
            answer, chunks = await _run_quant(quant_run, timeout=timeout_q, **args)
        except QuantBusy:
            await notice.edit_text("콴텍봇이 다른 계산을 하는 중입니다. 잠시 후 다시 시도해 주세요.")
            return
        except TimeoutError:
            log.warning(f"quant_bot 타임아웃 ({timeout_q}s)")
            await notice.edit_text(
                f"콴텍봇 타임아웃 ({timeout_q}초). KRX 서버 응답이 느립니다.\n"
                "캐시 없는 첫 실행은 최대 6분 걸립니다. 잠시 후 재시도해 주세요."
            )
            return
        except Exception as e:
            log.exception("quant_bot 실패")
            await notice.edit_text(f"❌ 콴텍봇 오류: {e}")
            return

    elif tool == "ipo_bot":
        ipo_action = args.get("action", "scan")
        if ipo_action == "analyze":
            corp_name = args.get("corp_name", "")
            await notice.edit_text(
                f"{mode_emoji}📋 [{corp_name}] IPO 매력도 분석 중..."
            )
        else:
            await notice.edit_text(f"{mode_emoji}📋 IPO봇 공모주 스캔 중...")
        try:
            answer, chunks = await asyncio.to_thread(ipo_run, **args)
        except Exception as e:
            log.exception("ipo_bot 실패")
            await notice.edit_text(f"❌ IPO봇 오류: {e}")
            return

    elif tool == "news_bot":
        await notice.edit_text(f"{mode_emoji}📰 IT/AI 뉴스 수집·요약 중...")
        try:
            answer, chunks = await asyncio.to_thread(news_run, **args)
            if not answer:
                answer = "신규 기사가 없습니다 (이미 보낸 기사 제외)."
        except Exception as e:
            log.exception("news_bot 실패")
            await notice.edit_text(f"❌ 뉴스봇 오류: {e}")
            return

    elif tool == "system_info":
        await notice.edit_text(f"{mode_emoji}🛰 시스템 상태 확인 중...")
        try:
            # 동기 호출이고 주제에 따라 LLM(120초 제한)까지 탄다 — 루프 밖에서
            answer = await asyncio.to_thread(_sysinfo.answer, args.get("topic"))
        except Exception as e:
            log.exception("system_info 실패")
            answer = f"❌ 시스템 정보 조회 오류: {e}"
        chunks = []

    elif tool == "action_schedule":
        try:
            answer = _handle_action_schedule(args)
        except Exception as e:
            log.exception("action_schedule 실패")
            answer = f"❌ 예약 처리 오류: {e}"
        chunks = []

    elif tool == "inbox_bot":
        await notice.edit_text(f"{mode_emoji}📝 메모 저장 중...")
        try:
            answer, chunks = await asyncio.to_thread(
                inbox_bot_run, **{**args, "chat_id": chat_id, "mode": mode}
            )
        except Exception as e:
            log.exception("inbox_bot 실패")
            await notice.edit_text(f"❌ 메모 저장 실패: {e}")
            return

    elif tool == "coding_bot":
        cd_action = args.get("action", "")
        model_hint = "Claude API" if mode == "accurate" else "Qwen 로컬"
        await notice.edit_text(
            f"{mode_emoji}💻 [{cd_action}] {model_hint}로 처리 중..."
        )
        try:
            answer, chunks = await asyncio.to_thread(coding_run, mode=mode, **args)
        except Exception as e:
            log.exception("coding_bot 실패")
            await notice.edit_text(f"❌ 코딩봇 오류: {e}")
            return

    else:
        # router에서 막아두긴 했지만 안전 네트
        log.error(f"미지원 tool: {tool}")
        await notice.edit_text(f"❌ 미지원 도구: {tool}")
        return

    if not answer:
        await notice.edit_text("(빈 응답이 돌아왔습니다.)")
        return

    # 3. 메모리 갱신 (사용자 원본 + 봇 답변)
    memory.add(chat_id, "user", text)
    memory.add(chat_id, "assistant", answer)

    # 4. 답변 + 출처 합쳐 분할 전송
    final = answer + format_sources(chunks)
    parts = split_for_telegram(final)
    try:
        await notice.edit_text(parts[0], disable_web_page_preview=True)
    except Exception:
        await notice.edit_text(parts[0], disable_web_page_preview=True)
    for part in parts[1:]:
        await update.message.reply_text(part, disable_web_page_preview=True)

    log.info(f"✅ 응답 완료 chat_id={chat_id} tool={tool} mode={mode} len={len(final)}")


@_authorized_cmd("non-text")
async def handle_other(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """사진/음성/스티커 — Document는 별도 핸들러가 처리."""
    await update.message.reply_text(
        "📎 사진/음성/스티커는 처리하지 않습니다.\n"
        ".md/.txt/.pdf 또는 코드 파일(.py/.js/.ts/.go 등) 업로드는 가능합니다."
    )


# ─── 일정 알림 스케줄러 (v3.6) ───────────────────────


NOTIFY_INTERVAL_SEC = 60  # 60초마다 schedule.db 스캔
NOTIFY_HORIZON_SEC = 70  # 발화 임박 윈도우 (interval + 약간)

# v3.23 — 콴텍봇 월간 리밸런싱 자동 푸시 (매월 첫 영업일 09:30 KST)
REBALANCE_HOUR = 9
REBALANCE_MINUTE = 30
NEWLINE = chr(10)
# v3.64 — mode 판정 기록(재질문이 정답을 만든다)
MODE_LOG_FILE = PATHS.private_state_dir / "mode_decisions.jsonl"
REBALANCE_FLAG_DIR = PATHS.private_state_dir
REBALANCE_FLAG_FILE = REBALANCE_FLAG_DIR / "quant_rebalance_last.json"
QUANT_REBALANCE_TIMEOUT = 600   # 초 — 캐시 없는 recommend가 최대 6분(수동 명령 360초)

# 콴텍 계산은 한 번에 하나만, 데몬 스레드에서 돈다. wait_for는 기다림만 끊고 스레드는
# 못 죽인다 — 공용 to_thread 풀에서 돌리면 멈춘 호출이 하루 하나씩 쌓여 결국 장중 손절
# 모니터의 시세 조회까지 막는다. 그래서 앞 호출이 안 끝났으면 새로 넣지 않는다.
# 데몬이어야 멈춘 스레드가 봇 재시작(종료)을 붙잡지 않는다(풀 워커는 종료 때 join된다).
_QUANT_INFLIGHT: "concurrent.futures.Future | None" = None
_QUANT_STARTED = 0.0   # time.monotonic() — 멈춘 계산이 얼마나 됐는지 알리려고


class QuantBusy(RuntimeError):
    """앞선 콴텍 계산이 아직 끝나지 않았다(진행 중이거나, 시간 초과 뒤에도 도는 중)."""


def _start_quant_thread(fn, args, kwargs) -> "concurrent.futures.Future":
    fut: concurrent.futures.Future = concurrent.futures.Future()

    def _work():
        if not fut.set_running_or_notify_cancel():
            return
        try:
            fut.set_result(fn(*args, **kwargs))
        except BaseException as exc:  # noqa: BLE001 — 결과로 넘긴다
            fut.set_exception(exc)

    threading.Thread(target=_work, name="quant", daemon=True).start()
    return fut


async def _run_quant(fn, *args, timeout: float | None = None, **kwargs):
    """콴텍 계산을 한 번에 하나만, 시간 제한을 두고 돌린다."""
    global _QUANT_INFLIGHT, _QUANT_STARTED
    if _QUANT_INFLIGHT is not None and not _QUANT_INFLIGHT.done():
        raise QuantBusy("앞선 콴텍 계산이 아직 끝나지 않았습니다")
    fut = _start_quant_thread(fn, args, kwargs)
    _QUANT_INFLIGHT = fut
    _QUANT_STARTED = time.monotonic()
    limit = QUANT_REBALANCE_TIMEOUT if timeout is None else timeout
    try:
        return await asyncio.wait_for(asyncio.wrap_future(fut), timeout=limit)
    except asyncio.TimeoutError:
        raise TimeoutError(f"콴텍 계산 {limit}초 초과") from None


# ─── 막힐 수 있는 동기 호출을 이벤트 루프 밖에서 (2026-11-12) ────────────────
#
# pykrx는 내부 requests 호출에 **타임아웃이 없다.** 이벤트 루프 위에서 직접 부르면
# KRX가 응답을 안 줄 때 프로세스는 살아 있는데 봇 전체가 멈춘다 — 장중 손절
# 모니터까지 같이 선다. 그래서 (1) 루프 밖에서 (2) 시간 제한을 두고 (3) 멈춘 호출
# 위에 또 쌓지 않는다. 공용 to_thread 풀이 아니라 데몬 스레드를 쓰는 이유는
# `_QUANT_INFLIGHT` 주석과 같다 — 멈춘 호출이 풀 워커를 하나씩 먹으면 결국 시세
# 조회까지 막히고, 풀 워커는 종료 때 join되어 재시작도 붙잡는다.
_OFF_LOOP_INFLIGHT: "dict[str, concurrent.futures.Future]" = {}
BUSINESS_DAY_TIMEOUT = 20     # 초 — 첫 영업일 판정(pykrx 영업일 조회)
PYKRX_PRICE_TIMEOUT = 15      # 초 — 장중 모니터의 pykrx 종가 폴백·교차확인


class OffLoopBusy(RuntimeError):
    """같은 종류의 앞선 호출이 아직 안 끝났다(멈춘 채일 수 있다)."""


async def _run_off_loop(key: str, fn, *args, timeout: float, **kwargs):
    """`fn`을 데몬 스레드에서 돌리고 `timeout`초만 기다린다.

    같은 `key`의 앞선 호출이 안 끝났으면 새로 넣지 않고 `OffLoopBusy`를 올린다.
    시간 초과는 `TimeoutError` — 스레드는 못 죽이지만 기다림은 끊는다.
    호출자는 둘 다 **"모른다"**로 다뤄야 한다(값을 지어내지 않는다).
    """
    prev = _OFF_LOOP_INFLIGHT.get(key)
    if prev is not None and not prev.done():
        raise OffLoopBusy(f"{key}: 앞선 호출이 아직 끝나지 않았습니다")
    fut = _start_quant_thread(fn, args, kwargs)
    _OFF_LOOP_INFLIGHT[key] = fut
    try:
        return await asyncio.wait_for(asyncio.wrap_future(fut), timeout=timeout)
    except asyncio.TimeoutError:
        raise TimeoutError(f"{key}: {timeout}초 초과") from None


# 월간 리밸런싱 승인 대기 (user_id → StockRecommendation list) v3.29
# v3.59 — **디스크에도 저장한다.** 메모리에만 두면 재시작으로 사라지고,
# 사용자가 버튼을 눌러도 "저장된 추천 종목이 없습니다"가 뜬다. 2026-07이 그렇게
# 통째로 넘어갔다(푸시 07-05 → 다음 재시작 07-08 → 실행 0건).
# 2026-11-12 — 콴텍뿐 아니라 키움·IPO 승인 대기도 같은 저장소에 둔다(아래 `_pending_*`).
# 이 파일은 v3.59 형식(콴텍 한 건)이다. 이제 **쓰지 않고**, 배포 전에 나간 알림의
# 버튼이 눌렸을 때만 읽는다.
REBALANCE_PENDING_FILE = REBALANCE_FLAG_DIR / "quant_rebalance_pending.json"
APPROVAL_PENDING_FILE = REBALANCE_FLAG_DIR / "approval_pending.json"
# 키움봇 주간 스캔 승인 대기 (v3.29)
KIUM_FLAG_FILE = REBALANCE_FLAG_DIR / "kium_weekly_last.json"
KIUM_SCAN_HOUR = 9
KIUM_SCAN_MINUTE = 5  # 09:05 (launchd 09:00 기동 후)
KIUM_CHECK_INTERVAL_SEC = 6 * 60 * 60  # 6h 주기 검사 (하루 4번)
# v3.30 — IPO봇 주간 스캔 (매주 월요일 09:10 조회, A등급 이상만 알림)
IPO_FLAG_FILE = REBALANCE_FLAG_DIR / "ipo_weekly_last.json"
IPO_SCAN_HOUR = 9
IPO_SCAN_MINUTE = 10
IPO_CHECK_INTERVAL_SEC = 6 * 60 * 60  # 6h 주기
IPO_MIN_GRADE = {"A++", "A+", "A"}  # 이 등급 이상만 paper 알림

# 매일 09:30에 한 번 실행 — 첫 영업일이면 푸시. 멱등 플래그로 같은 달 중복 차단.
REBALANCE_CHECK_INTERVAL_SEC = 24 * 60 * 60  # 24h


# ─── 승인 대기 (콴텍 월간 · 키움 주간 · IPO 주간) ────────────────────────────
#
# 2026-11-12 전: 키움·IPO 대기는 메모리에만 있었다. 봇이 재시작되면 버튼이 "저장된
# 스캔 결과가 없습니다"를 냈고, 주간 플래그는 이미 "보냄"이라 그 주는 조용히
# 건너뛰어졌다. 또 버튼에 박힌 기간(week_key/month_key)을 저장된 대기의 기간과
# **비교하지 않아**, 지난주 알림의 버튼이 이번 주 추천을 지난주 이름으로 실행했다.
#
# 지금: (종류, 사용자, 기간)으로 디스크에 둔다(`rebalance_pending` v2). 메모리 사본은
# 추천 객체 원본을 들고 있으려는 것일 뿐이고, 없으면 디스크에서 되살린다.
_PENDING_APPROVALS: dict = {}   # (종류, uid) → (기간, 추천 목록)


def _pending_put(kind: str, uid: int, period: str, recs: list) -> None:
    """승인 대기를 남긴다. 같은 (종류, 사용자)의 옛 기간은 이걸로 죽는다."""
    import rebalance_pending as _rp

    _PENDING_APPROVALS[(kind, int(uid))] = (str(period), list(recs))
    if not _rp.save_approval(APPROVAL_PENDING_FILE, kind, uid, str(period), recs):
        log.warning("승인 대기 디스크 저장 실패 — 재시작하면 %s %s 버튼이 죽습니다",
                    kind, period)


def _pending_take(kind: str, uid: int, period: str) -> "tuple[list, str | None]":
    """버튼의 기간과 **같은** 승인 대기를 꺼낸다. 꺼내면 지워진다(연타해도 한 번).

    (추천, 다른 기간)을 돌려준다. 기간이 다르면 추천은 비어 있고 두 번째 값이 지금
    대기 중인 기간이다 — 그때는 아무것도 지우지 않는다.
    """
    import rebalance_pending as _rp

    key, period = (kind, int(uid)), str(period)
    held = _PENDING_APPROVALS.get(key)
    if held is not None and held[0] != period:
        return [], held[0]
    if held is not None:
        _PENDING_APPROVALS.pop(key, None)
        recs = list(held[1])
    else:
        recs = _rp.load_approval(APPROVAL_PENDING_FILE, kind, uid, period)
        if not recs and kind == "quant":
            # v3.59 단일 파일 — 배포 전에 나간 알림의 버튼
            recs = _rp.load_pending(REBALANCE_PENDING_FILE, uid, period)
        if recs:
            log.info("승인 대기 %d건을 디스크에서 복원 — %s user=%s period=%s",
                     len(recs), kind, uid, period)
    if held is None and not recs:
        return [], _rp.pending_period(APPROVAL_PENDING_FILE, kind, uid)
    _pending_drop(kind, uid, period)
    return recs, None


def _pending_drop(kind: str, uid: int, period: str) -> None:
    """**그 사용자·그 기간의** 대기만 버린다. 예전 콴텍 "건너뜀"은 파일을 통째로 지웠다."""
    import rebalance_pending as _rp

    held = _PENDING_APPROVALS.get((kind, int(uid)))
    if held is not None and held[0] == str(period):
        _PENDING_APPROVALS.pop((kind, int(uid)), None)
    _rp.clear_approval(APPROVAL_PENDING_FILE, kind, uid, str(period))
    if kind == "quant":
        _rp.clear_pending(REBALANCE_PENDING_FILE, uid, str(period))


def _find_slot(slots: list, keyword: str) -> "dict | None":
    """이름에 `keyword`가 든 슬롯(순수, 대소문자 무시). **없으면 None — 대신할 슬롯을 고르지 않는다.**

    예전에는 못 찾으면 `slots[1]`·`slots[0]`·`slots[2]`로 물러났다. 슬롯 이름이
    바뀌거나 조회가 일부만 돌아오면 다른 전략의 슬롯에 매매가 기록된다.
    """
    needle = str(keyword).lower()
    return next((s for s in (slots or [])
                 if needle in str(s.get("name", "")).lower()), None)


async def _remove_buttons(query) -> None:
    """알림의 버튼을 뗀다. 실패해도(오래된 메시지 등) 본 처리를 멈추지 않는다."""
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except Exception:  # noqa: BLE001
        log.debug("버튼 제거 실패 — 계속 진행", exc_info=True)


async def _claim_approval(update, cb, *, kind: str, slot_keyword: str,
                          none_text: str, list_slots=None):
    """승인 버튼의 앞 절반 — 대기 꺼내기 → 기간 대조 → 슬롯 찾기.

    실행해도 되면 (추천, 슬롯)을, 아니면 None을 돌려준다(안내는 여기서 끝낸다).
    슬롯을 못 찾으면 **대기를 되돌려 놓는다** — 슬롯을 고친 뒤 같은 버튼을 다시
    누를 수 있어야 한다.
    """
    query = update.callback_query
    recs, other = _pending_take(kind, cb.uid, cb.period)
    if not recs:
        await _remove_buttons(query)
        if other:
            log.warning("승인 버튼 기간 불일치 — %s user=%s 버튼=%s 대기=%s",
                        kind, cb.uid, cb.period, other)
            await query.message.reply_text(
                f"이 버튼은 {cb.period} 알림의 것인데, 지금 승인 대기 중인 것은 {other}입니다.\n"
                "기간이 다른 추천을 이 이름으로 실행하지 않습니다 — "
                "최신 알림의 버튼을 눌러 주세요.")
        else:
            await query.message.reply_text(none_text)
        return None
    try:
        slots = await asyncio.to_thread(list_slots or _list_runtime_paper_slots)
    except Exception as e:
        _pending_put(kind, cb.uid, cb.period, recs)
        await query.message.reply_text(f"슬롯 조회 실패: {e}")
        return None
    slot = _find_slot(slots, slot_keyword)
    if slot is None:
        _pending_put(kind, cb.uid, cb.period, recs)
        names = ", ".join(str(s.get("name", "?")) for s in slots) or "없음"
        log.error("승인 중단 — '%s' 슬롯 없음 (현재: %s)", slot_keyword, names)
        await query.message.reply_text(
            f"'{slot_keyword}' 슬롯을 찾지 못해 실행하지 않았습니다 (현재 슬롯: {names}).\n"
            "다른 전략의 슬롯에 대신 기록하지 않습니다 — 슬롯을 확인한 뒤 같은 버튼을 "
            "다시 눌러 주세요.")
        return None
    await _remove_buttons(query)
    return recs, slot

# v3.31 — 장 중 실시간 손절 모니터링
# v3.44 — 실행 지연 수정: 30분→5분 폴링, 네이버 실시간 시세(pykrx 폴백),
#         판정은 exit_rules.should_exit(급락 하드스톱·트레일링 포함)로 위임.
import exit_rules  # noqa: E402  # 순수 판정 모듈(hermetic 테스트는 test_exit_rules.py)

INTRADAY_MONITOR_INTERVAL_SEC = int(os.getenv("INTRADAY_MONITOR_INTERVAL_SEC", 5 * 60))
INTRADAY_STOP_LOSS_PCT = exit_rules.STOP_PCT  # -7% 손절선 (EXIT_STOP_PCT로 조정)
INTRADAY_TAKE_PROFIT_PCT = exit_rules.TAKE_PCT  # +20% 익절선 (EXIT_TAKE_PCT로 조정)
_INTRADAY_PEAKS_PATH = PATHS.private_state_file("intraday_peaks.json")

# v3.40 — 기술적 신호 봇 (1시간봉, 장중)
SIGNAL_CHECK_INTERVAL_SEC = 60 * 60  # 1시간 간격
SIGNAL_OPEN_HOUR, SIGNAL_OPEN_MIN = 9, 0
SIGNAL_CLOSE_HOUR, SIGNAL_CLOSE_MIN = 15, 30
_SIGNAL_DEDUP_PATH = PATHS.private_state_file("signal_last.json")

# (v3.41의 `news_digest_job`·`NEWS_*` 상수는 2026-11-12에 지웠다 — v3.43에서 뉴스가
#  자연어 예약작업(`action_dispatch_job`)으로 옮겨간 뒤 어디에도 등록되지 않은 채
#  남아 있었다.)


# ─── pykrx 현재가 헬퍼 (v3.30) ────────────────────────────────────────────────


def _get_pykrx_price(ticker: str) -> float | None:
    """pykrx OHLCV 최신 종가 반환. 실패 시 None."""
    try:
        from pykrx import stock as _stk
        from datetime import datetime as _dt, timedelta as _td

        today = _dt.now().strftime("%Y%m%d")
        start = (_dt.now() - _td(days=5)).strftime("%Y%m%d")
        df = _stk.get_market_ohlcv(start, today, ticker)
        if df is not None and not df.empty:
            col = "종가" if "종가" in df.columns else "Close"
            if col in df.columns:
                return float(df[col].iloc[-1])
    except Exception as e:
        log.debug(f"pykrx price fetch 실패 ({ticker}): {e}")
    return None


# ─── 네이버 실시간 현재가 (v3.44) ─────────────────────────────────────────────

_NAVER_POLL_URLS = (
    "https://polling.finance.naver.com/api/realtime/domestic/stock/{ticker}",
    "https://polling.finance.naver.com/api/realtime?query=SERVICE_ITEM:{ticker}",
)


def _get_naver_price(ticker: str) -> float | None:
    """네이버 금융 polling API 현재가(장중 실시간). 실패 시 None."""
    import json as _json
    from urllib.request import Request, urlopen

    for url in _NAVER_POLL_URLS:
        try:
            req = Request(
                url.format(ticker=ticker), headers={"User-Agent": "Mozilla/5.0"}
            )
            with urlopen(req, timeout=3) as r:
                price = exit_rules.parse_naver_price(
                    _json.loads(r.read().decode("utf-8"))
                )
            if price:
                return price
        except Exception as e:
            log.debug(f"naver price fetch 실패 ({ticker}, {url}): {e}")
    return None


def _get_realtime_price(ticker: str) -> float | None:
    """장중 현재가 — 네이버 실시간 우선, 실패 시 pykrx 최신 종가 폴백.

    **청산 판정 전용.** 가격을 아예 모르면 손절 자체를 못 하므로 폴백이 있는 편이 낫고,
    폴백이 연속되면 `exit_rules.naver_health`가 경고한다.
    신규 매수에는 쓰지 않는다 — `_get_execution_price`를 쓸 것.
    """
    return _get_naver_price(ticker) or _get_pykrx_price(ticker)


async def _pykrx_price_guarded(ticker: str) -> float | None:
    """pykrx 최신 종가를 **루프 밖에서, 시간 제한 안에** 얻는다. 멈추면 None.

    장중 모니터 전용. 예전에는 급변 틱 교차확인(`confirm_price`의 2차 시세)이
    이벤트 루프 위에서 pykrx를 직접 불렀고, 네이버 실패분 폴백은 스레드에서 돌았지만
    시간 제한이 없었다 — KRX가 멈추면 모니터 잡이 영영 안 끝나 `max_instances=1`
    때문에 다음 사이클이 전부 건너뛰어진다. 가격을 모르면 이번 사이클만 넘긴다.
    """
    try:
        return await _run_off_loop(
            "pykrx-price", _get_pykrx_price, ticker, timeout=PYKRX_PRICE_TIMEOUT)
    except (TimeoutError, OffLoopBusy) as exc:
        log.warning("pykrx 종가 조회 보류 %s — %s", ticker, exc)
        return None


async def _confirm_price_off_loop(raw_price, reference, ticker: str):
    """`exit_rules.confirm_price`와 같은 판정. 2차 시세가 필요할 때만 루프 밖에서 받는다.

    대부분의 틱은 직전가 대비 변동이 작아 2차 시세 없이 끝난다(네트워크 없음).
    급변했을 때만 pykrx를 부르고, 못 받으면 의심 틱으로 보고 이번 사이클을 넘긴다.
    """
    first = exit_rules.confirm_price(raw_price, reference, None)
    if first is not None or not raw_price or raw_price <= 0:
        return first
    second = await _pykrx_price_guarded(ticker)
    return exit_rules.confirm_price(raw_price, reference, lambda: second)


def _get_execution_price(ticker: str) -> float | None:
    """**신규 매수 체결가 전용 — 폴백 금지.** 네이버 실시간만 쓴다.

    `_get_pykrx_price`는 이름과 달리 '최신 일봉 종가'라, 장중에 부르면 전 거래일 종가가
    돌아온다. 그 값으로 매수를 기록하면 2026-06-08 사고(4거래일 전 종가로 8종목 진입 →
    22분 만에 전량 손절, −678만원)와 같은 일이 폴백 경로로 되살아난다.

    청산은 가격을 모르면 판정 자체를 못 하니 폴백이 낫지만, 매수는 **안 사면 그만**이다.
    못 얻으면 `execution_price`가 대기 큐로 넘긴다.
    """
    return _get_naver_price(ticker)


def _now_kst():
    """장중 게이트용 현재 시각 — 서버 타임존과 무관하게 KST(가능하면 aware)."""
    from datetime import datetime as _dt

    return _dt.now(_KST) if _KST else _dt.now()


def save_json_atomic(path, data, *, indent=None) -> None:
    """상태 JSON을 임시 파일 → `os.replace`로 쓴다(권한 0600). 실패하면 OSError.

    2026-11-12 전에는 상태 파일을 전부 `write_text`로 썼다. 쓰는 도중 프로세스가
    죽으면(launchd 재시작·전원) 반쯤 쓴 파일이 남고, 읽는 쪽은 그것을 "파일 없음"과
    구분하지 못해 **빈 상태로 다시 시작한다** — 주간 플래그가 비면 같은 주에 또
    푸시하고, 트레일링 피크가 비면 익절 기준이 처음부터 다시 잡힌다.
    """
    import rebalance_pending as _rp

    _rp.write_json_atomic(Path(path), data, indent=indent)


def _load_intraday_state() -> dict:
    """{"peaks": {포지션키: 피크수익률}, "px": {티커: 직전 폴링가}}. 구형(피크만) 마이그레이션."""
    import json as _json

    try:
        d = _json.loads(_INTRADAY_PEAKS_PATH.read_text(encoding="utf-8"))
        if "peaks" in d or "px" in d:
            return {
                "peaks": d.get("peaks") or {},
                "px": d.get("px") or {},
                "naver_streak": int(d.get("naver_streak") or 0),
            }
        return {"peaks": d, "px": {}, "naver_streak": 0}  # v3.44 초기 형식
    except Exception:
        return {"peaks": {}, "px": {}, "naver_streak": 0}


def _save_intraday_state(state: dict) -> None:
    try:
        save_json_atomic(_INTRADAY_PEAKS_PATH, state)
    except Exception as e:
        log.warning(f"장중 모니터 상태 저장 실패: {e}")


def _slot_hard_stop_reason(slot_name: str) -> Optional[str]:
    """슬롯 일일 손실 한도로 신규 매수가 막혀 있으면 사유, 아니면 None.

    모듈·상태 파일이 없으면 None(허용). 한도를 '판정하지 못한 것'과 '한도에 걸린 것'은
    다르며, 전자로 매수를 막으면 원인 모를 차단이 된다.
    """
    try:
        import slot_hard_stop
        return slot_hard_stop.guard_buy(str(slot_name))
    except Exception as exc:  # noqa: BLE001
        log.warning("일일 한도 확인 실패(매수 허용): %s", exc)
        return None



# ─── 장 중 실시간 손절·익절 모니터 (v3.31, 판정 v3.44=exit_rules) ─────────────


async def _drain_pending_orders(ctx: ContextTypes.DEFAULT_TYPE, now) -> list[str]:
    """v3.50: 장외에 쌓인 대기 주문을 개장 후 실제 가격으로 재평가해 체결한다.

    장외 기록가(대개 당일 종가)로는 실제로 살 수 없다 — 그 가격으로 진입한 것처럼
    기록하면 성과가 부풀거나 꺼진다(look-ahead). 그래서 체결을 개장까지 미루고,
    개장가와 신호가의 괴리가 크면 아예 버린다.
    """
    import pending_orders as po

    orders = await asyncio.to_thread(po.load)
    if not orders:
        return []

    # 대기 주문 체결도 매수다 — 폴백 금지(일봉 종가로 채우면 대기시킨 의미가 없다).
    tickers = [o.get("ticker") for o in orders]
    fetched = await asyncio.gather(
        *(asyncio.to_thread(_get_execution_price, t) for t in tickers)
    )
    prices: dict = dict(zip(tickers, fetched))

    results = po.revalidate_all(orders, prices, now.date())
    slot_ids = {s["name"]: s["id"]
                for s in await asyncio.to_thread(_list_runtime_paper_slots)}

    for r in results:
        if r["verdict"] != "fill":
            log.info("대기 주문 취소 %s — %s", r.get("ticker"), r["reason"])
            continue
        slot_id = slot_ids.get(r.get("slot"))
        if slot_id is None:
            r["verdict"] = "cancel"
            r["reason"] = f"슬롯 '{r.get('slot')}'을 찾지 못함"
            continue
        # 한도에 걸린 슬롯이면 대기 주문도 들어가지 않는다
        blocked = _slot_hard_stop_reason(r.get("slot"))
        if blocked:
            r["verdict"] = "cancel"
            r["reason"] = "슬롯 일일 손실 한도로 신규 매수 차단"
            continue
        o = r["order"]
        notes = f"[AUTO] {o.get('source', '봇')} 대기체결 (신호 {o.get('signal_at', '')[:16]}, 갭 {r['gap']:+.2f}%)"
        try:
            import entry_tags
            notes = entry_tags.format_note(notes, r.get("tags"))
        except Exception:
            log.warning("대기 체결 태그 생성 실패", exc_info=True)
        try:
            await _paper_buy(
                _pdb.record_buy,
                caller="telegram-pending",
                slot_id=int(slot_id),
                actor_id="pending-queue",
                # 주문 자체로 식별한다(사이클 시각·순번이 아니라). 체결 뒤 큐를 비우기
                # 전에 재시작되면 다음 사이클이 같은 주문을 다시 넣는데, 그때 같은
                # 식별자여야 private API가 중복으로 보고 재생한다(2026-10-28 리뷰).
                source_event_id="|".join(map(str, po.order_key(o))),
                item_key="pending-order",
                ticker=r["ticker"],
                name=r.get("name"),
                quantity=int(r["qty"]),
                price=float(r["price"]),
                notes=notes,
                user_approved=True,      # 장외 배치 승인 시 이미 사람이 승인했다
                policy_approved=False,
            )
        except Exception as exc:  # noqa: BLE001
            r["verdict"] = "cancel"
            r["reason"] = f"체결 실패: {exc}"
            log.warning("대기 주문 체결 실패 %s: %s", r.get("ticker"), exc)

    # 처리한 것은 성공·실패와 무관하게 큐에서 뺀다 — 남겨 두면 다음 사이클에 또 시도한다.
    # 통째로 비우지 않는다: 체결하는 사이 다른 경로가 넣은 주문까지 지워진다.
    await asyncio.to_thread(po.remove, orders)
    text = po.format_results(results)
    return [text] if text else []


def _equity_weight_now() -> tuple[float, str]:
    """지금 쓸 주식 목표 비중과 그 근거(한 줄).

    `kium_bot.compute_weight_recommendation`은 KOSPI 200일선·VKOSPI로 70/50%를
    낸다. **v3.59 전에는 이 값을 매수 경로 어디에서도 읽지 않았다** — 출력
    문구에만 쓰였다. 여기서 실제 예산으로 옮긴다.

    지수 시계열이 없으면 함수가 `reason='데이터 부족 …'`과 함께 **보수 기본값
    0.50**을 돌려준다(`slot_budget.UNKNOWN_EQUITY_WEIGHT`). 예전에는 몰라도 0.70 —
    200일선 위일 때와 같은 값이었다. 모르면 덜 사는 쪽으로 기운다.

    v3.64에서 VKOSPI 항까지 여기로 들어온다. 임계값은 교과서 값이 아니라 407일
    분포에서 잰 값이다(`kium_bot.VKOSPI_HIGH/LOW`). VKOSPI를 못 읽거나 캐시가
    낡았으면 그 항만 빠지고, 빠졌다는 사실이 근거 문구에 남는다.
    """
    import slot_budget as _sb
    try:
        import kium_bot as _kb
        import proxy_indicators as _pi

        # 지수 시계열은 `proxy_indicators._kospi_series`와 **같은 캐시**를 쓴다
        # (`cache/indices/market_index_KOSPI_*.json`). 처음엔 종목 일봉 캐시에서
        # "1001"을 찾다 0건이 나와 늘 '데이터 부족'이었다 — 지수는 거기 없다.
        closes, as_of = _pi._kospi_series()
        # v3.64: VKOSPI 항을 예산까지 연결한다. **낡은 값은 넘기지 않는다** —
        # `_vkospi_latest`가 5일 넘은 캐시를 None으로 돌려주므로, 수집이 멈추면
        # 규칙은 조용히 "평온"으로 기울지 않고 그냥 빠진다.
        vk, vk_as_of = _pi._vkospi_latest()
        rec = _kb.compute_weight_recommendation(
            kospi_close=closes if len(closes) >= 200 else None,
            vkospi=vk)
        w = float(rec.get("equity_weight") or _sb.UNKNOWN_EQUITY_WEIGHT)
        why = str(rec.get("reason") or "")
        if closes and as_of:
            why = f"{why} · 지수 {as_of} 기준 {len(closes)}일"
        if vk is None:
            why = f"{why} · VKOSPI 미반영({vk_as_of or '캐시 없음'})"
        return w, why
    except Exception:
        log.warning("주식 비중 권고 조회 실패 — 보수 기본값 사용", exc_info=True)
        return _sb.UNKNOWN_EQUITY_WEIGHT, "권고 조회 실패 → 보수 기본값(50%)"


def _equity_budget(cash, positions, new_names, *, source: str = "") -> tuple[float, dict]:
    """신규 1종목당 예산과 근거. 실패하면 옛 방식(현금 ÷ 종목수)으로 물러난다."""
    import slot_budget as _sb
    n = len(new_names or [])
    try:
        hv = _sb.holdings_value(positions or [])
        w, why = _equity_weight_now()
        plan = _sb.budget_for_new(float(cash or 0), hv["value"], n, equity_weight=w)
        # **초과 상태를 이름으로 부른다.** 예산이 0이면 수량도 0이 되어 매수가
        # 조용히 사라지고, 화면에는 "배정금액 부족"으로 뜬다 — 원인이 아니라
        # 증상이다. 목표를 넘어서 안 사는 것과 돈이 모자라 못 사는 것은 다르다.
        import equity_drift as _ed

        drift = _ed.assess(float(cash or 0), hv["value"], w)
        # v3.64 — 긴급 상태(급락)에서도 신규 매수를 막는다. **파는 것은 하지
        # 않는다.** 비중 초과 차단과 사유가 다르므로 따로 싣는다 —
        # "목표를 넘어서 안 산다"와 "시장이 무너져서 안 산다"는 다른 말이다.
        emergency = _emergency_now()
        log.info(
            f"{source} 예산: 슬롯총액 "
            f"{_sb.slot_total(float(cash or 0), hv['value']):,.0f}원 "
            f"(현금 {float(cash or 0):,.0f} + 보유 {hv['value']:,.0f} · {hv['basis']}) · "
            f"목표 주식 {w * 100:.0f}%"
            f"{f'({why})' if why else ''} → 신규 {n}종목 × {plan['per_name']:,.0f}원")
        return plan["per_name"], {"plan": plan, "holdings": hv, "drift": drift,
                                  "weight": w, "reason": why,
                                  "emergency": emergency}
    except Exception:
        log.warning("예산 산정 실패 — 옛 방식으로 진행", exc_info=True)
        return (float(cash or 0) / n if n else 0.0), {}


def _apply_second_pass(resolved: dict, alloc_per: float, budget: dict,
                       *, source: str = "") -> None:
    """정수 주식수 내림으로 남은 예산을 **싼 종목부터** 한 주씩 더 담는다.

    비싼 종목일수록 버림이 크다 — 2026-08-31 배치에서 SK하이닉스는 1주가 예산의
    51.7%라 나머지 48%가 그냥 남았고, 전체로 2,592,350원이 미집행됐다.
    한 종목에 몰아 담지 않도록 **싼 순서로 한 바퀴에 한 주씩** 돌린다.

    `resolved`를 제자리에서 고친다. 실패해도 1차 배분 결과는 그대로 쓴다.
    """
    import slot_budget as _sb
    plan = (budget or {}).get("plan") or {}
    spendable = float(plan.get("spendable") or 0)
    if not resolved or spendable <= 0:
        return
    try:
        qty = {t: int(v.get("qty") or 0) for t, v in resolved.items()}
        prices = {t: float(v.get("price") or 0) for t, v in resolved.items()}
        spent = sum(qty[t] * prices[t] for t in qty)
        # 체결된 종목만 남았을 수 있으므로 실제 집행액 기준으로 잔액을 다시 센다.
        top = _sb.second_pass_topup(qty, prices, max(0.0, spendable - spent))
        if not top["added"]:
            return
        for ticker, extra in top["added"].items():
            resolved[ticker]["qty"] = top["quantities"][ticker]
        log.info(f"{source} 2차 배분: "
                 + ", ".join(f"{t} +{n}주" for t, n in top["added"].items())
                 + f" — {top['spent']:,.0f}원 추가 집행")
    except Exception:
        log.warning("2차 배분 실패 — 1차 결과로 진행", exc_info=True)


# v3.60 — 목표 주식 비중 추종 점검 (콴텍·키움)
EQUITY_DRIFT_SLOTS = ("콴텍", "키움")
EQUITY_DRIFT_INTERVAL_SEC = 60 * 60 * 6      # 6시간마다 검사(알림은 상태가 바뀔 때만)
EQUITY_DRIFT_STATE_FILE = REBALANCE_FLAG_DIR / "equity_drift_state.json"


def _fill_price_stale_block(resolved: dict) -> str:
    """**체결가**가 오래된 종가인지 본다. 아니면 빈 문자열.

    스캔가 관문(`check_batch`)은 "신호가 언제 것인가"를 보고, 이쪽은 **실제로
    기록될 가격**을 본다. 2026-06-08 사고에서 손실을 만든 것은 스캔가가 아니라
    체결가였다.

    체결가는 `_get_execution_price`(네이버 실시간 전용, 폴백 없음)에서 온다.
    그래도 한 번 더 보는 이유는, 실시간 소스가 장 시작 전 값을 그대로 돌려주는
    경우를 코드로는 구분할 수 없기 때문이다. **한 배치의 여러 종목이 같은 과거
    날짜 종가와 원 단위까지 일치하면** 그건 우연이 아니다.
    """
    import price_sanity as _ps

    fills = [{"ticker": t, "name": v.get("name") or t,
              "price": float(v.get("price") or 0)}
             for t, v in (resolved or {}).items() if v.get("price")]
    if len(fills) < _ps.MIN_BATCH_HITS:
        return ""
    try:
        verdict = _ps.check_batch(fills, _now_kst().strftime("%Y%m%d"))
    except Exception:
        log.warning("체결가 스테일 점검 실패 — 통과시킴", exc_info=True)
        return ""
    if not verdict.get("stale"):
        return ""
    return _ps.format_block(verdict)


def _equity_drift_snapshot() -> tuple[dict, float, str]:
    """콴텍·키움의 현재 비중 판정. (결과, 목표비중, 근거)"""
    import equity_drift as _ed
    import slot_budget as _sb

    weight, why = _equity_weight_now()
    out: dict = {}
    slots = _pdb.list_slots()
    for slot in slots:
        name = str(slot.get("name") or "")
        if name not in EQUITY_DRIFT_SLOTS:
            continue
        positions = _pdb.list_positions(slot["id"])
        prices = {}
        for pos in positions:
            px = _get_execution_price(str(pos.get("ticker")))
            if px:
                prices[str(pos.get("ticker"))] = float(px)
        hv = _sb.holdings_value(positions, prices)
        out[name] = _ed.assess(float(slot.get("current_capital") or 0),
                               hv["value"], weight)
        out[name]["basis"] = hv["basis"]
    return out, weight, why


async def equity_drift_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """목표 주식 비중을 계속 따라가는지 점검한다(콴텍·키움).

    **매매하지 않는다.** 상태만 보고 사람에게 알린다. 초과여도 강제 매도하지
    않는다 — 되돌릴 수 없는 조치는 사람 판단에 남긴다(슬롯 일일 손실 한도와
    같은 원칙). 초과 상태의 신규 매수 차단은 리밸런싱 경로에서 이미 걸린다.

    **상태가 바뀔 때만 보낸다.** 매일 같은 말을 보내면 사람은 그 알림을 안 보게
    되고, 정작 바뀌었을 때도 놓친다.
    """
    import json as _json

    import equity_drift as _ed

    now = _now_kst()
    if now.weekday() >= 5:
        return
    try:
        results, weight, why = await asyncio.to_thread(_equity_drift_snapshot)
    except Exception:
        log.warning("목표 비중 점검 실패", exc_info=True)
        return
    if not results:
        return

    key = _ed.state_key(results, weight)
    previous = None
    try:
        previous = _json.loads(
            EQUITY_DRIFT_STATE_FILE.read_text(encoding="utf-8")).get("key")
    except (OSError, ValueError):
        pass

    for name, r in sorted(results.items()):
        log.info("목표 비중 점검 %s: %s (%s)", name, r["detail"], r.get("basis", ""))
    if key == previous:
        return

    try:
        save_json_atomic(EQUITY_DRIFT_STATE_FILE,
                         {"key": key, "at": now.isoformat(timespec="seconds")})
    except OSError as e:
        log.warning("목표 비중 상태 저장 실패 — 다음에 또 알릴 수 있다: %s", e)

    text = _ed.format_report(results, weight, why)
    await _broadcast(ctx, text, what="목표 비중 알림", parse_mode="Markdown")


def _equity_block_line(budget: dict) -> str:
    """목표 비중 초과로 신규 매수를 막을 때의 한 줄. 아니면 빈 문자열.

    **초과와 현금 부족은 다르다.** 예산이 0이면 수량이 0이 되어 매수가 조용히
    사라지고 화면에는 "배정금액 부족"으로 뜬다 — 증상이지 원인이 아니다.
    """
    import emergency_response as _er
    import equity_drift as _ed

    # **긴급이 비중 초과보다 먼저다.** 둘 다 걸리면 더 급한 쪽을 이름으로
    # 불러야 한다 — "목표를 넘어서 안 산다"와 "시장이 무너져서 안 산다"는
    # 사람이 취할 다음 행동이 다르다.
    emg = (budget or {}).get("emergency")
    if emg and _er.blocks_new_buys(emg):
        detail = " · ".join(t["detail"] for t in emg.get("triggers") or [])
        if not detail:
            # held 상태(수집 끊김으로 판단 보류)면 트리거가 비어 있다 —
            # 사유 없는 차단 문구는 "왜 안 되지"를 만든다.
            detail = ("지표 미확보로 해제 판단 보류 중"
                      f"(미확보: {', '.join(emg.get('unknown') or []) or '알 수 없음'})")
        return (f"🚨 긴급({emg['level']}) — 신규 매수를 건너뜁니다"
                f"(기존 보유는 그대로 둡니다)\n   {detail}")

    drift = (budget or {}).get("drift")
    if not drift or not _ed.blocks_new_buys(drift):
        return ""
    return (f"⚖️ 주식 비중 {drift['current']*100:.1f}% > 목표 "
            f"{drift['target']*100:.0f}% — 신규 매수를 건너뜁니다"
            f"(기존 보유는 그대로 둡니다)")


@_authorized_cmd("/mode")
async def cmd_mode_report(update, ctx) -> None:
    """`/mode` — mode 판정 기록과 재질문으로 드러난 오분류."""
    import mode_log as _ml

    rows = await asyncio.to_thread(_ml.load, MODE_LOG_FILE)
    labeled = await asyncio.to_thread(_ml.label_reasks, rows)
    await update.message.reply_text(_ml.format_report(labeled))


# v3.64 — 파라미터 조정 창구 (실측된 값만)
#
# **표본이 없으면 바꿀 수 없다.** 승인해도 검증을 통과하지 못하면 반영되지
# 않는다 — 버튼은 근거가 아니다. 알림 주기·슬롯 비중처럼 판정할 분포가 없는
# 값은 애초에 목록에 없다(`param_registry` 상단 참조).


@_authorized_cmd("/파라미터")
async def cmd_params(update, ctx) -> None:
    """`/파라미터` — 지금 값과 실측 발동률. `/파라미터 <키> <값>` — 변경 제안."""
    import param_registry as _pr
    import param_store as _ps

    args = list(ctx.args or [])

    if not args:
        lines = ["⚙️ 조정 가능한 파라미터 (실측된 것만)", ""]
        for key, param in _pr.PARAMS.items():
            value, source = await asyncio.to_thread(_pr.active, key)
            sample = await asyncio.to_thread(param.sample)
            lines.append(f"[{key}]")
            lines.append("  " + _ps.describe(param, value, source, sample))
        lines.append("")
        lines.append("바꾸려면: /params <키> <값>  (또는 '파라미터 <키> <값>')")
        lines.append("검증을 통과해야만 반영됩니다 — 승인해도 통과 못 하면 그대로입니다.")
        # **Markdown을 쓰지 않는다.** 파라미터 키와 라벨에는 밑줄이 들어간다
        # (`emergency.kospi_drop`, `risk_on`). Markdown은 밑줄을 이탤릭 기호로
        # 먹어서 `risk_on`이 `riskon`으로 보이고, 짝이 안 맞는 순간부터 뒤쪽
        # 서식이 통째로 어긋난다 — 2026-09-01 첫 출력이 그랬다.
        await update.message.reply_text(NEWLINE.join(lines))
        return

    key = args[0]
    if key not in _pr.PARAMS:
        await update.message.reply_text(
            f"모르는 파라미터: {key} — /파라미터 로 목록을 보세요.")
        return
    if len(args) < 2:
        await update.message.reply_text(f"값이 없습니다: /params {key} <값>")
        return
    if len(args) > 2:
        # **여분을 조용히 버리지 않는다.** 한 메시지에 두 줄을 붙여 보내면
        # 텔레그램은 그것을 명령 하나로 넘긴다 — 뒤쪽 줄이 인자로 들어와
        # 통째로 무시되고, 사용자는 둘 다 처리된 줄 안다.
        # (2026-09-01: vix.stress가 그렇게 사라졌다.)
        await update.message.reply_text(
            "한 번에 하나씩만 바꿉니다." + NEWLINE
            + f"받은 것: {' '.join(args)}" + NEWLINE
            + f"처리하려면: /params {args[0]} {args[1]}" + NEWLINE
            + "여러 줄을 한 메시지로 보내면 뒤쪽이 인자로 들어가 무시됩니다.")
        return
    try:
        new_value = float(args[1])
    except ValueError:
        await update.message.reply_text(f"숫자가 아닙니다: {args[1]}")
        return

    param = _pr.PARAMS[key]
    sample = await asyncio.to_thread(param.sample)
    check = await asyncio.to_thread(_ps.validate, param, new_value, sample)
    current, source = await asyncio.to_thread(_pr.active, key)

    lines = [f"⚙️ {param.label}", "",
             f"  지금 {current}{param.unit} ({source})",
             f"  제안 {new_value}{param.unit}", ""]
    if not check.get("ok"):
        # **왜 안 되는지 그대로 말한다.** "실패"만 뜨면 다음에 또 같은 값을 넣는다.
        lines.append(f"⛔ 반영할 수 없습니다 — {check.get('reason')}")
        lines.append("")
        lines.append(param.note)
        await update.message.reply_text(NEWLINE.join(lines))
        return

    if check.get("per_year") is not None:
        lines.append(f"  검증 통과 · 표본 {check['n']}일 · 진입 연 {check['per_year']}회")
    elif check.get("up") is not None:
        lines.append(f"  검증 통과 · 표본 {check['n']}일 · "
                     f"상단 {check['up']}% · 하단 {check['down']}%")
    else:
        lines.append(f"  검증 통과 · 표본 {check['n']}일 · 발동 {check.get('coverage')}%")
    lines.append("")
    lines.append("승인하면 원장에 기록되고 그때부터 적용됩니다.")
    markup = InlineKeyboardMarkup([[
        InlineKeyboardButton("승인", callback_data=f"param:apply:{key}:{new_value}"),
        InlineKeyboardButton("취소", callback_data="param:cancel"),
    ]])
    await update.message.reply_text(NEWLINE.join(lines), reply_markup=markup)


@_authorized_cb("param")
async def handle_param_callback(update, ctx) -> None:
    """승인/취소. **승인해도 검증을 다시 통과해야 반영된다.**"""
    import param_registry as _pr
    import param_store as _ps

    query = update.callback_query
    uid = query.from_user.id
    parts = (query.data or "").split(":")
    await query.edit_message_reply_markup(reply_markup=None)
    if len(parts) < 2 or parts[1] == "cancel":
        await query.message.reply_text("취소했습니다. 값은 그대로입니다.")
        return
    try:
        key, new_value = parts[2], float(parts[3])
    except (IndexError, ValueError):
        await query.message.reply_text("승인 값을 읽지 못했습니다.")
        return
    if key not in _pr.PARAMS:
        await query.message.reply_text(f"모르는 파라미터: {key}")
        return

    param = _pr.PARAMS[key]
    # **더블탭 멱등성.** 버튼이 이미 처리된 뒤 또 눌리면(마크업 제거 전 연타)
    # 같은 값이 이력에 두 번 쌓인다 — 이력은 재현용이라 중복이 곧 오염이다.
    cur_value, _cur_src = await asyncio.to_thread(_pr.active, key)
    if cur_value == new_value:
        await query.message.reply_text(
            f"이미 반영되어 있습니다 — {param.label} = {new_value}{param.unit}")
        return
    path = _pr.ledger_file()
    try:
        ledger = await asyncio.to_thread(_ps.load, path)
    except Exception:
        # **깨진 원장을 빈 것으로 덮어쓰지 않는다.** 덮으면 이력이 사라진다.
        await query.message.reply_text("파라미터 원장을 읽지 못했습니다. 반영하지 않았습니다.")
        log.warning("파라미터 원장 읽기 실패 — 승인 중단", exc_info=True)
        return

    try:
        sample = await asyncio.to_thread(param.sample)
        # **지금 실제로 도는 값**을 넘긴다. 원장에 이전 항목이 없으면 코드
        # 초기값이 이전 값인데, 그걸 안 넘기면 기록에 None이 남아 나중에
        # "무엇을 무엇으로 바꿨는지"를 재현할 수 없다.
        cur_source = _cur_src
        ledger = _ps.approve(ledger, param, new_value, sample,
                             approved_at=_now_kst().strftime("%Y-%m-%d"),
                             by=str(uid), note="텔레그램 승인",
                             previous=cur_value, previous_source=cur_source)
        await asyncio.to_thread(_ps.save, path, ledger)
    except ValueError as e:
        await query.message.reply_text(f"⛔ 반영하지 않았습니다 — {e}")
        log.warning("파라미터 승인 거부: %s", e)
        return
    except Exception:
        await query.message.reply_text("반영 중 오류가 났습니다. 값은 그대로입니다.")
        log.warning("파라미터 승인 실패", exc_info=True)
        return

    entry = ledger["active"][key]
    await query.message.reply_text(
        f"✅ {param.label}: {entry.get('previous')} → {entry['value']}{param.unit}"
        + NEWLINE + f"표본 {entry['n']}일 · 기록 {entry['approved_at']}")
    log.info("파라미터 변경 user=%s %s: %s → %s", uid, key,
             entry.get("previous"), entry["value"])


# v3.64 — 시장 급락 긴급 대응
#
# 계획서 원안(VKOSPI 20/30 · 코스피 5일 −7%)을 그대로 붙이면 **절반의 날에**
# "전 포지션 50% 축소"가 발동한다(2026-09-01 실측 48.6%). 실측 분포로 다시
# 잡았다: VKOSPI p90(77.8) 진입 연 1.9회 · 코스피 5일 p1(−15%) 진입 연 2.1회.
EMERGENCY_INTERVAL_SEC = 60 * 30
EMERGENCY_STATE_FILE = REBALANCE_FLAG_DIR / "emergency_state.json"


def _emergency_now() -> dict:
    """지금 긴급 상태(캐시만 읽는다 — 네트워크 없음).

    **매수 경로에서 불린다.** 여기서 네트워크를 쓰면 외부가 느려질 때 매수가
    같이 멈추고, 그 원인이 '긴급'으로 보인다.
    """
    import json as _json

    import emergency_response as _er

    try:
        import proxy_indicators as _pi

        vk, _as_of = _pi._vkospi_latest()
        closes, _ = _pi._kospi_series()
        fresh = _er.assess(vk, closes)
    except Exception:
        log.warning("긴급 상태 판정 실패 — 정상으로 두지 않고 미확보로 남긴다",
                    exc_info=True)
        fresh = _er.assess(None, None)
    # **수집이 끊겼다고 차단이 조용히 풀리면 안 된다.** 새 판정이 미확보뿐인
    # '정상'이면 저장된 경보 상태를 유지한다(2026-09-01 리뷰에서 발견).
    saved_level = None
    try:
        saved_level = _json.loads(
            EMERGENCY_STATE_FILE.read_text(encoding="utf-8")).get("level")
    except (OSError, ValueError):
        pass
    return _er.effective(fresh, saved_level)


async def emergency_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """긴급 상태를 감시하고 **상태가 바뀔 때만** 알린다.

    경보 구간은 실측 평균 13.7일 이어진다 — 매일 보내면 2주 내내 같은 말이
    오고, 그러면 사람은 그 알림을 안 보게 된다.

    **아무것도 팔지 않는다.** 자동 조치는 신규 매수 차단뿐이고, 매도·현금
    전환은 알림으로 제안만 한다.
    """
    import json as _json

    import emergency_response as _er

    now = _now_kst()
    assessment = await asyncio.to_thread(_emergency_now)
    key = _er.state_key(assessment)

    previous_level = _er.NORMAL
    previous_key = None
    try:
        saved = _json.loads(EMERGENCY_STATE_FILE.read_text(encoding="utf-8"))
        previous_level = saved.get("level") or _er.NORMAL
        previous_key = saved.get("key")
    except (OSError, ValueError):
        pass

    kind = _er.transition(previous_level, assessment)
    # **key가 같으면 무조건 침묵한다.** 직전 턴과 관측 상태가 동일하면 그 턴이
    # 이미 알렸다. 처음엔 `kind is None`일 때만 침묵했는데, hold는 매 턴
    # kind가 나오므로 수집이 끊긴 동안 30분마다 「판단 보류」가 갔다 —
    # 2026-09-01 재확인(시나리오 재생)에서 발견. 내가 1시간 전에 넣은 코드다.
    if key == previous_key:
        return

    # hold(경보 중 미확보)는 **이전 단계를 유지**한 채 저장한다 — 여기서
    # '정상'을 써버리면 다음 턴의 transition이 이미 해제된 걸로 알게 된다.
    level_to_save = previous_level if kind == "hold" else assessment["level"]
    try:
        save_json_atomic(EMERGENCY_STATE_FILE,
                         {"level": level_to_save, "key": key,
                          "at": now.isoformat(timespec="seconds")})
    except OSError:
        log.warning("긴급 상태 저장 실패 — 같은 알림이 또 갈 수 있다", exc_info=True)

    if kind is None:
        # 단계는 그대로인데 트리거 구성이 바뀐 경우(예: 급락이 빠지고 VKOSPI만
        # 남음). 상태 파일만 갱신하고 조용히 넘어간다 — 사람이 취할 행동이
        # 달라지지 않는다.
        log.info("긴급 상태 구성 변경 %s → %s", previous_key, key)
        return

    text = _er.format_alert(assessment, kind=kind, previous=previous_level)
    log.warning("긴급 상태 %s: %s", kind, key)
    await _broadcast(ctx, text, what="긴급 알림")


# v3.64 — VKOSPI 임계값 분기 재측정 (승인형)
#
# **자동 갱신은 재보고 기각했다.** 롤링 백분위로 임계값이 값을 따라 올라가면
# 407일 기준 상단 90.4% · 하단 0.0% · 밴드 전환 1회 — 지금 막 고친 "죽은 가지"로
# 되돌아간다. 게다가 임계값이 조용히 바뀌면 과거 판단을 재현할 수 없다.
# 그래서 재측정만 자동이고, 반영은 사람이 누른다.
VKOSPI_REVIEW_INTERVAL_SEC = 60 * 60 * 24
VKOSPI_REVIEW_SAMPLE_DAYS = 365
# 재측정 잡과 승인 콜백이 **같은 원장을 읽고-고치고-쓴다.** 콜백은 저장 전에
# await(스냅샷 계산)를 지나므로 그 사이 잡이 끼어들면 마지막 쓰기가 이긴다 —
# pending 소거나 승인 항목이 조용히 사라질 수 있다. 드물지만 원장은 이력이
# 전부라 잃으면 복구가 없다.
_VKOSPI_LEDGER_LOCK = asyncio.Lock()


def _vkospi_review_snapshot() -> tuple[dict, list, float, float]:
    """(재측정 결과, 표본, 현재상단, 현재하단). **네트워크를 쓰지 않는다.**

    수집은 `market_data_collector`가 따로 한다. 여기서 수집까지 하면 잡이
    네트워크에 묶여, 실패가 '재측정 안 함'으로 조용히 굳는다.
    """
    import json as _json

    import kium_bot as _kb
    import price_sanity as _ps
    import vkospi_threshold_review as _vtr

    files = sorted((_ps._cache_root() / "indices").glob("market_index_VKOSPI_*.json"))
    if not files:
        return {}, [], 0.0, 0.0
    payload = _json.loads(files[-1].read_text(encoding="utf-8"))
    closes = [float(c) for c in (payload.get("series") or {}).get("close") or []]
    closes = closes[-VKOSPI_REVIEW_SAMPLE_DAYS:]
    hi, lo, _src = _kb.active_thresholds()
    rev = _vtr.review(closes, current_high=hi, current_low=lo)
    return rev, closes, hi, lo


async def vkospi_threshold_review_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """분기마다 VKOSPI 임계값을 다시 재고, 필요하면 승인 버튼과 함께 알린다.

    **`keep`이면 아무 말도 하지 않는다.** 분기마다 "이상 없음"을 보내면 그
    알림은 읽히지 않게 되고, 정작 깨졌을 때도 놓친다.
    """
    await _VKOSPI_LEDGER_LOCK.acquire()
    try:
        return await _vkospi_review_locked(ctx)
    finally:
        _VKOSPI_LEDGER_LOCK.release()


async def _vkospi_review_locked(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    import kium_bot as _kb
    import vkospi_threshold_review as _vtr

    try:
        ledger = (_vtr.load_ledger(_kb.VKOSPI_LEDGER_FILE)
                  if _kb.VKOSPI_LEDGER_FILE.exists()
                  else {"active": None, "history": [], "pending": None})
    except Exception:
        # **깨진 원장을 빈 것으로 덮어쓰지 않는다.** 덮어쓰면 승인 이력이
        # 사라지고 아무도 모르게 코드 초기값으로 되돌아간다.
        log.warning("VKOSPI 임계값 원장을 읽지 못했다 — 재측정을 건너뛴다",
                    exc_info=True)
        return

    now = _now_kst()
    today = now.strftime("%Y-%m-%d")
    pending = ledger.get("pending")
    due = _vtr.due_for_review(ledger, today=today)
    if not due and not _vtr.needs_push(pending, today=today):
        return

    try:
        rev, closes, hi, lo = await asyncio.to_thread(_vkospi_review_snapshot)
    except Exception:
        log.warning("VKOSPI 임계값 재측정 실패", exc_info=True)
        return
    if not rev or not closes:
        log.warning("VKOSPI 캐시가 없어 재측정하지 못했다 — "
                    "`vkospi_calibrate.py --collect 365` 필요")
        return

    ledger["last_reviewed_at"] = today
    if rev["verdict"] == "keep":
        ledger["pending"] = None
        log.info("VKOSPI 임계값 재측정 %s — 유지 (>%s/<%s · 상단 %s%% 하단 %s%%)",
                 today, hi, lo, rev["current"].get("above_pct"),
                 rev["current"].get("below_pct"))
        try:
            _vtr.save_ledger(_kb.VKOSPI_LEDGER_FILE, ledger)
        except OSError:
            log.warning("VKOSPI 원장 저장 실패", exc_info=True)
        return

    sug = rev.get("suggested") or {}
    pushes = list((pending or {}).get("pushes") or []) if pending else []
    pushes.append(today)
    ledger["pending"] = {"high": sug.get("high"), "low": sug.get("low"),
                         "verdict": rev["verdict"], "pushes": pushes,
                         "n": rev.get("n")}
    try:
        _vtr.save_ledger(_kb.VKOSPI_LEDGER_FILE, ledger)
    except OSError:
        log.warning("VKOSPI 원장 저장 실패 — 다음에 또 알릴 수 있다", exc_info=True)

    text = _vtr.format_proposal(rev, current_high=hi, current_low=lo)
    markup = None
    can_apply = bool(sug.get("check", {}).get("ok"))
    if can_apply:
        markup = InlineKeyboardMarkup([[
            InlineKeyboardButton(
                f"승인 · >{sug['high']} / <{sug['low']}",
                callback_data=f"vkospi_th:apply:{sug['high']}:{sug['low']}"),
            InlineKeyboardButton("유지", callback_data="vkospi_th:keep"),
        ]])
    await _broadcast(ctx, text, what="VKOSPI 임계값 알림", reply_markup=markup)


@_authorized_cb("vkospi_th")
async def handle_vkospi_threshold_callback(update, ctx) -> None:
    """승인/유지 버튼. **승인해도 검증을 다시 통과해야 반영된다.**

    사람이 누른 버튼은 근거가 아니다 — 죽은 가지를 만드는 값이면 거부한다.
    """
    query = update.callback_query
    uid = query.from_user.id
    parts = (query.data or "").split(":")
    action = parts[1] if len(parts) > 1 else ""
    await query.edit_message_reply_markup(reply_markup=None)

    async with _VKOSPI_LEDGER_LOCK:
        await _vkospi_apply_locked(query, uid, action, parts)


async def _vkospi_apply_locked(query, uid, action, parts) -> None:
    import kium_bot as _kb
    import vkospi_threshold_review as _vtr

    try:
        ledger = _vtr.load_ledger(_kb.VKOSPI_LEDGER_FILE)
    except Exception:
        await query.message.reply_text(
            "임계값 원장을 읽지 못했습니다. 반영하지 않았습니다.")
        log.warning("VKOSPI 원장 읽기 실패 — 승인 중단", exc_info=True)
        return

    if action == "keep":
        ledger["pending"] = None
        try:
            _vtr.save_ledger(_kb.VKOSPI_LEDGER_FILE, ledger)
        except OSError:
            log.warning("VKOSPI 원장 저장 실패", exc_info=True)
        hi, lo, src = _kb.active_thresholds()
        await query.message.reply_text(
            f"⏭ 임계값을 유지합니다 — >{hi} / <{lo} ({src})")
        return

    try:
        high, low = float(parts[2]), float(parts[3])
    except (IndexError, ValueError):
        await query.message.reply_text("승인 값을 읽지 못했습니다.")
        return

    try:
        _rev, closes, cur_hi, cur_lo = await asyncio.to_thread(
            _vkospi_review_snapshot)
        if (cur_hi, cur_lo) == (high, low):
            # 더블탭 멱등성 — 파라미터 창구와 같은 이유(이력 오염 방지).
            await query.message.reply_text(
                f"이미 반영되어 있습니다 — >{high} / <{low}")
            return
        ledger = _vtr.approve(ledger, high=high, low=low, values=closes,
                              approved_at=_now_kst().strftime("%Y-%m-%d"),
                              by=str(uid), note="분기 재측정 승인")
        _vtr.save_ledger(_kb.VKOSPI_LEDGER_FILE, ledger)
    except ValueError as e:
        # 검증 거부. **무엇이 왜 거부됐는지 그대로 말한다.**
        await query.message.reply_text(f"⛔ 반영하지 않았습니다 — {e}")
        log.warning("VKOSPI 임계값 승인 거부: %s", e)
        return
    except Exception:
        await query.message.reply_text("반영 중 오류가 났습니다. 값은 그대로입니다.")
        log.warning("VKOSPI 임계값 승인 실패", exc_info=True)
        return

    entry = ledger["active"]
    await query.message.reply_text(
        f"✅ 임계값을 바꿨습니다 — >{high} / <{low}\n"
        f"이전 >{cur_hi} / <{cur_lo} · 표본 {entry['n']}일 · "
        f"상단 {entry['above_pct']}% · 하단 {entry['below_pct']}%\n"
        f"_다음 재측정은 {_vtr.REVIEW_EVERY_DAYS}일 뒤입니다._",
        parse_mode="Markdown")
    log.info("VKOSPI 임계값 변경 user=%s: >%s/<%s (이전 >%s/<%s)",
             uid, high, low, cur_hi, cur_lo)


# v3.61 — IPO 상장일 결과 정산 (매주 평일 1회 검사)
IPO_SETTLE_INTERVAL_SEC = 60 * 60 * 12


async def ipo_settle_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """상장일이 지난 IPO 기록의 수익률을 채운다.

    **지금까지 아무것도 `ipo_close`를 부르지 않았다.** 상장일이 지나도 수익률이
    비어 있어, 매력지수 등급이 맞았는지 확인할 방법이 없었다.

    **이 정산에는 배정수량이 필요 없다.** 등급 검증이 묻는 것은 "등급이 높은
    종목이 상장일에 더 올랐는가"이고, 그건 수익률만 있으면 답이 나온다.
    배정을 몰라서 못 하는 일과 배정 없이도 할 수 있는 일을 구분한다.
    """
    import ipo_settlement as _is
    import price_sanity as _ps

    try:
        records = await asyncio.to_thread(_pdb.ipo_list)
    except Exception:
        log.warning("IPO 기록 조회 실패", exc_info=True)
        return
    if not records:
        return

    strategy = _is.current_strategy()
    today = _now_kst().strftime("%Y%m%d")
    calendar = await asyncio.to_thread(_ps.trading_calendar)
    due = _is.due_for_close(records, today, strategy, calendar)
    if not due:
        return

    log.info("IPO 정산 대상 %d건 (전략 %s)", len(due), strategy)
    lines = []
    for rec in due:
        name = str(rec.get("name") or "")
        listing = str(rec.get("listing_date") or "")
        try:
            import invest_bot as _ib
            hit = await asyncio.to_thread(_ib.resolve_ticker, name)
        except Exception:
            hit = None
        if not hit:
            # **상장 직후에는 종목코드가 아직 매핑에 없을 수 있다.** 다음 회차에
            # 다시 시도한다 — 못 찾았다고 기록을 닫지 않는다.
            log.info("IPO 정산 보류: %s 종목코드 미확인", name)
            continue
        ticker = hit[0] if isinstance(hit, (tuple, list)) else str(hit)
        payload = await asyncio.to_thread(_load_ohlcv_payload, ticker)
        picked = _is.exit_price_from_ohlcv(payload, listing, strategy)
        if not picked.get("price"):
            log.info("IPO 정산 보류: %s %s 기준가 미확보", name, picked.get("basis"))
            continue
        try:
            closed = await asyncio.to_thread(
                _pdb.ipo_close, name, float(picked["price"]))
        except Exception:
            log.warning("IPO 정산 기록 실패 %s", name, exc_info=True)
            continue
        if not closed:
            continue
        ret = closed.get("return_pct")
        lines.append(f"🏁 [{rec.get('grade','?')}] {name} "
                     + (f"{ret:+.1f}%" if ret is not None else "수익률 미상")
                     + f" · {picked['basis']} {picked['price']:,.0f}원")
        log.info("IPO 정산: %s ret=%s", name, ret)

    if not lines:
        return
    text = (f"🏁 *IPO 상장 결과* (전략 {strategy})\n\n" + "\n".join(lines)
            + "\n\n_배정수량과 무관한 공모가 대비 수익률입니다._")
    await _broadcast(ctx, text, what="IPO 정산 알림", parse_mode="Markdown")


def _load_ohlcv_payload(ticker: str) -> dict:
    """일봉 캐시 원본(고가까지 필요해 `load_series`로는 부족하다)."""
    import json as _json

    import price_sanity as _ps
    try:
        files = sorted((_ps._cache_root() / "ohlcv").glob(f"{ticker}_*.json"))
    except OSError:
        return {}
    for path in reversed(files):
        try:
            return _json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
    return {}


# v3.62 — 대리 지표 시계열 적재 (나우캐스팅 가중치를 나중에 정하기 위한 원자료)
INDICATOR_LOG_INTERVAL_SEC = 60 * 60 * 2      # 2시간마다 검사(적재는 하루 1회)
INDICATOR_LOG_HOUR = 16                        # 장 마감 후에 찍는다


async def indicator_log_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """대리 지표 스냅샷을 하루 한 줄씩 쌓는다.

    **가중치를 정하지 않는다.** 2026-08-31 점검에서 나우캐스팅 가중치를 실증으로
    정하려면 지표 시계열·국면 정답·전환 횟수 셋이 필요한데 전부 없었다. 특히
    지표는 **저장조차 하지 않아 시계가 안 돌고 있었다.** 이 잡은 그 시계를
    시작할 뿐이다.

    장 마감(16시) 뒤에 찍어 하루 한 값으로 고정한다. 봇이 하루에 여러 번
    재시작해도 `indicator_log.append`가 같은 날을 건너뛴다.
    """
    import indicator_log as _il

    now = _now_kst()
    if now.weekday() >= 5 or now.hour < INDICATOR_LOG_HOUR:
        return
    day = now.strftime("%Y%m%d")
    try:
        # `record`는 키워드 전용 인자다 — 위치로 넘기면 TypeError가 난다.
        row = await asyncio.to_thread(
            _il.record, day, recorded_at=now.isoformat(timespec="seconds"))
    except Exception:
        log.warning("지표 시계열 적재 실패", exc_info=True)
        return
    if row is None:
        return
    got, total = row.get("n_available"), row.get("n_total")
    if row.get("missing"):
        # **미확보를 조용히 넘기지 않는다.** 특정 지표가 계속 비면 그 지표에
        # 가중치를 줄 수 없고, 그 사실을 나중이 아니라 지금 알아야 한다.
        log.warning("지표 시계열 %s — %s/%s 확보 · 미확보 %s",
                    day, got, total, ", ".join(row["missing"]))
    else:
        log.info("지표 시계열 %s — %s/%s 확보", day, got, total)


IDLE_CASH_SLOT = idle_cash.PARK_SLOT
IDLE_CASH_INTERVAL_SEC = 60 * 60 * 4     # 장중 4시간 간격(하루 2회 남짓)


async def idle_cash_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """IPO 슬롯 유휴 자본을 단기통안채로 파킹/현금화 (평일 09:30~15:00).

    2026-08-29 실측: IPO 슬롯 2,000만원이 개설(05-10) 이후 **3.5개월간 거래 0건**
    이었다. 슬롯 자본은 성과 집계에 잡히는데 수익은 0이라, 유휴 자본이 전체
    수익률을 구조적으로 끌어내린다. IPO는 간헐적이므로 이 상태가 기본값이 된다.

    판단은 `idle_cash`(순수)가 하고 여기서는 상태를 모아 넘기고 결과를 실행만
    한다. 청약 일정은 **DART 보강 없이** 38·KIND 목록만 쓴다 — 필요한 것은
    날짜뿐이라 종목당 문서 3건을 받을 이유가 없다.
    """
    now = _now_kst()
    if now.weekday() >= 5:
        return
    start = now.replace(hour=9, minute=30, second=0, microsecond=0)
    end = now.replace(hour=15, minute=0, second=0, microsecond=0)
    if not (start <= now <= end):
        return

    try:
        # 쓰기가 private API로 가므로 읽기도 같은 쪽에서 한다 — 직접 DB를 읽으면
        # 낡은 WAL 인덱스로 방금 산 파킹을 못 보고 또 살 수 있다(2026-10-28)
        slots = await asyncio.to_thread(_list_runtime_paper_slots)
        slot = next((s for s in slots if s.get("name") == IDLE_CASH_SLOT), None)
        if slot is None:
            return
        positions = await asyncio.to_thread(_list_runtime_paper_positions, slot["id"])
        parked = next((p for p in positions
                       if str(p.get("ticker")) == idle_cash.PARK_TICKER), None)
        parked_qty = int(parked["quantity"]) if parked else 0

        items = await asyncio.to_thread(fetch_ipo_schedule, 30)
        subs = [it.sub_start for it in items]

        price = None
        if parked_qty == 0:
            price = await asyncio.to_thread(
                _get_execution_price, idle_cash.PARK_TICKER)

        plan = idle_cash.plan_idle_action(
            parked_qty=parked_qty,
            cash=float(slot.get("current_capital") or 0),
            subscriptions=subs,
            today=now.date(),
            price=price,
        )
    except Exception:
        log.warning("유휴 자본 판단 실패", exc_info=True)
        return

    if plan["action"] == "hold":
        # **데이터 때문에 못 움직이는 것은 debug에 묻으면 안 된다.** 2026-08-31:
        # 청약일 미확정을 "못 읽음"으로 세는 버그로 2,000만원이 계속 유휴 상태였는데,
        # 사유가 debug 로그에만 있어 이틀 동안 아무도 몰랐다.
        if idle_cash.unreadable_subscriptions(subs):
            log.warning("유휴 자본 보류(데이터 문제): %s", plan["reason"])
        else:
            # 4시간마다 도는 잡이라 장중 2회다 — INFO로 남겨도 소음이 아니고,
            # **왜 계속 현금인지**를 로그만 보고 알 수 있어야 한다(2026-08-31:
            # 파킹이 안 되는 이유를 debug 때문에 확인할 수 없었다).
            log.info("유휴 자본 보류: %s", plan["reason"])
        return

    # 매도 시점의 체결가는 따로 받는다(판단은 수량만 정한다).
    exec_price = price
    if plan["action"] == "sell":
        exec_price = await asyncio.to_thread(
            _get_realtime_price, idle_cash.PARK_TICKER)
    if not exec_price or exec_price <= 0:
        log.warning("유휴 자본: %s 시세 미확보 — 실행 보류", idle_cash.PARK_TICKER)
        return

    notes = f"[AUTO] 유휴자본 {plan['action']} — {plan['reason']}"
    try:
        await _paper_write(
            _pdb.record_buy if plan["action"] == "buy" else _pdb.record_sell,
            caller="telegram-idle-cash",
            action=plan["action"],
            slot_id=int(slot["id"]),
            # 식별자가 빠져 있어 이 경로는 호출되면 TypeError로 죽었다(2026-10-28)
            actor_id="idle-cash-policy",
            source_event_id=now.strftime("%Y%m%dT%H%M"),
            item_key=f"park-{plan['action']}",
            ticker=idle_cash.PARK_TICKER,
            name=idle_cash.PARK_NAME,
            quantity=plan["qty"],
            price=float(exec_price),
            notes=notes,
            user_approved=False,
            policy_approved=True,
        )
    except Exception:
        log.warning("유휴 자본 실행 실패", exc_info=True)
        return

    text = idle_cash.format_plan(plan, slot=IDLE_CASH_SLOT)
    log.info("유휴 자본: %s @ %s원", text, f"{exec_price:,.0f}")
    await _broadcast(ctx, f"💤 {text}\n체결가 {exec_price:,.0f}원", what="유휴 자본 알림")


async def intraday_monitor_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """평일 09:05~15:30 사이 5분 간격으로 실행.

    전 슬롯 보유 포지션을 네이버 실시간 현재가(pykrx 폴백)로 체크,
    exit_rules.should_exit 판정(급락 하드스톱/손절선/익절선/트레일링)으로
    자동 청산 + 텔레그램 알림. 트레일링 피크는 json 캐시로 재시작에도 유지.
    장외 시간대에는 즉시 리턴.
    """
    now = _now_kst()  # v3.46 — 서버 타임존 무관 KST 게이트

    # 평일(월~금)만
    if now.weekday() >= 5:
        return

    market_open = now.replace(hour=9, minute=5, second=0, microsecond=0)
    market_close = now.replace(hour=15, minute=30, second=0, microsecond=0)
    if not (market_open <= now <= market_close):
        return

    # v3.50 — 대기 주문 먼저. 보유 포지션이 없어도 체결해야 하므로 아래 조기 반환보다 앞에 둔다.
    pending_alerts: list[str] = []
    try:
        pending_alerts = await _drain_pending_orders(ctx, now)
    except Exception as exc:  # noqa: BLE001
        log.warning("대기 주문 처리 실패: %s", exc)

    positions = await asyncio.to_thread(_list_runtime_paper_positions)
    if not positions:
        if pending_alerts:
            await _broadcast(ctx, "\n\n".join(pending_alerts), what="대기 주문 알림",
                             parse_mode="Markdown")
        return

    log.info(
        f"🔍 장 중 모니터 — {len(positions)}개 포지션 체크 ({now.strftime('%H:%M')})"
    )

    state = _load_intraday_state()
    peaks, last_px = state["peaks"], state["px"]
    live_keys: set = set()
    alerts: list[str] = list(pending_alerts)

    # v3.45 — 유효 포지션 시세 병렬 조회(네이버 1차) / v3.46 — 시세원 건강 감시
    valid = [
        p for p in positions if int(p["quantity"]) > 0 and float(p["avg_price"]) > 0
    ]
    naver_prices = await asyncio.gather(
        *(asyncio.to_thread(_get_naver_price, p["ticker"]) for p in valid)
    )
    n_naver_ok = sum(1 for x in naver_prices if x)
    raw_prices = list(naver_prices)
    for i, (p, nv) in enumerate(zip(valid, naver_prices)):
        if not nv:  # 네이버 실패분만 pykrx 폴백 (시간 제한 — 멈추면 이번 사이클은 모름)
            raw_prices[i] = await _pykrx_price_guarded(p["ticker"])

    streak, warn = exit_rules.naver_health(
        n_naver_ok, len(valid), int(state.get("naver_streak") or 0)
    )
    if warn:
        alerts_health = (
            f"⚠️ *실시간 시세원 이상* — 네이버 시세가 {streak}사이클 연속 전멸, "
            f"pykrx 종가 폴백으로 동작 중입니다(손절 실행 지연 재발 위험). "
            f"네트워크/API 응답 형식을 확인하세요."
        )
    else:
        alerts_health = None
    if n_naver_ok < len(valid):
        log.info(
            f"  시세원: 네이버 {n_naver_ok}/{len(valid)} 성공 "
            f"(전멸 연속 {streak}회)"
        )

    new_px: dict[str, float] = {}
    cycle_id = now.strftime("%Y%m%dT%H%M")
    for position_index, (pos, raw_price) in enumerate(zip(valid, raw_prices)):
        ticker = pos["ticker"]
        qty = int(pos["quantity"])
        avg_price = float(pos["avg_price"])
        slot_id = int(pos["slot_id"])
        slot_name = pos.get("slot_name", "?")
        name = pos.get("name") or ticker

        # v3.45 — 오호가 방어: 직전 폴링가 대비 급변 시 pykrx 교차확인
        cur_price = await _confirm_price_off_loop(
            raw_price, last_px.get(ticker), ticker)
        if cur_price is None:
            if raw_price:
                log.warning(
                    f"  {ticker}: 의심 틱 {raw_price:,.0f}원 "
                    f"(직전 {last_px.get(ticker)}) — 이번 사이클 스킵"
                )
            else:
                log.debug(f"  {ticker}: 가격 조회 실패 — 스킵")
            key = exit_rules.peak_key(slot_id, ticker, avg_price)
            if key in peaks:
                live_keys.add(key)  # 조회 실패해도 피크 유지
            continue
        new_px[ticker] = cur_price

        pnl_pct = (cur_price - avg_price) / avg_price
        key = exit_rules.peak_key(slot_id, ticker, avg_price)
        peak = exit_rules.update_peak(peaks, key, pnl_pct)
        verdict = exit_rules.should_exit(pnl_pct, peak)

        if verdict is None:
            live_keys.add(key)
            continue

        action, reason = verdict
        emoji = "🚨" if action == "손절" else "🎯"
        try:
            notes = f"{action} 자동청산[{reason}] ({pnl_pct*100:.1f}%)"
            await _paper_sell(
                _pdb.record_sell,
                caller="telegram-intraday",
                slot_id=slot_id,
                actor_id="intraday-policy",
                source_event_id=cycle_id,
                item_key=f"position-{position_index}",
                ticker=ticker,
                quantity=qty,
                price=cur_price,
                notes=notes,
                user_approved=False,
                policy_approved=True,
            )
            log.info(
                f"{emoji} {action}청산[{reason}] {ticker} [{slot_name}] "
                f"{pnl_pct*100:.1f}% @ {cur_price:,.0f}원"
            )
            alerts.append(
                f"{emoji} *{action}청산* ({reason}) {name} ({ticker}) [{slot_name}]\n"
                f"  평균가 {avg_price:,.0f} → {cur_price:,.0f}원 "
                f"({pnl_pct*100:+.1f}%) | {qty}주 전량"
            )
        except Exception as e:
            log.warning(f"{action} 기록 실패 {ticker}: {e}")
            live_keys.add(key)  # 청산 실패 → 피크 유지

    if alerts_health:
        alerts.append(alerts_health)

    # v3.48 — 슬롯 일일 손실 한도. 청산은 하지 않고 신규 매수만 막는다.
    # 판정·상태 저장은 여기(장중 모니터)가 소유하고, 매수 경로는 상태만 읽는다.
    try:
        import slot_hard_stop
        _, _, fresh_stops = await asyncio.to_thread(slot_hard_stop.check_and_record)
        stop_alert = slot_hard_stop.format_alert(fresh_stops)
        if stop_alert:
            alerts.append(stop_alert)
    except Exception as exc:  # noqa: BLE001
        log.warning("슬롯 일일 한도 점검 실패: %s", exc)

    _save_intraday_state(
        {
            "peaks": exit_rules.prune_peaks(peaks, live_keys),
            "px": new_px,
            "naver_streak": streak,
        }
    )

    if alerts:
        # 손절·익절 알림은 종목명이 그대로 들어간다 — 서식이 거절돼도 평문으로 간다.
        await _broadcast(ctx, "\n\n".join(alerts), what="모니터 알림",
                         parse_mode="Markdown")


async def technical_signal_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """평일 09:00~15:30, 1시간 간격. 핵심 자산배분 워치리스트 기술적 신호 푸시.

    signal_bot.scan() (1시간봉 yfinance) → actionable 신호만 추출.
    같은 (종목·전략·액션) 신호는 당일 1회만 전송(멱등, signal_last.json).
    장외/주말 즉시 리턴. 실주문 없음 — 알림만.
    """
    now = _now_kst()  # v3.46 — 서버 타임존 무관 KST 게이트
    if now.weekday() >= 5:
        return
    open_t = now.replace(
        hour=SIGNAL_OPEN_HOUR, minute=SIGNAL_OPEN_MIN, second=0, microsecond=0
    )
    close_t = now.replace(
        hour=SIGNAL_CLOSE_HOUR, minute=SIGNAL_CLOSE_MIN, second=0, microsecond=0
    )
    if not (open_t <= now <= close_t):
        return

    try:
        _msg, sigs = await asyncio.to_thread(signal_bot.run)
    except Exception as e:
        log.warning(f"기술적 신호 스캔 실패: {e}")
        return
    if not sigs:
        return

    # 멱등: 당일 이미 보낸 신호 키 제외 (signal_bot 순수 함수 사용)
    today = now.strftime("%Y-%m-%d")
    sent = signal_bot.load_sent_keys(_SIGNAL_DEDUP_PATH, today)
    fresh, sent = signal_bot.filter_new_signals(sigs, sent)
    if not fresh:
        return
    signal_bot.save_sent_keys(_SIGNAL_DEDUP_PATH, today, sent)

    msg = signal_bot.format_signals(fresh)
    if not msg:
        return
    log.info(f"📡 기술적 신호 {len(fresh)}건 푸시 ({now.strftime('%H:%M')})")
    await _broadcast(ctx, msg, what="신호 알림", parse_mode="Markdown")


# ─── v3.43 봇작업 예약(action_schedule) 실행 인프라 ────


def _run_action(action: str, *, seen_sink=None) -> str:
    """예약 액션 키 → 실제 봇 실행 결과 메시지.

    `seen_sink`는 뉴스 계열의 "본 기사" 기록을 호출자에게 미룬다 — 전송이 성공한
    뒤에 확정하려는 것이다(`action_dispatch_job`).
    """
    if action == "news":
        return news_run(seen_sink=seen_sink)[0] or "신규 기사 없음"
    if action == "hana_news":  # v3.47 키워드 뉴스(하나은행 3건)
        from news_bot import run_keyword

        return (run_keyword("하나은행", 3, seen_sink=seen_sink)[0]
                or "신규 하나은행 기사 없음")
    if action == "signal":
        return signal_bot.run()[0] or "현재 actionable 신호 없음"
    if action == "ipo":
        return ipo_run(action="scan")[0]
    if action == "quant":
        return quant_run(action="phase")[0]
    if action == "performance":
        # v3.46 — 리포트 생성 시 성과 스냅샷도 적재(EWMA 평활·추세 입력 누적)
        try:
            import paper_db as _pdb_perf

            _stats = _pdb_perf.performance_stats()
            try:
                _panalytics.record_snapshot(_stats)
            except Exception as _e:
                log.warning(f"성과 스냅샷 적재 실패 — 리포트는 계속: {_e}")
            return _panalytics.format_report(_stats)
        except Exception:
            return _panalytics.report()
    return f"알 수 없는 액션: {action}"


# 코드에 등록된 시스템 고정 작업(JobQueue) — 목록에 함께 표시(읽기 전용)
#
# **`_register_jobs`가 등록하는 잡과 1:1이다**(잡 이름 → 한 줄 설명). 예전 목록은 손으로
# 적은 6줄이었는데 장중 모니터가 "30분"(실제 5분)으로 남아 있었고 뒤에 생긴 잡 7개가
# 빠져 있었다. 이제 등록과 설명이 어긋나면 테스트가 잡는다
# (`test_tg_jobs.py::test_every_registered_job_is_described_to_the_user`).
_JOB_DESCRIPTIONS = {
    "schedule_notifier":
        f"일정 리마인더 알림 · {NOTIFY_INTERVAL_SEC}초 검사",
    "quant_rebalance":
        f"월간 콴텍 리밸런싱 추천 · 매월 첫 영업일 {REBALANCE_HOUR:02d}:{REBALANCE_MINUTE:02d}"
        " (하루 1회 검사)",
    "kium_weekly_scan":
        f"주간 스캔(키움 모멘텀) · 매주 월 {KIUM_SCAN_HOUR:02d}:{KIUM_SCAN_MINUTE:02d}",
    "ipo_weekly_scan":
        f"주간 스캔(IPO 매력지수) · 매주 월 {IPO_SCAN_HOUR:02d}:{IPO_SCAN_MINUTE:02d}",
    "intraday_monitor":
        "장중 손절·익절 모니터(paper) · 평일 09:05~15:30 "
        f"{INTRADAY_MONITOR_INTERVAL_SEC // 60}분",
    "indicator_log":
        f"대리 지표 시계열 적재 · 평일 {INDICATOR_LOG_HOUR}시 이후 하루 1회",
    "ipo_settle":
        f"IPO 상장 결과 정산 · {IPO_SETTLE_INTERVAL_SEC // 3600}시간마다 검사",
    "equity_drift":
        f"목표 주식 비중 점검({'·'.join(EQUITY_DRIFT_SLOTS)}) · "
        f"{EQUITY_DRIFT_INTERVAL_SEC // 3600}시간마다, 상태가 바뀔 때만 알림",
    "idle_cash":
        "IPO 슬롯 유휴 자본 파킹 · 평일 09:30~15:00 "
        f"{IDLE_CASH_INTERVAL_SEC // 3600}시간마다",
    "technical_signal":
        "장중 기술적 신호(1시간봉) · 평일 09:00~15:30 "
        f"{SIGNAL_CHECK_INTERVAL_SEC // 3600}시간",
    "emergency_response":
        f"시장 급락 긴급 대응 · {EMERGENCY_INTERVAL_SEC // 60}분마다, 상태가 바뀔 때만 알림",
    "vkospi_threshold_review":
        "VKOSPI 임계값 재측정 · 하루 1회 검사(분기마다 재측정, 승인형)",
    "action_dispatch":
        "자연어 예약작업 실행 · 60초 검사",
}
_BUILTIN_JOBS = list(_JOB_DESCRIPTIONS.values())


def _full_automation_list() -> str:
    parts = [_asch.format_list()]
    parts.append("\n⚙️ 시스템 고정 작업(코드 등록, 읽기 전용)")
    for j in _BUILTIN_JOBS:
        parts.append(f"• {j}")
    return "\n".join(parts)


def _handle_action_schedule(args: dict) -> str:
    """라우터가 넘긴 op(add/list/delete/disable/enable) 처리 → 사용자 응답."""
    op = args.get("op")
    if op == "list":
        return _full_automation_list()
    if op == "delete":
        ok = _asch.delete_schedule(int(args["id"]))
        return (
            f"🗑 자동작업 #{args['id']} 삭제됨"
            if ok
            else f"#{args['id']} 작업을 못 찾았습니다."
        )
    if op in ("disable", "enable"):
        ok = _asch.set_enabled(int(args["id"]), op == "enable")
        state = "중지" if op == "disable" else "재개"
        return (
            f"⏸ 자동작업 #{args['id']} {state}됨"
            if ok
            else f"#{args['id']} 작업을 못 찾았습니다."
        )
    if op == "add":
        sched = _asch.add_schedule(
            args["action"],
            args.get("freq", "daily"),
            args["time"],
            weekday=args.get("weekday"),
            until=args.get("until"),
        )
        return (
            "✅ 자동작업 등록\n"
            + sched.describe()
            + "\n(이 시각에 제가 직접 실행해 보냅니다)"
        )
    return "예약 명령을 이해하지 못했습니다."


def _seed_default_schedules() -> None:
    """최초 1회: 비어 있으면 뉴스 다이제스트 기본값(매일 08:00, 2026-06-11까지) 시드."""
    try:
        if not _asch.load_schedules():
            _asch.add_schedule("news", "daily", "08:00", until="2026-06-11")
            log.info("🌱 기본 자동작업 시드: 뉴스 매일 08:00 (~2026-06-11)")
    except Exception as e:
        log.warning(f"기본 스케줄 시드 실패: {e}")


# 실행은 됐는데 전송이 전부 실패한 예약작업의 결과물. {(작업 id, 날짜): 항목}
# 재시도 때 봇을 다시 돌리지 않으려고 든다 — 뉴스는 수집+LLM 요약이라 1분마다 다시
# 만들면 비싸고, 그 사이 기사 구성이 바뀌면 "본 기사" 기록과도 어긋난다.
_DISPATCH_UNSENT: dict = {}
DISPATCH_RETRY_BASE_SEC = 60
DISPATCH_RETRY_MAX_SEC = 15 * 60


def _dispatch_retry_delay(attempts: int) -> float:
    """전송 실패 뒤 다음 시도까지 기다릴 시간(순수). 1분 → 2분 → 4분 … 최대 15분."""
    return float(min(DISPATCH_RETRY_BASE_SEC * (2 ** max(0, attempts - 1)),
                     DISPATCH_RETRY_MAX_SEC))


async def action_dispatch_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """60초마다 호출 — 지금 시각에 발화할 예약작업을 실행·전송(멱등).

    **보낸 뒤에 "보냄"으로 표시한다(2026-11-12).** 예전 순서는 실행 → `mark_fired`
    → 전송이었고, 전송은 분할 없이 `parse_mode="Markdown"`이었다. 뉴스 제목에 짝 안
    맞는 `_`·`*`가 하나만 있어도(또는 4096자를 넘겨도) 텔레그램이 통째로 거절했고,
    경고 로그 한 줄만 남은 채 그날 작업은 "실행됨", 기사는 "이미 본 기사"가 됐다.

    지금은 `tg_send`가 나눠 보내고 서식이 거절되면 평문으로 다시 보낸다. 그래도
    아무에게도 도착하지 않으면 **표시하지 않고 둔다** — `is_due`의 따라잡기 창
    (지정 시각 뒤 180분) 안에서 다음 틱이 다시 보낸다. 결과물은 들고 있다가 재전송만
    하고, 간격은 점점 벌린다.
    """
    from datetime import datetime as _dt

    now = _dt.now()
    today = now.strftime("%Y-%m-%d")
    try:
        due = _asch.due_now(now)
    except Exception as e:
        log.warning(f"예약 조회 실패: {e}")
        return
    for stale in [k for k in _DISPATCH_UNSENT if k[1] != today]:
        _DISPATCH_UNSENT.pop(stale, None)      # 어제 못 보낸 것은 오늘 다시 만들지 않는다
    for sched in due:
        key = (sched.id, today)
        held = _DISPATCH_UNSENT.get(key)
        if held is None:
            seen_batches: list = []
            try:
                msg = await asyncio.to_thread(
                    _run_action, sched.action, seen_sink=seen_batches.append)
            except Exception as e:
                # 실행 자체가 실패한 것은 다시 돌리지 않는다(기존 동작) — 같은 오류로
                # 따라잡기 창 내내 1분마다 봇을 돌리게 된다.
                log.warning(f"예약작업 #{sched.id} 실행 실패: {e}")
                _asch.mark_fired(sched.id, now)
                continue
            if not msg:
                _asch.mark_fired(sched.id, now)
                continue
            held = {"msg": msg, "seen": seen_batches, "attempts": 0, "next_try": 0.0}
        elif time.monotonic() < held["next_try"]:
            continue

        result = await _broadcast(
            ctx, held["msg"], what=f"예약작업 #{sched.id}",
            parse_mode="Markdown", disable_web_page_preview=True)
        if not result.delivered:
            held["attempts"] += 1
            held["next_try"] = time.monotonic() + _dispatch_retry_delay(held["attempts"])
            _DISPATCH_UNSENT[key] = held
            log.warning(
                "예약작업 #%s %s 전송 실패(%d번째) — 보냄으로 표시하지 않고 다시 시도합니다",
                sched.id, sched.action, held["attempts"])
            continue

        _DISPATCH_UNSENT.pop(key, None)
        if held["seen"]:
            import news_bot as _news

            for links in held["seen"]:
                await asyncio.to_thread(_news.record_seen, links)
        _asch.mark_fired(sched.id, now)
        log.info(
            f"⏰ 예약작업 #{sched.id} {sched.action} 발송 "
            f"(수신 {result.ok}명, 실패 {result.failed}명"
            + (f", 평문 재발송 {result.plain_fallbacks}조각" if result.plain_fallbacks else "")
            + ")")


# 밀린 반복 일정 따라잡기 — 기동 직후 첫 스캔에서 한 번, 그 뒤로는 이 간격으로.
RECURRING_CATCHUP_INTERVAL_SEC = 10 * 60
_RECURRING_CATCHUP_AT: "float | None" = None    # time.monotonic(). None = 아직 안 돌았다


async def _catch_up_recurring_events(ctx, *, force: bool = False) -> list[dict]:
    """꺼져 있던 동안 지나간 반복 일정을 다음 회차로 넘기고, 넘겼다고 알린다.

    2026-11-12 전에는 12시간 넘게 꺼져 있으면 반복 일정이 과거에 박혀 영영 안 울렸다
    (`schedule_bot.catch_up_recurring` 주석). 조용히 넘기지는 않는다 — 건너뛴 회차가
    있다는 것을 일정 주인에게 한 번 말한다.
    """
    global _RECURRING_CATCHUP_AT
    now_mono = time.monotonic()
    if (not force and _RECURRING_CATCHUP_AT is not None
            and now_mono - _RECURRING_CATCHUP_AT < RECURRING_CATCHUP_INTERVAL_SEC):
        return []
    _RECURRING_CATCHUP_AT = now_mono
    try:
        from schedule_bot import catch_up_recurring, fmt_when

        moved = await asyncio.to_thread(catch_up_recurring)
    except Exception:
        log.warning("밀린 반복 일정 따라잡기 실패", exc_info=True)
        return []
    by_chat: dict = {}
    for item in moved:
        if item.get("chat_id"):
            by_chat.setdefault(str(item["chat_id"]), []).append(item)
    for cid, items in by_chat.items():
        lines = ["⏭ 봇이 꺼져 있던 동안 지나간 반복 일정을 다음 회차로 넘겼습니다."]
        for item in items:
            lines.append(
                f"📌 #{item['id']} {item['title']}\n"
                f"   {fmt_when(item['from'])} → {fmt_when(item['to'])}"
                + (" (지금 늦은 알림이 갑니다)" if item["late"] else ""))
        try:
            chat = int(cid)
        except ValueError:
            continue
        await _tg.send_text(ctx.bot, chat, "\n".join(lines),
                            what="반복 일정 따라잡기", logger=log)
    return moved


async def notify_due_events(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """JobQueue가 NOTIFY_INTERVAL_SEC마다 호출.

    schedule.db에서 발화 임박/기한 도래한 일정 (메인 + 사전 알림)을 찾아
    chat_id로 push. 각 알림 후 멱등 플래그 설정. 반복 일정은 메인 발송 후
    when_at을 다음 발화 시각으로 자동 갱신.
    """
    # 스캔보다 먼저 — 방금 당긴 회차가 grace 안이면 이번 스캔에서 바로 알림이 간다.
    await _catch_up_recurring_events(ctx)
    try:
        from schedule_bot import (
            due_for_notification,
            mark_notified,
            mark_pre_notified,
            advance_recurring,
        )

        events = await asyncio.to_thread(
            due_for_notification, horizon_seconds=NOTIFY_HORIZON_SEC
        )
    except Exception as e:
        log.exception(f"알림 스캔 실패: {e}")
        return

    if not events:
        return

    n_main = sum(1 for e in events if e.get("kind") == "main")
    n_pre = sum(1 for e in events if e.get("kind") == "pre")
    log.info(f"🔔 알림 발송: 메인 {n_main}건 / 사전 {n_pre}건")

    for ev in events:
        cid = ev.get("chat_id")
        if not cid:
            continue
        kind = ev.get("kind", "main")
        try:
            if kind == "pre":
                # v3.15: 멀티 사전알림 — minutes_before가 specific alert 값.
                # 없으면 legacy events.pre_notify_minutes로 fallback.
                pre_min = ev.get("minutes_before") or ev.get("pre_notify_minutes", 0)
                text = (
                    f"🔔 일정 사전 알림 ({pre_min}분 전)\n"
                    f"📌 {ev['title']}\n"
                    f"📅 {ev['when_pretty']}"
                    + (f"\n📝 {ev['notes']}" if ev.get("notes") else "")
                )
                await ctx.bot.send_message(chat_id=int(cid), text=text)
                # v3.15: 그 alert만 마킹 (다른 alert는 별도 발송 대기). minutes_before 없으면 legacy로 전체 마킹.
                if ev.get("minutes_before") is not None:
                    await asyncio.to_thread(
                        mark_pre_notified, ev["id"], int(ev["minutes_before"])
                    )
                else:
                    await asyncio.to_thread(mark_pre_notified, ev["id"])
            else:
                rep_line = ""
                if ev.get("rrule_freq"):
                    rep_line = f"\n🔁 반복: {ev['rrule_freq']}"
                    if ev.get("rrule_byday"):
                        rep_line += f" ({ev['rrule_byday']})"
                text = (
                    f"⏰ 일정 알림\n"
                    f"📌 {ev['title']}\n"
                    f"📅 {ev['when_pretty']}"
                    + (f"\n📝 {ev['notes']}" if ev.get("notes") else "")
                    + rep_line
                    + f"\n\n#{ev['id']} 완료 처리: '#{ev['id']} 완료'"
                )
                await ctx.bot.send_message(chat_id=int(cid), text=text)
                await asyncio.to_thread(mark_notified, ev["id"])
                # 반복 일정이면 다음 발화 시각으로 자동 진행
                if ev.get("rrule_freq"):
                    nxt = await asyncio.to_thread(advance_recurring, ev["id"])
                    if nxt:
                        log.info(f"🔁 #{ev['id']} 다음 발화: {nxt}")
                    else:
                        log.info(f"🔁 #{ev['id']} 반복 종료 (until 도달)")
        except Exception as e:
            log.error(f"알림 발송 실패 #{ev['id']} kind={kind} chat={cid}: {e}")


# ─── 콴텍봇 월간 리밸런싱 자동 푸시 (v3.23) ─────────


def _first_business_day_passed(today: _DT) -> bool:
    """이번 달 첫 영업일이 (오늘 이전에) 이미 지났는지 — catch-up 판정용."""
    try:
        from pykrx import stock

        first = today.replace(day=1)
        biz = stock.get_previous_business_days(
            fromdate=first.strftime("%Y%m%d"), todate=today.strftime("%Y%m%d")
        )
        if not biz:
            return False
        fb = biz[0]
        fb_str = fb.strftime("%Y%m%d") if hasattr(fb, "strftime") else str(fb)
        return today.strftime("%Y%m%d") > fb_str
    except Exception as e:
        log.warning(f"pykrx 영업일(passed) 조회 실패 — fallback: {e}")
        # fallback: 7일 이후면 첫 영업일은 확실히 지남(공휴일 무시 근사)
        return today.day > 7


def is_first_business_day(today: _DT) -> bool:
    """오늘이 KRX 첫 영업일인지 — pykrx 영업일 캘린더 기반 (없으면 weekday fallback)."""
    try:
        from pykrx import stock

        # 같은 달 1일~오늘 사이 영업일 list
        first = today.replace(day=1)
        biz_days = stock.get_previous_business_days(
            fromdate=first.strftime("%Y%m%d"),
            todate=today.strftime("%Y%m%d"),
        )
        if not biz_days:
            return False
        # biz_days[0] == 첫 영업일
        first_biz = biz_days[0]
        # pandas Timestamp / str 둘 다 핸들
        first_str = (
            first_biz.strftime("%Y%m%d")
            if hasattr(first_biz, "strftime")
            else str(first_biz)
        )
        return first_str == today.strftime("%Y%m%d")
    except Exception as e:
        log.warning(f"pykrx 영업일 조회 실패 — weekday fallback: {e}")
        # Fallback: 1~7일 사이 + 평일 (Mon~Fri). 정확도는 떨어짐 (공휴일 무시).
        return today.day <= 7 and today.weekday() < 5


def first_business_day_status(today: _DT, calendar) -> "tuple[bool, bool] | None":
    """캐시된 거래일 달력만으로 (오늘이 첫 영업일인가, 첫 영업일이 지났는가). 순수.

    달력에 **이번 달 거래일이 하나도 없으면 None**(모른다). 달력은 장 마감 뒤에
    갱신되므로 첫 영업일 당일 아침에는 아직 이번 달이 비어 있다 — 그때만 KRX에 묻는다.
    """
    month = today.strftime("%Y%m")
    days = sorted(
        d for d in (str(x).replace("-", "")[:8] for x in (calendar or []))
        if d.startswith(month))
    if not days:
        return None
    today_str = today.strftime("%Y%m%d")
    return days[0] == today_str, today_str > days[0]


def _business_day_state_pykrx(today: _DT) -> tuple[bool, bool]:
    return is_first_business_day(today), _first_business_day_passed(today)


async def _first_business_day_state(today: _DT) -> "tuple[bool, bool] | None":
    """(오늘이 첫 영업일인가, 첫 영업일이 지났는가). **모르면 None.**

    2026-11-12 전에는 월간 리밸런싱 잡이 pykrx 영업일 조회(타임아웃 없는 HTTP)를
    이벤트 루프 위에서 직접 불렀다. KRX가 멈추면 봇 전체가 같이 멈춘다.
    지금은 캐시 달력을 먼저 보고, 달력이 모를 때만 루프 밖에서 시간 제한을 두고 묻는다.
    시간 초과는 근사값으로 메우지 않는다 — 이번 검사를 건너뛰고 다음 검사에서 다시 본다.
    """
    try:
        import price_sanity as _ps

        calendar = await asyncio.to_thread(_ps.trading_calendar)
    except Exception:  # noqa: BLE001 — 달력은 지름길일 뿐이다
        log.warning("거래일 달력 조회 실패 — KRX에 직접 묻는다", exc_info=True)
        calendar = []
    state = first_business_day_status(today, calendar)
    if state is not None:
        return state
    try:
        return await _run_off_loop(
            "krx-business-day", _business_day_state_pykrx, today,
            timeout=BUSINESS_DAY_TIMEOUT)
    except (TimeoutError, OffLoopBusy) as exc:
        log.warning("첫 영업일 판정 보류 — %s", exc)
        return None


def _load_rebalance_flag() -> dict:
    """{"YYYY-MM": {"pushed": [], "executed": [], "pushes": {}}} 영속화.

    v3.59: 옛 형식 `{"YYYY-MM": [uid]}`도 읽어 올린다. **옛 항목은 "푸시됨"까지만
    아는 것**이므로 실행 여부는 비워 둔다 — 모르는 것을 안다고 적지 않는다.
    """
    import rebalance_pending as _rp
    try:
        if REBALANCE_FLAG_FILE.exists():
            import json as _json

            return _rp.normalize_flag(
                _json.loads(REBALANCE_FLAG_FILE.read_text(encoding="utf-8")))
    except Exception as e:
        log.warning(f"리밸런싱 플래그 읽기 실패 — fresh start: {e}")
    return {}


def _save_rebalance_flag(data: dict) -> None:
    try:
        save_json_atomic(REBALANCE_FLAG_FILE, data)
    except Exception as e:
        log.warning(f"리밸런싱 플래그 쓰기 실패 — 무시: {e}")


def _bot_signal_path():
    """봇 신호 기록 경로. 못 구하면 None — 기록 실패가 추천을 막지 않는다.

    두 곳(월간 리밸런싱·/test_quant)에서 쓰므로 **한 벌만 둔다.** 같은
    로직을 두 곳에 두면 한쪽만 바뀌는 날이 온다(2026-09-01에 겪었다).
    """
    try:
        import bot_signal_log
        return bot_signal_log.default_path()
    except Exception:                                       # noqa: BLE001
        log.warning("봇 신호 기록 경로 확인 실패 — 추천은 계속합니다",
                    exc_info=True)
        return None


async def quant_monthly_rebalance(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """24h 주기 호출. 매월 첫 영업일 09:30 직후만 ALLOWED_IDS chat_id별 콴텍봇 추천 푸시.

    멱등성: REBALANCE_FLAG_FILE에 "YYYY-MM" 키별 발송 완료 user_id list 저장.
    같은 달 같은 user는 중복 발송 안 함.
    """
    from datetime import datetime as _dt

    now = _dt.now()

    import rebalance_pending as _rp

    month_key = now.strftime("%Y-%m")
    flag = _load_rebalance_flag()

    # v3.59: "푸시했다"가 아니라 **"실행됐다"**를 기준으로 본다. 2026-07은 푸시만
    # 되고 아무도 버튼을 누르지 않았는데 플래그가 처리된 달로 보여 다시 알리지
    # 않았고, 그 달 진입이 통째로 사라졌다(그동안 자동청산은 계속 돌았다).
    pending = [uid for uid in ALLOWED_IDS
               if _rp.needs_push(flag, month_key, uid, now.date())]
    if not pending:
        return

    for uid in ALLOWED_IDS:
        stuck = [m for m in _rp.unexecuted_months(flag, uid) if m != month_key]
        if stuck:
            log.warning("콴텍 리밸런싱 미실행 월 %s (user=%s) — 추천만 나가고 "
                        "실행되지 않았다", ", ".join(stuck), uid)

    # v3.46 — catch-up: 첫 영업일 당일이면 09:30 이후, 그 이후 날짜면 켜진 즉시 발화.
    # (기존엔 첫 영업일 정시 tick에만 발화 → 재시작 시 영영 안 떠 콴텍 슬롯이 멈췄음)
    biz_state = await _first_business_day_state(now)
    if biz_state is None:
        # 모르면 보내지 않는다. 다음 검사(하루 뒤)에는 캐시 달력이 답한다.
        log.warning("첫 영업일을 판정하지 못해 이번 월간 리밸런싱 검사를 건너뜁니다")
        return
    is_first_biz, first_biz_passed = biz_state
    if not _asch.monthly_rebalance_due(
        now,
        already_pushed=False,
        is_first_biz=is_first_biz,
        first_biz_passed=first_biz_passed,
        hour=REBALANCE_HOUR,
        minute=REBALANCE_MINUTE,
    ):
        return

    log.info(f"💼 콴텍봇 월간 리밸런싱 푸시 — {month_key}, pending {len(pending)}명")

    # 무거운 호출이라 한 번만 실행해 모든 user에 같은 결과 푸시
    # 시간 제한을 둔다(2026-10-28). 10-01 14:11 첫 호출이 KRX 응답 없이 멈춘 채 끝나지 않아
    # 이 잡이 "이미 실행 중"으로 25일간 매일 건너뛰어졌고, 10월 추천은 10-26 재시작 뒤에야
    # 나갔다. 끊고 돌아오면 아직 실행 안 된 달이라 다음 검사(하루 뒤)에서 다시 시도한다.
    # 보유 종목을 먼저 읽는다 — 추천 계산이 "점수를 못 낸 보유 종목"을 탈락과
    # 구분해 돌려주려면 누가 보유인지 알아야 한다.
    try:
        # private API 호출이라 이벤트 루프를 막지 않게 스레드에서
        _all_slots = await asyncio.to_thread(_list_runtime_paper_slots)
        _qslot = next((s for s in _all_slots if "콴텍" in s.get("name", "")), None)
        _qpos = (await asyncio.to_thread(_list_runtime_paper_positions, slot=int(_qslot["id"]))
                 if _qslot else [])
    except Exception:
        _qpos = []
    _held_tickers = {p["ticker"] for p in _qpos if p.get("quantity", 0) > 0}

    # **계산은 한 번이다(2026-11-12).** 예전에는 보여 줄 글(`quant_run("recommend")`),
    # 국면(`quant_snapshot`), 실행할 목록(`quant_recommend`)을 세 번 따로 계산했다.
    # 종목 시세 조회가 호출마다 다르게 실패하므로 **승인한 목록과 사는 목록이 달라질
    # 수 있었다.** 지금은 한 번의 계산에서 글·목록·커버리지를 함께 받는다.
    try:
        bundle = await _run_quant(
            quant_recommend_bundle, log_path=_bot_signal_path(),
            held=sorted(_held_tickers))
    except QuantBusy:
        # 다른 콴텍 계산(/test_quant 등)이 도는 중 — 내일 다시. 다만 제한 시간을 넘겨서도
        # 돌고 있으면 멈춘 것이다: 스레드는 재시작 전엔 안 풀리고 그동안 매일 여기서
        # 막힌다. 조용히 넘기면 10월처럼 몇 주를 모른다(2026-11-10 리뷰) — 알린다.
        stuck_min = (time.monotonic() - _QUANT_STARTED) / 60
        if stuck_min * 60 <= QUANT_REBALANCE_TIMEOUT:
            log.info("콴텍 계산이 진행 중이라 월간 푸시를 내일로 미룹니다")
            return
        log.warning("콴텍 계산이 %.0f분째 끝나지 않아 월간 푸시를 못 합니다", stuck_min)
        await _broadcast(
            ctx,
            (f"⚠️ 콴텍 계산이 {stuck_min:.0f}분째 멈춰 있어 월간 리밸런싱 추천을 "
             "보내지 못했습니다 — 봇을 재시작해 주세요"),
            what="콴텍 멈춤 알림", to=pending)
        return
    except Exception as e:
        log.exception("quant_run 실패")
        await _broadcast(
            ctx,
            f"⚠️ 월간 리밸런싱 추천 실패: {str(e) or type(e).__name__} — 내일 다시 시도합니다",
            what="월간 리밸런싱 실패 알림", to=pending)
        return

    header = (
        f"💼 콴텍봇 월간 리밸런싱 — {month_key} 첫 영업일\n"
        f"(슬롯 40% 운용 · plan §5 분산 슬롯 비율)\n\n"
    )

    text, recs, phase = bundle.text, list(bundle.recs or []), bundle.phase
    _record_quant_phase(phase)
    if not phase or not recs:
        # 빈 추천으로 푸시하면 그 달이 "보냄"으로 기록돼 묻힌다 — 승인해도 살 게 없고,
        # 추천이 비면 기존 보유가 전부 "퇴출"로 계산된다. 보내지 않고 내일 다시 시도한다
        # (2026-10-28 리뷰).
        log.warning("콴텍 추천 목록 계산 실패(%s) — 푸시하지 않고 내일 다시 시도",
                    bundle.error or "국면 판정 없음")
        return
    executable, blocked_why = _quant_executable(bundle)

    # ── diff 계산 (기존 포지션 vs 새 추천) ─────────────────────────────
    # v3.46 fix: StockRecommendation(객체)/dict 모두 안전 처리.
    _rec_tickers = {
        (r.ticker if hasattr(r, "ticker") else r.get("ticker", "")) for r in recs}
    _q_keep = _held_tickers & _rec_tickers
    _q_exit = _held_tickers - _rec_tickers
    _q_enter = _rec_tickers - _held_tickers
    diff_line = (
        f"\n\n📋 포트폴리오 변경 ({month_key})\n"
        f"♻️ 유지 {len(_q_keep)} | 📤 청산 {len(_q_exit)} | 🆕 신규 {len(_q_enter)}"
    )

    # v3.46 — 성과 기반 비중 제안 첨부(추천 전용, 자동 적용 안 함). 표본 얇으면 중립 문구.
    try:
        _fb = await asyncio.to_thread(_sfeedback.proposal)   # 원장 통계 조회 — 루프 밖에서
    except Exception as e:
        log.warning(f"비중 제안 생성 실패 — 생략: {e}")
        _fb = ""
    fb_block = ("\n\n" + _fb) if _fb else ""

    for uid in pending:
        try:
            full = header + text + diff_line + fb_block
            # 마지막 조각에 승인 버튼 부착(분할은 tg_send가 한다 — 예전에는 마지막
            # 조각에 질문 문구를 덧붙이며 4096자를 넘길 수 있었다)
            kb = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            f"✅ 실행 (청산 {len(_q_exit)} / 신규 {len(_q_enter)})",
                            callback_data=f"quant_paper:approve:{uid}:{month_key}",
                        ),
                        InlineKeyboardButton(
                            "❌ 이번 달 건너뜀",
                            callback_data=f"quant_paper:skip:{uid}:{month_key}",
                        ),
                    ]
                ]
            )
            if not executable:
                # 글은 보여 주되 실행 버튼은 붙이지 않는다. '보냄'으로 적지 않으므로
                # 내일 다시 계산한다 — 그때 커버리지가 차면 버튼이 붙어 간다.
                await _tg.send_text(
                    ctx.bot, int(uid),
                    full + f"\n\n⚠️ 이번 계산은 실행하지 않습니다 — {blocked_why}\n"
                           "내일 다시 계산해 보냅니다.",
                    what="콴텍 월간 리밸런싱(실행 보류)", logger=log,
                    disable_web_page_preview=True,
                )
                log.warning("콴텍 월간 추천 실행 보류 user_id=%s: %s", uid, blocked_why)
                continue
            sent = await _tg.send_text(
                ctx.bot, int(uid),
                full + "\n\n📌 콴텍봇 슬롯 paper 실행하시겠습니까?",
                reply_markup=kb, what="콴텍 월간 리밸런싱", logger=log,
                disable_web_page_preview=True,
            )
            if not sent.ok:
                # 버튼이 붙은 마지막 조각까지 가야 "보냄"이다 — 아니면 내일 다시 보낸다
                raise RuntimeError("전송 실패")
            # 재시작에도 살아남게 디스크에 남긴다(v3.59, 저장소는 2026-11-12에 통합)
            _pending_put("quant", uid, month_key, recs)
            _rp.mark_pushed(flag, month_key, uid, now.date())
            log.info(
                f"  → user_id={uid} 발송 완료 (청산 {len(_q_exit)} / 신규 {len(_q_enter)})"
            )
        except Exception as e:
            log.error(f"리밸런싱 발송 실패 user_id={uid}: {e}")

    # (푸시 기록은 위에서 uid별로 mark_pushed 했다 — v3.59)
    # 오래된 키 정리 (12개월 초과)
    if len(flag) > 12:
        for k in sorted(flag.keys())[:-12]:
            flag.pop(k, None)
    _save_rebalance_flag(flag)


# ─── 키움봇 주간 스캔 잡 + paper 승인 콜백 (v3.29) ──────────────────────────


def _load_kium_flag() -> dict:
    """주간 중복 푸시 방지 플래그.

    2026-08-31: 모듈 레벨 `json` import가 없어 여기서 NameError가 났는데,
    `except Exception`이 그것을 삼켜 **항상 빈 dict를 돌려주고 있었다.**
    저장도 같은 이유로 실패했다(그쪽은 try가 없어 로그에 드러났다).
    플래그가 늘 비면 "이번 주 이미 처리했는가"를 판정할 수 없어 6시간마다
    같은 주에 다시 푸시·매수할 수 있다.

    파일 오류만 조용히 넘긴다 — 넓은 except는 코딩 오류를 '파일 없음'으로
    위장시킨다. 이 프로젝트에서 `.env` 로딩 때 똑같이 겪었다.
    """
    try:
        return json.loads(KIUM_FLAG_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_kium_flag(data: dict) -> None:
    save_json_atomic(KIUM_FLAG_FILE, data, indent=2)


async def kium_weekly_scan_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """6h 주기 호출. 매주 월요일(weekday=0) 09:05 이후만 스캔 + 텔레그램 푸시."""
    from datetime import datetime as _dt

    now = _dt.now()
    if now.weekday() != 0:
        return
    if now.hour < KIUM_SCAN_HOUR or (
        now.hour == KIUM_SCAN_HOUR and now.minute < KIUM_SCAN_MINUTE
    ):
        return

    week_key = now.strftime("%Y-W%W")
    flag = _load_kium_flag()
    pushed = set(flag.get(week_key, []))
    pending = [uid for uid in ALLOWED_IDS if uid not in pushed]
    if not pending:
        return

    log.info(f"📊 키움봇 주간 스캔 푸시 — {week_key}, pending {len(pending)}명")

    try:
        results = await asyncio.to_thread(kium_scan, market="KOSPI200", top_n=8)
    except Exception as e:
        log.exception("kium_scan 실패")
        await _broadcast(ctx, f"⚠️ 키움봇 주간 스캔 실패: {e}",
                         what="키움 스캔 실패 알림", to=pending)
        return

    if not results:
        log.warning("키움봇 스캔 결과 없음")
        return

    # ── diff 계산 (기존 포지션 vs 새 추천) ─────────────────────────────
    # 승인 콜백·콴텍 잡과 같은 읽기 경로(런타임)를, 이벤트 루프 밖에서 쓴다.
    # 예전에는 여기만 `_pdb`를 루프 위에서 직접 읽었다 — private API가 쓰기를 맡은
    # 환경에서는 승인 때 보는 보유와 알림의 diff가 서로 다른 원본을 볼 수 있었다.
    try:
        _all_slots = await asyncio.to_thread(_list_runtime_paper_slots)
        _kslot = next((s for s in _all_slots if "키움" in s.get("name", "")), None)
        _existing_pos = (
            await asyncio.to_thread(_list_runtime_paper_positions, slot=int(_kslot["id"]))
            if _kslot else [])
    except Exception:
        _existing_pos = []

    existing_tickers = {p["ticker"] for p in _existing_pos if p.get("quantity", 0) > 0}
    new_tickers = {r["ticker"] for r in results}
    keep_tickers = existing_tickers & new_tickers
    exit_tickers = existing_tickers - new_tickers
    enter_tickers = new_tickers - existing_tickers
    n_keep, n_exit, n_enter = len(keep_tickers), len(exit_tickers), len(enter_tickers)

    # 변경 없으면 알림 스킵 (이미 최적 포트폴리오 유지 중)
    if not exit_tickers and not enter_tickers:
        log.info(f"키움봇 {week_key}: 변경 없음 ({n_keep}종목 유지) — 알림 스킵")
        flag[week_key] = sorted(pushed | set(pending))
        _save_kium_flag(flag)
        return

    # ── 메시지 구성 ─────────────────────────────────────────────────
    lines = [f"📊 키움봇 주간 리밸런싱 — {week_key}\n"]
    if keep_tickers:
        keep_names = [r["name"] for r in results if r["ticker"] in keep_tickers]
        lines.append(f"♻️ 유지 {n_keep}종목: {', '.join(keep_names)}")
    if exit_tickers:
        exit_names = [
            p.get("name", t)
            for p in _existing_pos
            for t in [p["ticker"]]
            if t in exit_tickers
        ]
        lines.append(f"📤 청산 {n_exit}종목: {', '.join(exit_names)}")
    if enter_tickers:
        lines.append(f"\n🆕 신규 매수 {n_enter}종목:")
        for i, r in enumerate([x for x in results if x["ticker"] in enter_tickers], 1):
            price_str = (
                f"{r.get('current_price', 0):,.0f}원" if r.get("current_price") else "-"
            )
            lines.append(
                f"  {i}. {r['name']}({r['ticker']})"
                f"  점수:{r.get('score', 0):.2f}  {price_str}"
            )
    lines.append(f"\n→ 승인 시: 청산 {n_exit}종목 + 신규 {n_enter}종목 매수")
    scan_text = "\n".join(lines)

    for uid in pending:
        try:
            kb_uid = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            f"✅ 실행 (청산 {n_exit} / 신규 {n_enter})",
                            callback_data=f"kium_paper:approve:{uid}:{week_key}",
                        ),
                        InlineKeyboardButton(
                            "❌ 이번 주 건너뜀",
                            callback_data=f"kium_paper:skip:{uid}:{week_key}",
                        ),
                    ]
                ]
            )
            sent = await _tg.send_text(
                ctx.bot, int(uid),
                scan_text + "\n\n📌 키움봇 슬롯 paper 실행하시겠습니까?",
                reply_markup=kb_uid, what="키움 주간 스캔", logger=log,
                disable_web_page_preview=True,
            )
            if not sent.ok:
                raise RuntimeError("전송 실패")      # 이번 주 "보냄"으로 남기지 않는다
            _pending_put("kium", uid, week_key, results)
            pushed.add(uid)
            log.info(f"  → user_id={uid} 발송 완료 (청산 {n_exit} / 신규 {n_enter})")
        except Exception as e:
            log.error(f"키움봇 발송 실패 user_id={uid}: {e}")

    flag[week_key] = sorted(pushed)
    if len(flag) > 52:
        for k in sorted(flag.keys())[:-52]:
            flag.pop(k, None)
    _save_kium_flag(flag)


def _rebalance_deps(*, buy, sell) -> "_rx.Deps":
    """승인 실행 흐름(`rebalance_exec.run_approval`)이 바깥에 시키는 일을 묶는다.

    전부 **부를 때** 이 모듈의 이름을 찾는다(람다) — 테스트가 `_get_realtime_price`
    같은 모듈 속성을 갈아 끼우면 흐름도 그것을 쓴다. 원장 쓰기(`buy`·`sell`)만은
    콜백이 직접 만들어 넘긴다: 어느 함수가 원장에 쓰는지가 콜백에 보여야 한다.
    """
    return _rx.Deps(
        list_positions=lambda slot_id: _list_runtime_paper_positions(slot=int(slot_id)),
        realtime_price=lambda ticker: _get_realtime_price(ticker),      # 청산 — 폴백 허용
        execution_price=lambda ticker: _get_execution_price(ticker),    # 매수 — 폴백 금지
        post_exit_snapshot=lambda slot_id, cash, positions, sold: _post_exit_snapshot(
            slot_id, cash, positions, sold),
        equity_budget=lambda cash, positions, new, source: _equity_budget(
            cash, positions, new, source=source),
        equity_block_line=lambda budget: _equity_block_line(budget),
        hard_stop_reason=lambda slot_name: _slot_hard_stop_reason(slot_name),
        fill_stale_block=lambda resolved: _fill_price_stale_block(resolved),
        apply_second_pass=lambda resolved, alloc, budget, source: _apply_second_pass(
            resolved, alloc, budget, source=source),
        now_kst=lambda: _now_kst(),
        paper_sell=sell,
        paper_buy=buy,
    )


@_authorized_cb("kium_paper")
async def handle_kium_paper_callback(
    update: Update, ctx: ContextTypes.DEFAULT_TYPE
) -> None:
    """키움봇 InlineKeyboard 승인/거부 -> paper_db 매매 실행.

    실행 흐름(청산 → 예산 → 관문 → 체결가 확정 → 기록)은 콴텍과 **한 벌**이다 —
    `rebalance_exec.run_approval`. 여기에는 버튼 처리와 키움만의 사정만 남긴다.
    """
    query = update.callback_query
    cb = _guard.parse_owned(query.data, "kium_paper")
    if cb is None:
        return
    cb_action, uid, week_key = cb.action, cb.uid, cb.period

    if _guard.user_id(update) != uid:
        await query.message.reply_text("다른 사용자의 버튼입니다.")
        return

    if cb_action == "skip":
        _pending_drop("kium", uid, week_key)
        await _remove_buttons(query)
        await query.message.reply_text(f"⏭ {week_key} 키움봇 스캔 건너뜁니다.")
        log.info(f"키움봇 paper 거부 — user={uid}, week={week_key}")
        return

    claimed = await _claim_approval(
        update, cb, kind="kium", slot_keyword="키움",
        none_text="저장된 스캔 결과가 없습니다. 봇이 재시작됐거나 이미 처리됐을 수 있습니다.")
    if claimed is None:
        return
    results, kium_slot = claimed

    outcome = await _rx.run_approval(
        _rx.KIUM,
        _rebalance_deps(
            buy=lambda **kw: _paper_buy(_pdb.record_buy, **kw),
            sell=lambda **kw: _paper_sell(_pdb.record_sell, **kw)),
        recs=results, slot=kium_slot, period=week_key,
        actor_id=uid, source_event_id=update.update_id,
        notify=query.message.reply_text)
    for part in split_for_telegram(outcome.message):
        await query.message.reply_text(part, disable_web_page_preview=True)
    log.info(f"키움봇 paper 완료 — {len(outcome.lines)}건, week={week_key}")


# ─── 콴텍봇 paper 매매 승인 콜백 (v3.29) ────────────────────────────────────


@_authorized_cb("quant_paper")
async def handle_quant_paper_callback(
    update: Update, ctx: ContextTypes.DEFAULT_TYPE
) -> None:
    """InlineKeyboard 승인/거부 -> paper_db 매매 실행.

    실행 흐름은 키움과 한 벌이다(`rebalance_exec.run_approval`). 콴텍만의 사정은
    "실행·건너뜀을 월 플래그에 남긴다"뿐이다.
    """
    query = update.callback_query
    cb = _guard.parse_owned(query.data, "quant_paper")
    if cb is None:
        return
    cb_action, uid, month_key = cb.action, cb.uid, cb.period

    if _guard.user_id(update) != uid:
        await query.message.reply_text("다른 사용자의 버튼입니다.")
        return

    import rebalance_pending as _rp

    def _record_decision() -> None:
        """실행·건너뜀을 플래그에 남긴다. **둘 다 '사람이 판단했다'이므로
        다시 조르지 않는다.** 이 기록이 없어서 2026-07이 통째로 넘어갔다."""
        try:
            flag = _load_rebalance_flag()
            _rp.mark_executed(flag, month_key, uid)
            _save_rebalance_flag(flag)
        except Exception:
            log.warning("리밸런싱 실행 기록 실패", exc_info=True)

    if cb_action == "skip":
        _pending_drop("quant", uid, month_key)
        _record_decision()
        await _remove_buttons(query)
        await query.message.reply_text(f"⏭ {month_key} 리밸런싱 건너닙니다.")
        log.info(f"콴텍봇 paper 리밸런싱 거부 — user={uid}, month={month_key}")
        return

    # v3.59 — 메모리에 없으면 디스크에서 되살린다(`_pending_take`). 봇 재시작으로
    # 추천이 사라져 그 달이 통째로 넘어가는 일이 2026-07에 실제로 있었다.
    claimed = await _claim_approval(
        update, cb, kind="quant", slot_keyword="콴텍",
        none_text=(
            f"저장된 {month_key} 추천 종목이 없습니다. "
            "봇 재시작 전에 발송된 알림이거나 이미 처리된 달입니다.\n"
            "`/콴텍 추천`으로 다시 받으실 수 있습니다."))
    if claimed is None:
        return
    recs, quant_slot = claimed

    outcome = await _rx.run_approval(
        _rx.QUANT,
        _rebalance_deps(
            buy=lambda **kw: _paper_buy(_pdb.record_buy, **kw),
            sell=lambda **kw: _paper_sell(_pdb.record_sell, **kw)),
        recs=recs, slot=quant_slot, period=month_key,
        actor_id=uid, source_event_id=update.update_id,
        notify=query.message.reply_text)
    for part in split_for_telegram(outcome.message):
        await query.message.reply_text(part, disable_web_page_preview=True)
    _record_decision()
    log.info(f"콴텍봇 paper 리밸런싱 완료 — {len(outcome.lines)}건, month={month_key}")


# ─── IPO봇 주간 스캔 잡 + paper 승인 콜백 (v3.30) ───────────────────────────


def _load_ipo_flag() -> dict:
    try:
        import json as _json

        return _json.loads(IPO_FLAG_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_ipo_flag(data: dict) -> None:
    save_json_atomic(IPO_FLAG_FILE, data, indent=2)


async def ipo_weekly_scan_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """6h 주기 호출. 매주 월요일 09:10 이후 IPO 스캔 → A등급↑ 종목만 paper 구독 알림."""
    from datetime import datetime as _dt

    now = _dt.now()
    if now.weekday() != 0:
        return
    if now.hour < IPO_SCAN_HOUR or (
        now.hour == IPO_SCAN_HOUR and now.minute < IPO_SCAN_MINUTE
    ):
        return

    week_key = now.strftime("%Y-W%W")
    flag = _load_ipo_flag()
    pushed = set(flag.get(week_key, []))
    pending = [uid for uid in ALLOWED_IDS if uid not in pushed]
    if not pending:
        return

    log.info(f"📋 IPO봇 주간 스캔 — {week_key}, pending {len(pending)}명")

    try:
        results = await asyncio.to_thread(ipo_scan, days_ahead=30, top_n=20)
    except Exception as e:
        log.exception("ipo_scan 실패")
        await _broadcast(ctx, f"⚠️ IPO봇 스캔 실패: {e}",
                         what="IPO 스캔 실패 알림", to=pending)
        return

    # v3.55: **수집 0건과 'A등급 없음'을 구분한다.**
    # 둘 다 "알림 생략"으로 조용히 끝나던 탓에, 데이터 소스가 몇 달째 0건을
    # 돌려주고 있는데도 아무도 눈치채지 못했다. 후보가 없는 것은 정상이지만
    # 수집 자체가 안 되는 것은 고장이다.
    if not results:
        zero_weeks = sorted(set(flag.get("_zero_weeks", [])) | {week_key})
        flag["_zero_weeks"] = zero_weeks[-12:]
        streak = len(zero_weeks)
        log.warning("IPO봇: 일정 수집 0건 (연속 %d주) — 데이터 소스 점검 필요", streak)
        if streak >= 2:      # 한 주는 정말 일정이 없을 수 있다
            await _broadcast(
                ctx,
                (f"⚠️ IPO봇: 공모 일정 수집이 {streak}주 연속 0건입니다.\n"
                 f"청약 일정이 정말 없을 수도 있지만, KIND·38커뮤니케이션 "
                 f"수집이 막혔을 가능성이 큽니다.\n"
                 f"점검: python3 scripts/ipo_bot.py scan"),
                what="IPO 수집 0건 알림", to=pending)
        for uid in pending:
            pushed.add(uid)
        flag[week_key] = sorted(pushed)
        _save_ipo_flag(flag)
        return

    flag.pop("_zero_weeks", None)       # 수집이 되면 연속 카운트를 끊는다

    # v3.56: **'등급 미달'과 '등급 산출 자체가 불가'를 구분한다.**
    # 수집 0건 경고를 붙이고 나서 실제로 돌려 보니, 수집은 되고 있었고 후보 10건이
    # 전부 [?] 산출불가였다(확정 요소 1/5 — 주관사만). 필터는 A등급 이상만
    # 통과시키므로 이 상태는 영원히 0건이 된다. 판단을 못 한 것을 "매력 없음"으로
    # 넘기면, 고장이 정상처럼 보인다.
    diag = ipo_diagnose_scan(results, IPO_MIN_GRADE)
    hot = diag["hot"]

    if diag["verdict"] == "spac_only":
        # 스팩만 있으면 판단할 것이 없다 — 채점 대상이 아니기 때문이다.
        flag.pop("_ungraded_weeks", None)
        log.info("IPO봇: 후보 %d건 전원 스팩 — 채점 대상 아님", diag["n"])
        for uid in pending:
            pushed.add(uid)
        flag[week_key] = sorted(pushed)
        _save_ipo_flag(flag)
        return

    if diag["verdict"] == "pre_stage_only":
        # 전원 수요예측 전 — 등급이 없는 것이 정상이다. 경고하지 않는다.
        flag.pop("_ungraded_weeks", None)
        log.info("IPO봇: 후보 %d건 전원 수요예측 전 — 등급 산출은 수요예측 후",
                 diag["n"])
        for uid in pending:
            pushed.add(uid)
        flag[week_key] = sorted(pushed)
        _save_ipo_flag(flag)
        return

    if diag["verdict"] == "all_ungraded":
        ung_weeks = sorted(set(flag.get("_ungraded_weeks", [])) | {week_key})
        flag["_ungraded_weeks"] = ung_weeks[-12:]
        streak = len(ung_weeks)
        gaps = ipo_missing_factors(results)
        log.warning("IPO봇: 후보 %d건 전원 등급 산출불가 (연속 %d주) — 미확보 요소: %s",
                    diag["n"], streak, ", ".join(gaps) or "?")
        if streak >= 2:
            await _broadcast(
                ctx,
                (f"⚠️ IPO봇: 후보 {diag['n']}건이 {streak}주 연속 "
                 f"**전원 등급 산출불가**입니다.\n"
                 f"수집은 되고 있으나 채점 입력이 없어 판단을 못 하는 "
                 f"상태입니다 (매력 없음이 아닙니다).\n"
                 f"미확보 요소: {', '.join(gaps) or '확인 필요'}\n"
                 f"점검: python3 scripts/ipo_bot.py scan"),
                what="IPO 등급 산출불가 알림", to=pending)
        for uid in pending:
            pushed.add(uid)
        flag[week_key] = sorted(pushed)
        _save_ipo_flag(flag)
        return

    flag.pop("_ungraded_weeks", None)    # 등급이 나오면 연속 카운트를 끊는다

    if not hot:
        # v3.56: 사전등급(수요예측 전) 후보는 **알리되 자동 구독은 걸지 않는다.**
        # 요소 2개로 낸 등급이라 확정 등급과 같이 다루면 정보가 거의 없는 종목이
        # A++로 올라온다. 대신 "언제 다시 보면 되는지"(수요예측 일정)를 준다.
        if diag["verdict"] == "preview_only":
            lines = [f"📋 IPO봇 사전 후보 — {week_key}",
                     f"(수요예측 전 {len(diag['preview'])}종목 · 참고용)",
                     ""]
            for i, r in enumerate(diag["preview"], 1):
                lines.append(
                    f"{i}. [{r.get('grade','?')}(사전)] {r.get('corp_name','?')}  "
                    f"공모 {r.get('offer_amount') or '?'}억 / "
                    f"{r.get('underwriter') or '주관사?'}")
                lines.append(
                    f"   수요예측 {r.get('demand_start') or '?'}~{r.get('demand_end') or '?'}"
                    f" · 청약 {r.get('sub_start') or '?'}~{r.get('sub_end') or '?'}")
            lines.append("")
            lines.append("※ 경쟁률·확정가가 없어 판단 근거가 얇습니다. "
                         "수요예측 종료 후 확정등급으로 다시 올라옵니다.")
            text = "\n".join(lines)
            await _broadcast(ctx, text, what="IPO 사전 후보", to=pending,
                             disable_web_page_preview=True)
            log.info("IPO봇: 사전등급 후보 %d건 안내 (구독 없음)", len(diag["preview"]))
        else:
            log.info("IPO봇: 후보 %d건이나 A등급 이상 없음 (등급: %s) — 알림 생략",
                     diag["n"], ", ".join(diag["grades"]))
        for uid in pending:
            pushed.add(uid)
        flag[week_key] = sorted(pushed)
        _save_ipo_flag(flag)
        return

    _GRADE_EMOJI = {"A++": "🏆", "A+": "🥇", "A": "🥈", "B": "🥉", "C": "📉", "?": "❓"}
    lines = [f"📋 IPO봇 주간 스캔 — {week_key}\n(A등급 이상 {len(hot)}종목)\n"]
    for i, r in enumerate(hot, 1):
        grade = r.get("grade", "?")
        score = r.get("total_score", 0) or 0
        name = r.get("corp_name", "?")
        sub_start = r.get("sub_start", "-")
        sub_end = r.get("sub_end", "-")
        listing = r.get("listing_date", "-")
        lines.append(
            f"{i}. {_GRADE_EMOJI.get(grade,'❓')} [{grade}] {name}  점수:{score:.0f}\n"
            f"   청약:{sub_start}~{sub_end}  상장:{listing}"
        )
    scan_text = "\n".join(lines)

    for uid in pending:
        try:
            kb = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            f"✅ paper 구독 신청 ({len(hot)}종목)",
                            callback_data=f"ipo_paper:approve:{uid}:{week_key}",
                        ),
                        InlineKeyboardButton(
                            "❌ 건너뜀",
                            callback_data=f"ipo_paper:skip:{uid}:{week_key}",
                        ),
                    ]
                ]
            )
            sent = await _tg.send_text(
                ctx.bot, int(uid),
                scan_text + "\n\n📌 IPO 슬롯(20%)에 paper 구독 신청하시겠습니까?",
                reply_markup=kb, what="IPO 주간 스캔", logger=log,
                disable_web_page_preview=True,
            )
            if not sent.ok:
                raise RuntimeError("전송 실패")      # 이번 주 "보냄"으로 남기지 않는다
            _pending_put("ipo", uid, week_key, hot)
            pushed.add(uid)
            log.info(f"  → user_id={uid} IPO 알림 완료 ({len(hot)}종목)")
        except Exception as e:
            log.error(f"IPO 발송 실패 user_id={uid}: {e}")

    flag[week_key] = sorted(pushed)
    if len(flag) > 52:
        for k in sorted(flag.keys())[:-52]:
            flag.pop(k, None)
    _save_ipo_flag(flag)


@_authorized_cb("ipo_paper")
async def handle_ipo_paper_callback(
    update: Update, ctx: ContextTypes.DEFAULT_TYPE
) -> None:
    """IPO InlineKeyboard 승인/거부 → paper_db ipo_upsert 기록."""
    query = update.callback_query
    cb = _guard.parse_owned(query.data, "ipo_paper")
    if cb is None:
        return
    cb_action, uid, week_key = cb.action, cb.uid, cb.period

    if _guard.user_id(update) != uid:
        await query.message.reply_text("다른 사용자의 버튼입니다.")
        return

    if cb_action == "skip":
        _pending_drop("ipo", uid, week_key)
        await _remove_buttons(query)
        await query.message.reply_text(f"⏭ {week_key} IPO 구독 건너뜁니다.")
        log.info(f"IPO paper 거부 — user={uid}, week={week_key}")
        return

    # IPO 슬롯 자본금으로 균등 배분
    claimed = await _claim_approval(
        update, cb, kind="ipo", slot_keyword="IPO", list_slots=_pdb.list_slots,
        none_text="저장된 IPO 스캔 결과가 없습니다. 봇이 재시작됐거나 이미 처리됐습니다.")
    if claimed is None:
        return
    hot, ipo_slot = claimed
    slot_cap = ipo_slot.get("current_capital", 0)

    alloc_per = slot_cap / len(hot) if hot else 0
    lines_result = []

    for r in hot:
        name = r.get("corp_name", "?")
        grade = r.get("grade", "?")
        score = r.get("total_score") or 0.0
        sub_start = r.get("sub_start")
        sub_end = r.get("sub_end")
        listing_date = r.get("listing_date")
        band_high = r.get("band_high") or r.get("offer_band_high")
        factors = {
            "demand_score": r.get("demand_score"),
            "band_score": r.get("band_score"),
            "float_score": r.get("float_score"),
            "underwriter_score": r.get("underwriter_score"),
            "offer_size_score": r.get("offer_size_score"),
            "band_high": band_high,
            # **확정 공모가를 반드시 남긴다.** `ipo_close`가 수익률을 계산할 때
            # 쓰는 값인데 지금까지 빠져 있었다 — 상장가를 채워도 return_pct가
            # None으로 남는다(2026-08-31 발견).
            "final_price": r.get("final_price"),
            "competition_rate": r.get("competition_rate"),
        }
        try:
            rec = await asyncio.to_thread(
                _pdb.ipo_upsert,
                name=name,
                sub_start=sub_start,
                sub_end=sub_end,
                listing_date=listing_date,
                grade=grade,
                score=score,
                factors={k: v for k, v in factors.items() if v is not None},
                subscribed=True,
                alloc_amount=alloc_per,
            )
            lines_result.append(
                f"  📥 [{grade}] {name}  배정금액:{alloc_per:,.0f}원"
                f"  (상장:{listing_date or '-'})"
            )
            log.info(f"IPO upsert OK: {name} grade={grade} id={rec.get('id')}")
        except Exception as ex:
            lines_result.append(f"  ⚠ {name} 기록 실패: {ex}")
            log.error(f"IPO upsert 실패 {name}: {ex}")

    sep = "\n"
    result_msg = (
        f"✅ {week_key} IPO봇 paper 구독 완료\n"
        f"IPO 슬롯 자본 {slot_cap:,.0f}원 / {len(hot)}종목 균등\n\n"
        + sep.join(lines_result)
        + f"\n\n📊 {PAPER_UI_URL} → 🏷️ IPO봇 탭"
    )
    for part in split_for_telegram(result_msg):
        await query.message.reply_text(part, disable_web_page_preview=True)
    log.info(f"IPO paper 완료 — {len(lines_result)}건, week={week_key}")


@_authorized_cmd("/test_ipo")
async def cmd_test_ipo(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/test_ipo — IPO봇 스캔 즉시 강제 실행 (요일·시간 체크 없이)."""
    uid = update.effective_user.id
    await update.message.reply_text("⏳ IPO봇 스캔 중...")
    try:
        results = await asyncio.to_thread(ipo_scan, days_ahead=30, top_n=20)
    except Exception as e:
        await update.message.reply_text(f"❌ IPO봇 실패: {e}")
        log.exception("test_ipo 실패")
        return

    hot = [r for r in results if r.get("grade", "?") in IPO_MIN_GRADE]
    all_text = f"🧪 [테스트] IPO봇\n전체 {len(results)}종목 / A등급↑ {len(hot)}종목\n"
    if not results:
        await update.message.reply_text(all_text + "\n(결과 없음)")
        return

    _GRADE_EMOJI = {"A++": "🏆", "A+": "🥇", "A": "🥈", "B": "🥉", "C": "📉", "?": "❓"}
    lines = [all_text]
    for i, r in enumerate(results[:10], 1):
        grade = r.get("grade", "?")
        score = r.get("total_score", 0) or 0
        name = r.get("corp_name", "?")
        listing = r.get("listing_date", "-")
        lines.append(
            f"{i}. {_GRADE_EMOJI.get(grade,'❓')} [{grade}] {name}  점수:{score:.0f}  상장:{listing}"
        )
    scan_text = "\n".join(lines)

    if not hot:
        await update.message.reply_text(
            scan_text + "\n\n(A등급 이상 없음 — paper 구독 알림 안 함)"
        )
        return

    from datetime import datetime as _dt

    week_key = _dt.now().strftime("%Y-W%W") + "-test"
    _pending_put("ipo", uid, week_key, hot)

    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"✅ paper 구독 ({len(hot)}종목)",
                    callback_data=f"ipo_paper:approve:{uid}:{week_key}",
                ),
                InlineKeyboardButton(
                    "❌ 건너뜀", callback_data=f"ipo_paper:skip:{uid}:{week_key}"
                ),
            ]
        ]
    )
    await update.message.reply_text(
        scan_text + f"\n\n📌 A등급↑ {len(hot)}종목 paper 구독?",
        reply_markup=kb,
        disable_web_page_preview=True,
    )
    log.info(f"/test_ipo — user={uid}, hot={len(hot)}")


def _record_quant_phase(phase) -> None:
    """월별 국면 실측 캐시 축적(상관 분석·탭 C용, v3.45)."""
    if not phase:
        return
    try:
        import trade_analytics as _ta

        _ta.record_phase_month(phase)
    except Exception:
        # v3.63 — 조용히 삼키지 않는다. **탭 C(국면 판단 정확도)는 이 캐시가
        # 쌓여야만 측정된다.** 실패가 숨으면 몇 달 뒤에야 "캐시가 안 쌓였다"를 안다.
        log.warning("국면 캐시 기록 실패 — 탭 C 측정이 밀립니다", exc_info=True)


def _quant_executable(bundle) -> tuple[bool, str]:
    """이 추천으로 **실행 버튼을 붙여도 되는가** (순수) → (가능, 사유).

    커버리지가 모자라면 z-score가 살아남은 종목만으로 계산된 것이고, 보유 종목이
    시세를 못 얻어 점수가 없으면 승인 시점에 **탈락으로 읽혀 팔린다.** 둘 다 추천
    글은 보여 주되 실행은 막는다.
    """
    import quant_bot as _qb

    if not bundle.recs:
        return False, bundle.error or "추천 종목이 없습니다"
    held_unscored = list((bundle.coverage or {}).get("held_unscored") or [])
    if held_unscored:
        return False, ("보유 종목 " + ", ".join(map(str, held_unscored[:5]))
                       + "의 점수를 내지 못했습니다(시세 미확보) — 탈락과 구분할 수 없습니다")
    if not bundle.ok:
        problems = _qb.coverage_problems(bundle.coverage)
        return False, " · ".join(problems) if problems else "커버리지 부족"
    return True, ""


# ─── 강제 실행 커맨드 (v3.30 개발용) ─────────────────────────────────────────


@_authorized_cmd("/test_quant")
async def cmd_test_quant(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/test_quant — 월간 리밸런싱 즉시 강제 실행 (요일·날짜 체크 없이)."""
    uid = update.effective_user.id
    await update.message.reply_text("⏳ 콴텍봇 스캔 중... (수 분 소요)")
    try:
        # 월간 잡과 같은 한 번의 계산 — 글과 실행 목록이 같은 결과에서 나온다.
        # 강제 실행도 콴텍봇의 판단이다 — 같은 날은 원장에서 한 줄로 합쳐진다.
        bundle = await _run_quant(quant_recommend_bundle, log_path=_bot_signal_path())
    except Exception as e:
        await update.message.reply_text(f"❌ 콴텍봇 실패: {str(e) or type(e).__name__}")
        log.exception("test_quant 실패")
        return
    text, recs = bundle.text, list(bundle.recs or [])
    _record_quant_phase(bundle.phase)
    if not bundle.ok:
        text += "\n\n⚠️ 커버리지 미달 — 시험용 추천입니다: " + (
            _quant_executable(bundle)[1] or "커버리지 부족")

    header = "🧪 [테스트] 콴텍봇 추천\n\n"
    from datetime import datetime as _dt

    month_key = _dt.now().strftime("%Y-%m")
    _pending_put("quant", uid, month_key, recs)

    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"✅ paper 실행 ({len(recs)}종목 균등 매수)",
                    callback_data=f"quant_paper:approve:{uid}:{month_key}",
                ),
                InlineKeyboardButton(
                    "❌ 건너뜀", callback_data=f"quant_paper:skip:{uid}:{month_key}"
                ),
            ]
        ]
    )
    full = header + text
    parts = split_for_telegram(full)
    for part in parts[:-1]:
        await update.message.reply_text(part, disable_web_page_preview=True)
    await update.message.reply_text(
        parts[-1] + f"\n\n📌 paper 매매 실행? ({len(recs)}종목)",
        reply_markup=kb,
        disable_web_page_preview=True,
    )
    log.info(f"/test_quant — user={uid}, {len(recs)}종목 대기")


@_authorized_cmd("/test_kium")
async def cmd_test_kium(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/test_kium — 주간 키움봇 스캔 즉시 강제 실행."""
    uid = update.effective_user.id
    await update.message.reply_text("⏳ 키움봇 스캔 중... (수 분 소요)")
    try:
        results = await asyncio.to_thread(kium_scan, market="KOSPI200", top_n=8)
    except Exception as e:
        await update.message.reply_text(f"❌ 키움봇 실패: {e}")
        log.exception("test_kium 실패")
        return

    if not results:
        await update.message.reply_text("⚠️ 스캔 결과 없음 (장 마감/데이터 없음)")
        return

    from datetime import datetime as _dt

    week_key = _dt.now().strftime("%Y-W%W") + "-test"
    _pending_put("kium", uid, week_key, results)

    lines = ["🧪 [테스트] 키움봇 스캔\n"]
    for i, r in enumerate(results, 1):
        price_str = (
            f"{r.get('current_price', 0):,.0f}원" if r.get("current_price") else "-"
        )
        lines.append(
            f"{i}. {r['name']}({r['ticker']})"
            f"  점수:{r.get('score', 0):.2f}"
            f"  현재가:{price_str}"
        )
    scan_text = "\n".join(lines)

    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"✅ paper 실행 ({len(results)}종목 균등 매수)",
                    callback_data=f"kium_paper:approve:{uid}:{week_key}",
                ),
                InlineKeyboardButton(
                    "❌ 건너뜀", callback_data=f"kium_paper:skip:{uid}:{week_key}"
                ),
            ]
        ]
    )
    await update.message.reply_text(
        scan_text + "\n\n📌 paper 매매 실행?",
        reply_markup=kb,
        disable_web_page_preview=True,
    )
    log.info(f"/test_kium — user={uid}, {len(results)}종목 대기")


# ─── main ────────────────────────────────────────────


async def _on_error(update, ctx) -> None:
    """어느 핸들러·잡에서든 잡히지 않은 예외를 **트레이스백과 함께** 남긴다.

    메시지 본문은 적지 않는다(개인 데이터) — 어떤 업데이트였는지만 남긴다.
    """
    err = getattr(ctx, "error", None)
    log.error("처리되지 않은 예외 (%s): %r", _guard.describe(update), err,
              exc_info=err if isinstance(err, BaseException) else None)


def _register_jobs(job_queue) -> None:
    """반복 잡을 전부 등록한다. 잡 이름은 `_JOB_DESCRIPTIONS`의 키와 같아야 한다.

    **모든 잡에 `job_kwargs`를 명시한다(2026-11-12).** 콴텍·키움·IPO 잡은 빠져 있어
    APScheduler 기본값(misfire_grace_time 1초)으로 돌았다. 이벤트 루프가 1초만
    밀려도 그 회차가 버려지는데, 이 셋은 주기가 6~24시간이라 한 번 버려지면 다음
    검사가 한참 뒤다. 셋 다 자체 멱등 플래그가 있으므로 늦게라도 도는 편이 맞다.
    """
    job_queue.run_repeating(
        notify_due_events,
        interval=NOTIFY_INTERVAL_SEC,
        first=10,  # 봇 시작 10초 후 첫 스캔
        name="schedule_notifier",
        job_kwargs={
            # 이전 실행이 아직 돌고 있으면 새 실행 건너뜀 (APScheduler 경고 방지)
            "max_instances": 1,
            # interval 내에 놓친 trigger는 하나로 합산 (중복 누적 방지)
            "coalesce": True,
            # 놓친 trigger는 최대 30초 이내까지만 즉시 실행, 초과 시 폐기
            "misfire_grace_time": 30,
        },
    )
    log.info(f"🔔 일정 알림 스케줄러 등록 (interval={NOTIFY_INTERVAL_SEC}s)")
    # v3.23 — 콴텍봇 월간 리밸런싱 (24h 주기 검사 → 첫 영업일 09:30 푸시 + 멱등)
    job_queue.run_repeating(
        quant_monthly_rebalance,
        interval=REBALANCE_CHECK_INTERVAL_SEC,
        first=60,  # 봇 시작 60초 후 첫 검사 (시동 안정성)
        name="quant_rebalance",
        job_kwargs={"max_instances": 1, "coalesce": True,
                    "misfire_grace_time": 21600},
    )
    log.info(
        f"💼 콴텍봇 월간 리밸런싱 스케줄러 등록 "
        f"(매일 1회 검사 → 첫 영업일 {REBALANCE_HOUR:02d}:{REBALANCE_MINUTE:02d} 푸시)"
    )
    # v3.29 — 키움봇 주간 스캔 (6h 검사 → 매주 월 09:05 푸시)
    job_queue.run_repeating(
        kium_weekly_scan_job,
        interval=KIUM_CHECK_INTERVAL_SEC,
        first=90,
        name="kium_weekly_scan",
        job_kwargs={"max_instances": 1, "coalesce": True,
                    "misfire_grace_time": 10800},
    )
    log.info("📊 키움봇 주간 스캔 스케줄러 등록 (6h 주기 → 매주 월 09:05 푸시)")
    # v3.30 — IPO봇 주간 스캔 (6h 검사 → 매주 월 09:10 A등급↑ 푸시)
    job_queue.run_repeating(
        ipo_weekly_scan_job,
        interval=IPO_CHECK_INTERVAL_SEC,
        first=120,
        name="ipo_weekly_scan",
        job_kwargs={"max_instances": 1, "coalesce": True,
                    "misfire_grace_time": 10800},
    )
    log.info(
        "📋 IPO봇 주간 스캔 스케줄러 등록 (6h 주기 → 매주 월 09:10 A등급↑ 푸시)"
    )
    # v3.31/v3.44 — 장 중 실시간 손절·익절 모니터 (5분 간격, 장외 시간 자동 스킵)
    job_queue.run_repeating(
        intraday_monitor_job,
        interval=INTRADAY_MONITOR_INTERVAL_SEC,
        first=180,
        name="intraday_monitor",
        job_kwargs={"max_instances": 1, "coalesce": True, "misfire_grace_time": 60},
    )
    log.info(
        f"🔍 장 중 손절·익절 모니터 등록 ({INTRADAY_MONITOR_INTERVAL_SEC//60}분 간격 "
        "· 네이버 실시간+pykrx 폴백 · 평일 09:05~15:30 동작)"
    )
    # v3.62 — 대리 지표 시계열 적재 (가중치는 정하지 않는다 — 원자료만)
    job_queue.run_repeating(
        indicator_log_job,
        interval=INDICATOR_LOG_INTERVAL_SEC,
        first=660,
        name="indicator_log",
        job_kwargs={"max_instances": 1, "coalesce": True, "misfire_grace_time": 600},
    )
    log.info(f"📉 지표 시계열 적재 등록 (평일 {INDICATOR_LOG_HOUR}시 이후 "
             f"하루 1회 · 미확보도 기록)")

    # v3.61 — IPO 상장일 결과 정산 (배정수량 없이도 수익률은 잰다)
    job_queue.run_repeating(
        ipo_settle_job,
        interval=IPO_SETTLE_INTERVAL_SEC,
        first=540,
        name="ipo_settle",
        job_kwargs={"max_instances": 1, "coalesce": True, "misfire_grace_time": 600},
    )
    log.info("🏁 IPO 상장 결과 정산 등록 "
             f"({IPO_SETTLE_INTERVAL_SEC // 3600}시간 간격 · 전략은 wiki에서 읽음)")

    # v3.60 — 목표 주식 비중 추종 점검 (콴텍·키움 · 상태가 바뀔 때만 알림)
    job_queue.run_repeating(
        equity_drift_job,
        interval=EQUITY_DRIFT_INTERVAL_SEC,
        first=420,
        name="equity_drift",
        job_kwargs={"max_instances": 1, "coalesce": True, "misfire_grace_time": 300},
    )
    log.info("⚖️ 목표 주식 비중 점검 등록 "
             f"({EQUITY_DRIFT_INTERVAL_SEC // 3600}시간 간격 · "
             f"{'·'.join(EQUITY_DRIFT_SLOTS)} · 강제 매도 없음)")

    # v3.57 — IPO 슬롯 유휴 자본 파킹 (평일 09:30~15:00)
    job_queue.run_repeating(
        idle_cash_job,
        interval=IDLE_CASH_INTERVAL_SEC,
        first=300,
        name="idle_cash",
        job_kwargs={"max_instances": 1, "coalesce": True, "misfire_grace_time": 120},
    )
    log.info("💤 유휴 자본 파킹 등록 (IPO 슬롯 · 평일 09:30~15:00 · "
             f"{idle_cash.PARK_NAME})")

    # v3.40 — 기술적 신호 봇 (1시간 간격 · 평일 09:00~15:30 · 워치리스트 1시간봉)
    job_queue.run_repeating(
        technical_signal_job,
        interval=SIGNAL_CHECK_INTERVAL_SEC,
        first=240,
        name="technical_signal",
        job_kwargs={"max_instances": 1, "coalesce": True, "misfire_grace_time": 60},
    )
    log.info("📡 기술적 신호 봇 등록 (1시간 간격 · 평일 09:00~15:30 · 멱등)")
    # v3.64 — 시장 급락 긴급 대응 (30분 간격 · 상태 변화 시에만 알림)
    job_queue.run_repeating(
        emergency_job,
        interval=EMERGENCY_INTERVAL_SEC,
        first=180,
        name="emergency_response",
        job_kwargs={"max_instances": 1, "coalesce": True, "misfire_grace_time": 120},
    )
    log.info("🚨 급락 긴급 대응 등록 "
             "(VKOSPI p90 · 코스피 5일 p1 — 매도 없음, 신규 매수만 차단)")

    # v3.64 — VKOSPI 임계값 분기 재측정 (하루 1회 검사 · 90일마다 실제 재측정)
    job_queue.run_repeating(
        vkospi_threshold_review_job,
        interval=VKOSPI_REVIEW_INTERVAL_SEC,
        first=600,
        name="vkospi_threshold_review",
        job_kwargs={"max_instances": 1, "coalesce": True, "misfire_grace_time": 300},
    )
    log.info("📉 VKOSPI 임계값 분기 재측정 등록 "
             "(승인형 — 자동 갱신은 실측으로 기각)")

    # v3.43 — 봇작업 예약 디스패처: 60초마다 due 검사 → 실제 봇 실행·전송
    job_queue.run_repeating(
        action_dispatch_job,
        interval=60,
        first=30,
        name="action_dispatch",
        job_kwargs={"max_instances": 1, "coalesce": True, "misfire_grace_time": 55},
    )
    log.info("⏰ 봇작업 예약 디스패처 등록 (60초 검사 → 자연어로 등록한 작업 실행)")


def main() -> None:
    global TOKEN, ALLOWED_IDS
    _configure_logging()
    try:
        TOKEN, ALLOWED_IDS = load_config()
    except ConfigError as exc:
        sys.exit(f"❌ {exc}")
    _start_private_write_runtime()
    log.info(f"🤖 텔레그램 봇 시작 (허용 사용자: {len(ALLOWED_IDS)}명)")
    log.info(f"   마스터: {MASTER_MODEL} (라우팅)")
    log.info(f"   하위:   {LLM_MODEL} (지식봇)")
    log.info(f"   inbox:  {RAW_INBOX}")
    log.info(f"   메모리: chat_id 단위 in-memory (max {memory.max_turns}턴)")

    RAW_INBOX.mkdir(parents=True, exist_ok=True)

    app = Application.builder().token(TOKEN).build()
    # 2026-11-12 — 전에는 등록된 오류 핸들러가 없었다. 핸들러·잡에서 새어 나온 예외가
    # PTB 기본 로그("No error handlers are registered") 한 줄로만 남았다.
    app.add_error_handler(_on_error)

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("ping", cmd_ping))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("clear", cmd_clear))
    app.add_handler(CommandHandler("note", cmd_note))
    app.add_handler(CommandHandler("notes", cmd_notes))
    app.add_handler(CommandHandler("search", cmd_search))
    app.add_handler(CommandHandler("agent", cmd_agent))  # v3.42 범용 에이전트
    # v3.64 — **명령어 이름은 ASCII만 된다.** `/파라미터`로 등록했다가 봇이
    # 부팅 때마다 ValueError로 죽었다(2026-09-01). 한글은 handle_text 쪽에서 받는다.
    app.add_handler(CommandHandler("params", cmd_params))
    app.add_handler(CommandHandler("mode", cmd_mode_report))  # v3.64
    _setup_agent_tools()
    app.add_handler(CommandHandler("test_quant", cmd_test_quant))  # v3.30 강제 스캔
    app.add_handler(CommandHandler("test_kium", cmd_test_kium))  # v3.30 강제 스캔
    app.add_handler(CommandHandler("test_ipo", cmd_test_ipo))  # v3.30 강제 스캔
    # v3.30 IPO paper 승인 버튼
    app.add_handler(
        CallbackQueryHandler(handle_ipo_paper_callback, pattern=r"^ipo_paper:")
    )
    app.add_handler(MessageHandler(filters.Document.ALL, handle_document))
    # v3.29 콴텍봇 paper 매매 승인 버튼
    app.add_handler(
        CallbackQueryHandler(handle_quant_paper_callback, pattern=r"^quant_paper:")
    )
    # v3.29 키움봇 paper 매매 승인 버튼
    app.add_handler(
        CallbackQueryHandler(handle_kium_paper_callback, pattern=r"^kium_paper:")
    )
    # v3.64 — 파라미터 승인/취소
    app.add_handler(
        CallbackQueryHandler(handle_param_callback, pattern=r"^param:")
    )
    # v3.64 — VKOSPI 임계값 승인/유지
    app.add_handler(
        CallbackQueryHandler(handle_vkospi_threshold_callback,
                             pattern=r"^vkospi_th:")
    )
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_handler(
        MessageHandler(
            ~filters.TEXT & ~filters.COMMAND & ~filters.Document.ALL, handle_other
        )
    )

    # 일정 알림 스케줄러 (v3.6) — JobQueue가 없으면 안전 스킵
    if app.job_queue is not None:
        _seed_default_schedules()      # v3.43 — 예약작업이 비어 있으면 기본값
        _register_jobs(app.job_queue)
    else:
        log.warning(
            "⚠️ JobQueue 없음 — 일정 알림 비활성. PTB[job-queue] extra 설치 필요"
        )

    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
