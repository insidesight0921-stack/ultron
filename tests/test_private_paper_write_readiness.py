"""Paper 호출자 정책표가 **실제 규칙**인지 확인한다.

2026-11-12까지 이 파일은 활성화 번들의 정책표 사본을 코드 표와 대조하는 readiness를
검사했다. 사본 대조는 없앴고, 표는 identity 발급과 executor 실행 직전 검사에서 쓰인다
(executor 쪽 거부는 test_private_paper_write_consumer.py가 본다).
"""
from __future__ import annotations

from pathlib import Path

import pytest

import paper_db
import paper_trade_identity
from private_paper_write_readiness import (
    PAPER_EXPLICIT_APPROVAL_MODE,
    PAPER_NON_EMPTY_TABLES,
    PAPER_PARK_APPROVAL_MODE,
    PAPER_POLICY_APPROVAL_MODE,
    PAPER_POLICY_APPROVAL_MODES,
    PAPER_REQUIRED_TABLES,
    PAPER_TARGET_CALLER_POLICIES,
    PaperCallerPolicy,
    paper_caller_policy,
)
from private_write_readiness import assess_private_database


def test_policy_table_is_the_exact_reviewed_matrix():
    """표를 고치면 이 테스트도 같이 고쳐야 한다 — 누가 무엇을 승인 없이 할 수 있는지가 여기 있다."""
    assert {
        policy.caller: (policy.operations, policy.approval_mode)
        for policy in PAPER_TARGET_CALLER_POLICIES
    } == {
        "paper-ui": (("paper.buy", "paper.sell"), PAPER_EXPLICIT_APPROVAL_MODE),
        "telegram-intraday": (("paper.sell",), PAPER_POLICY_APPROVAL_MODE),
        "telegram-kium": (("paper.buy", "paper.sell"), PAPER_EXPLICIT_APPROVAL_MODE),
        "telegram-quant": (("paper.buy", "paper.sell"), PAPER_EXPLICIT_APPROVAL_MODE),
        "telegram-pending": (("paper.buy",), PAPER_EXPLICIT_APPROVAL_MODE),
        "telegram-idle-cash": (("paper.buy", "paper.sell"), PAPER_PARK_APPROVAL_MODE),
    }


def test_only_the_parking_policy_may_buy_without_a_person():
    unattended_buyers = {
        policy.caller
        for policy in PAPER_TARGET_CALLER_POLICIES
        if policy.approval_mode in PAPER_POLICY_APPROVAL_MODES
        and "paper.buy" in policy.operations
    }
    assert unattended_buyers == {"telegram-idle-cash"}


def test_caller_lookup_normalizes_and_rejects_unknown_callers():
    assert paper_caller_policy(" Paper-UI ").caller == "paper-ui"
    for unknown in ("", None, "telegram", "paper-ui2", "operator-cli"):
        assert paper_caller_policy(unknown) is None


def test_policy_rejects_non_string_fields():
    with pytest.raises(TypeError):
        PaperCallerPolicy(caller=1, operations=("paper.buy",), approval_mode="x")
    with pytest.raises(TypeError):
        PaperCallerPolicy(caller="a", operations=["paper.buy"], approval_mode="x")


def test_identity_issuer_reads_the_same_table():
    assert paper_trade_identity.PAPER_IDENTITY_CALLERS == {
        policy.caller for policy in PAPER_TARGET_CALLER_POLICIES
    }
    with pytest.raises(ValueError):
        paper_trade_identity.build_paper_trade_write_identity(
            caller="telegram-intraday",
            operation="paper.buy",  # 장중 모니터는 매도만
            slot_id=1,
            actor_id="a",
            source_event_id="e",
            item_key="k",
        )


def test_no_second_copy_of_the_table_is_compared_at_startup():
    """번들 속 사본과 대조하던 코드가 되살아나면 정책표 수정이 다시 재발급을 요구한다."""
    source = (
        Path(__file__).resolve().parents[1] / "scripts" / "private_write_runtime.py"
    ).read_text(encoding="utf-8")
    assert "PAPER_TARGET_CALLER_POLICIES" not in source
    assert "caller_policies" in source  # 읽지 않는 필드로 문서화돼 있다


def test_seeded_paper_database_satisfies_the_schema_requirement(tmp_path):
    database = (tmp_path / "private" / "paper.db").resolve()
    paper_db.ensure_seed(db_path=database, seed_capital=100_000_000)
    database.chmod(0o600)
    for sidecar in database.parent.glob("paper.db-*"):
        sidecar.chmod(0o600)
    assert assess_private_database(
        database,
        required_tables=PAPER_REQUIRED_TABLES,
        non_empty_tables=PAPER_NON_EMPTY_TABLES,
    ) == ()
