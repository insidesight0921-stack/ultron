from __future__ import annotations

import ast
from dataclasses import replace
from pathlib import Path

import pytest

from paper_trade_identity import (
    PAPER_DIRECT_WRITER_INVENTORY,
    PAPER_IDENTITY_CALLERS,
    build_paper_trade_write_identity,
    validate_paper_trade_write_identity,
)
from telegram_write_identity import build_watchlist_write_identity


ROOT = Path(__file__).resolve().parents[1]


def _identity(**overrides):
    values = {
        "caller": "telegram-kium",
        "operation": "paper.buy",
        "slot_id": 2,
        "actor_id": "telegram-user-123456",
        "source_event_id": "callback-update-987654",
        "item_key": "batch-item-0",
    }
    values.update(overrides)
    return build_paper_trade_write_identity(**values)


def _writer_name(node):
    """record_buy/record_sell을 **호출이든 참조든** 같게 본다.

    2026-08-28에 직접 쓰기를 `_direct_paper_write(_pdb.record_buy, ...)` 형태로
    감쌌다(잠금 상태에서 원본 DB 직접 쓰기를 거부하려고). 호출만 세던 탐지기는
    그 순간 telegram_bot의 직접 쓰기를 **하나도 못 보게** 됐다 — 목록이 비면
    "직접 쓰기가 없다"로 읽혀서, 감시하려던 것이 사라진다.
    """
    if isinstance(node, ast.Call):
        node = node.func
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return ""


def _direct_calls(module_name):
    source = (ROOT / "scripts" / module_name).read_text(encoding="utf-8")
    tree = ast.parse(source)
    found = set()
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        operations = set()
        for child in ast.walk(node):
            name = _writer_name(child)
            if name == "record_buy":
                operations.add("paper.buy")
            elif name == "record_sell":
                operations.add("paper.sell")
        if operations:
            found.add((node.name, frozenset(operations)))
    return found


def _is_executor_none_guard(test, executor_name):
    return (
        isinstance(test, ast.Compare)
        and isinstance(test.left, ast.Name)
        and test.left.id == executor_name
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.Is)
        and len(test.comparators) == 1
        and isinstance(test.comparators[0], ast.Constant)
        and test.comparators[0].value is None
    )


# 2026-11-12: telegram_bot의 "executor 없으면 직접, 있으면 Private API" 분기 7벌이
# 통로 하나(`_paper_write` — `_paper_buy`/`_paper_sell`은 그 얇은 포장)로 합쳐졌다.
# 호출부는 직접 쓰기 함수를 **통로의 첫 인자로 넘기기만** 하고, executor 판단은 통로가
# 한다. 그래서 통로에 넘긴 참조는 보호된 것으로 본다. 통로 자체가 executor가 있을 때
# 직접 쓰기에 닿지 않는다는 것은 `test_paper_write_gateway.py`가 실행으로 확인한다.
_WRITE_GATEWAYS = {"_paper_write", "_paper_buy", "_paper_sell"}


def _unguarded_direct_calls(function, executor_name):
    found = []

    def walk(node, guarded=False):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id in _WRITE_GATEWAYS and node.args):
            walk(node.args[0], True)
            for child in list(node.args[1:]) + [kw.value for kw in node.keywords]:
                walk(child, guarded)
            return
        if isinstance(node, ast.If):
            direct_fallback = _is_executor_none_guard(node.test, executor_name)
            for child in node.body:
                walk(child, guarded or direct_fallback)
            for child in node.orelse:
                walk(child, guarded)
            return
        name = _writer_name(node)
        if name in {"record_buy", "record_sell"} and not guarded:
            found.append((name, node.lineno))
        for child in ast.iter_child_nodes(node):
            walk(child, guarded)

    walk(function)
    return found


def test_direct_paper_writer_inventory_matches_every_production_callsite():
    expected = {}
    for policy in PAPER_DIRECT_WRITER_INVENTORY:
        expected.setdefault(policy.module, set()).add(
            (policy.function, policy.operations)
        )

    actual = {}
    for path in (ROOT / "scripts").glob("*.py"):
        calls = _direct_calls(path.name)
        if calls:
            actual[path.name] = calls

    assert actual == expected


def test_operational_direct_calls_are_reachable_only_when_v3_executor_is_absent():
    executor_by_module = {
        "paper_ui.py": "_PAPER_WRITE_EXECUTOR",
        "telegram_bot.py": "_PRIVATE_PAPER_WRITE_EXECUTOR",
    }
    operational = [
        policy
        for policy in PAPER_DIRECT_WRITER_INVENTORY
        if policy.target_mode == "private-client"
    ]

    for module_name, executor_name in executor_by_module.items():
        source = (ROOT / "scripts" / module_name).read_text(encoding="utf-8")
        tree = ast.parse(source)
        functions = {
            node.name: node
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        for policy in operational:
            if policy.module != module_name:
                continue
            assert _unguarded_direct_calls(functions[policy.function], executor_name) == []


def test_inventory_assigns_single_future_db_writer_and_retires_cli_direct_path():
    operational = [
        policy
        for policy in PAPER_DIRECT_WRITER_INVENTORY
        if policy.target_mode == "private-client"
    ]
    # 6번째는 2026-08-28에 드러난 대기 큐 체결(`_drain_pending_orders`)이다.
    # 목록에 없었던 것이 아니라 **탐지기가 못 보고 있었다** — 참조로 넘기는
    # `asyncio.to_thread(_pdb.record_buy, ...)` 형태였기 때문이다.
    # 7번째는 2026-08-29에 추가한 IPO 슬롯 유휴 자본 파킹이다.
    assert len(operational) == 7
    assert {policy.target_owner for policy in operational} == {"private-data-api"}
    pending = next(
        policy for policy in PAPER_DIRECT_WRITER_INVENTORY
        if policy.key == "telegram-pending"
    )
    assert pending.operations == {"paper.buy"}
    cli = next(policy for policy in PAPER_DIRECT_WRITER_INVENTORY if policy.key == "operator-cli")
    assert cli.target_owner == "none"
    assert cli.target_mode == "retire-direct-rollback-only"
    # 2026-11-12: backup-clone 리허설 도구는 archive로 보관돼 목록에서 빠졌다.
    assert not any(
        policy.key == "verified-backup-clone-rehearsal"
        for policy in PAPER_DIRECT_WRITER_INVENTORY
    )
    intraday = next(
        policy for policy in PAPER_DIRECT_WRITER_INVENTORY if policy.key == "telegram-intraday"
    )
    assert intraday.operations == {"paper.sell"}
    assert intraday.approval_mode == "policy-auto-sell-only"


def test_same_source_coordinates_produce_same_retry_identity():
    first = _identity()
    second = _identity()

    assert first == second
    assert first.operation == "paper.buy"
    assert first.slot_id == 2
    assert first.idempotency_key.startswith("paper-telegram-kium-")


@pytest.mark.parametrize(
    "field,value",
    [
        ("caller", "telegram-quant"),
        ("operation", "paper.sell"),
        ("slot_id", 1),
        ("actor_id", "telegram-user-123457"),
        ("source_event_id", "callback-update-987655"),
        ("item_key", "batch-item-1"),
    ],
)
def test_each_identity_coordinate_change_creates_a_distinct_identity(field, value):
    original = _identity()
    changed = _identity(**{field: value})

    assert changed.request_id != original.request_id
    assert changed.approval_id != original.approval_id
    assert changed.idempotency_key != original.idempotency_key


def test_identity_retains_no_actor_event_item_or_trade_payload_plaintext():
    identity = _identity()
    rendered = repr(identity)

    for private_value in (
        "123456",
        "987654",
        "batch-item-0",
        "005930",
        "삼성전자",
        "80000",
    ):
        assert private_value not in rendered


def test_payload_values_are_not_identity_inputs_and_drift_keeps_same_identity():
    first = _identity()
    retry_after_payload_edit = _identity()

    assert first == retry_after_payload_edit


def test_paper_identity_is_domain_separated_from_existing_telegram_identity():
    paper = _identity()
    watchlist = build_watchlist_write_identity(
        update_id=987654,
        chat_id=-100123456789,
        user_id=123456,
        message_id=1,
        action="add",
    )

    assert paper.request_id != watchlist.request_id
    assert paper.approval_id != watchlist.approval_id
    assert paper.idempotency_key != watchlist.idempotency_key


@pytest.mark.parametrize(
    "overrides",
    [
        {"caller": "operator-cli"},
        {"caller": "unknown"},
        {"operation": "paper.subscribe"},
        {"slot_id": 0},
        {"actor_id": ""},
        {"source_event_id": None},
        {"item_key": "bad\nitem"},
        {"item_key": "x" * 201},
        {"caller": "telegram-intraday", "operation": "paper.buy"},
        {"caller": "telegram-pending", "operation": "paper.sell"},
    ],
)
def test_invalid_or_policy_forbidden_identity_input_is_rejected(overrides):
    with pytest.raises(ValueError):
        _identity(**overrides)


def test_identity_validation_rejects_scope_mismatch_and_tampering():
    identity = _identity()
    assert validate_paper_trade_write_identity(
        identity,
        caller="telegram-kium",
        operation="paper.buy",
        slot_id=2,
    ) is identity
    with pytest.raises(ValueError, match="scope does not match"):
        validate_paper_trade_write_identity(
            identity,
            caller="telegram-quant",
            operation="paper.buy",
            slot_id=2,
        )
    with pytest.raises(ValueError, match="UUID"):
        validate_paper_trade_write_identity(
            replace(identity, request_id="not-a-uuid"),
            caller="telegram-kium",
            operation="paper.buy",
            slot_id=2,
        )


def test_identity_caller_allowlist_matches_future_runtime_policies():
    target_callers = {
        policy.current_owner
        for policy in PAPER_DIRECT_WRITER_INVENTORY
        if policy.target_mode == "private-client"
    }
    # 예전엔 모르는 owner를 전부 telegram-quant로 접어 세서, 목록에서 빠진 대기 큐
    # (telegram-pending)가 드러나지 않았다(2026-10-28). 이름을 하나씩 맞춘다.
    owner_to_caller = {
        "paper-ui": "paper-ui",
        "telegram-intraday-monitor": "telegram-intraday",
        "telegram-kium-callback": "telegram-kium",
        "telegram-quant-callback": "telegram-quant",
        "telegram-pending-drain": "telegram-pending",
        "telegram-idle-cash-direct": "telegram-idle-cash",
    }
    assert target_callers == set(owner_to_caller)
    assert {owner_to_caller[o] for o in target_callers} == PAPER_IDENTITY_CALLERS


def test_pending_queue_identity_is_buy_only():
    # 장외 승인분을 개장 후 체결하는 대기 큐 (2026-10-28)
    assert _identity(caller="telegram-pending", operation="paper.buy")
