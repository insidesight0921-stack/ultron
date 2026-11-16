#!/usr/bin/env python3
"""Paper 쓰기의 호출자 정책표와 paper.db 스키마 전제.

**이 표가 실제 규칙이다.** `paper_trade_identity`(요청 식별자 발급)와
`PaperTradeWriteExecutor.require_ready`(실행 직전 검사)가 여기서 읽어, 표에 없는
호출자·동작·승인 방식은 Private API에 닿기 전에 거부된다.

2026-11-12까지는 활성화 번들 JSON에도 이 표의 사본이 있었고 기동할 때 둘을 대조했다.
코드의 표를 고치면 번들을 재발급해야 서비스가 떴고(2026-11-10 `--adopt-code-policies`),
대조가 지키는 것은 "사본이 원본과 같다"뿐이었다. 사본 대조는 없앴다 — 표는 하나다.
"""
from __future__ import annotations

from dataclasses import dataclass


# paper.db에 쓰기를 켜기 전에 있어야 하는 테이블과, 비어 있으면 안 되는 테이블.
# 슬롯이 0개인 paper.db는 시드 전이거나 **엉뚱한 파일**이다 — 거기에 체결을 쓰면 안 된다.
PAPER_REQUIRED_TABLES = frozenset({"portfolios", "slots", "positions", "trades"})
PAPER_NON_EMPTY_TABLES = ("slots",)
PAPER_EXPLICIT_APPROVAL_MODE = "explicit-user"
PAPER_POLICY_APPROVAL_MODE = "policy-auto-sell-only"
# 사람 승인 없이 사고팔되, 종목·슬롯이 고정된 파킹만(idle_cash.PARK_TICKER/PARK_SLOT).
# 그 제한은 consumer가 이 모드 이름을 보고 건다.
PAPER_PARK_APPROVAL_MODE = "policy-auto-park-only"
PAPER_POLICY_APPROVAL_MODES = frozenset({PAPER_POLICY_APPROVAL_MODE, PAPER_PARK_APPROVAL_MODE})


@dataclass(frozen=True, order=True)
class PaperCallerPolicy:
    caller: str
    operations: tuple[str, ...]
    approval_mode: str

    def __post_init__(self) -> None:
        if not isinstance(self.caller, str) or not isinstance(
            self.approval_mode, str
        ):
            raise TypeError("Paper caller policy text fields must be strings")
        if not isinstance(self.operations, tuple) or any(
            not isinstance(operation, str) for operation in self.operations
        ):
            raise TypeError("Paper caller policy operations must be strings")


PAPER_TARGET_CALLER_POLICIES = (
    PaperCallerPolicy(
        caller="paper-ui",
        operations=("paper.buy", "paper.sell"),
        approval_mode=PAPER_EXPLICIT_APPROVAL_MODE,
    ),
    PaperCallerPolicy(
        caller="telegram-intraday",
        operations=("paper.sell",),
        approval_mode=PAPER_POLICY_APPROVAL_MODE,
    ),
    PaperCallerPolicy(
        caller="telegram-kium",
        operations=("paper.buy", "paper.sell"),
        approval_mode=PAPER_EXPLICIT_APPROVAL_MODE,
    ),
    PaperCallerPolicy(
        caller="telegram-quant",
        operations=("paper.buy", "paper.sell"),
        approval_mode=PAPER_EXPLICIT_APPROVAL_MODE,
    ),
    # 2026-11-10: 아래 둘은 10-28에 consumer만 열고 여기에는 없었다.
    # 이 표가 **유일한 규칙표**다 — identity·consumer가 여기서 읽는다.
    # 장외 승인분을 개장 후 체결하는 대기 큐 — 승인은 장외에 사람이 이미 했다
    PaperCallerPolicy(
        caller="telegram-pending",
        operations=("paper.buy",),
        approval_mode=PAPER_EXPLICIT_APPROVAL_MODE,
    ),
    # IPO 슬롯 유휴 자본 파킹(TIGER 단기통안채) — 사람 승인 없음
    PaperCallerPolicy(
        caller="telegram-idle-cash",
        operations=("paper.buy", "paper.sell"),
        approval_mode=PAPER_PARK_APPROVAL_MODE,
    ),
)


def paper_caller_policy(caller: object) -> PaperCallerPolicy | None:
    """호출자 이름 → 정책(없으면 None)."""
    name = str(caller or "").strip().lower()
    return next((p for p in PAPER_TARGET_CALLER_POLICIES if p.caller == name), None)
