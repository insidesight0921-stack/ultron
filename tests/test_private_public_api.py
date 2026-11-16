"""Private 계층 바깥(봇·UI)이 import하는 이름은 정리 중에도 깨지면 안 된다.

2026-11-12 정리(활성화 검사 단순화·마이그레이션 도구 보관·중복 병합) 때 고정한 목록이다.
이 프로세스들은 launchd로 24시간 돌고, 다음 재시작 때 이 트리의 코드를 그대로 읽는다 —
이름 하나가 사라지면 import 단계에서 죽는다.
"""
from __future__ import annotations

import ast
import importlib
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"

# 2026-11-12 현재 telegram_bot.py·paper_ui.py·schedule_bot.py·watchlist_bot.py 등이 쓰는 이름
FROZEN = {
    "private_write_runtime": ("PrivateWriteRuntimeError", "load_private_write_runtime_bundle"),
    "private_write_cutover": ("PrivateWriteCutoverError",),
    "private_write_readiness": ("PrivateWriteReadinessError",),
    "private_data_api_client": ("PrivateAPIError", "PrivateDataClient", "private_api_enabled"),
    "private_schedule_write_consumer": ("ScheduleExecutionResult", "ScheduleWriteExecutor"),
    "private_watchlist_write_consumer": ("WatchlistWriteExecutor",),
    "private_paper_write_contract": ("PAPER_TRADE_OPERATIONS", "normalize_paper_slot_id"),
    "private_paper_write_readiness": ("PAPER_TARGET_CALLER_POLICIES", "paper_caller_policy"),
    "private_write_contract": ("normalize_idempotency_key",),
    "private_data_security": (
        "PRIVATE_CACHE_FILES", "PRIVATE_DB_NAMES", "backup_database",
        "database_signature", "verify_database",
    ),
}
# 봇·UI가 런타임 번들에서 부르는 메서드·속성
BUNDLE_SURFACE = (
    "build_api_writer", "build_client", "build_executor",
    "build_schedule_api_writer", "build_schedule_executor",
    "build_paper_api_writer", "build_paper_client", "build_paper_executor",
    "schedule_writes_enabled", "paper_writes_enabled",
    "activation_permit", "paper_activation_permit",
)


@pytest.mark.parametrize("module_name", sorted(FROZEN))
def test_frozen_names_still_import(module_name):
    module = importlib.import_module(module_name)
    for name in FROZEN[module_name]:
        assert hasattr(module, name), f"{module_name}.{name}"


def test_gate_errors_are_runtime_errors_the_consumers_already_catch():
    """telegram_bot은 세 예외를 이름으로, paper_ui·8091은 RuntimeError/ValueError로 잡는다."""
    from private_write_cutover import PrivateWriteCutoverError
    from private_write_readiness import PrivateWriteReadinessError
    from private_write_runtime import PrivateWriteRuntimeError

    for error in (PrivateWriteRuntimeError, PrivateWriteReadinessError, PrivateWriteCutoverError):
        assert issubclass(error, RuntimeError)
    assert str(PrivateWriteRuntimeError("x_code")).endswith("x_code")
    assert "a, b" in str(PrivateWriteReadinessError(("a", "b")))


def test_runtime_bundle_keeps_the_surface_the_consumers_call():
    from private_write_runtime import PrivateWriteRuntimeBundle

    for name in BUNDLE_SURFACE:
        assert hasattr(PrivateWriteRuntimeBundle, name) or name in getattr(
            PrivateWriteRuntimeBundle, "__dataclass_fields__", {}
        ), name


def _private_imports(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("private_"):
            for alias in node.names:
                yield node.module, alias.name
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("private_"):
                    yield alias.name, None


def test_every_private_name_imported_by_any_script_resolves():
    """목록에 없는 새 import가 생겨도 잡는다 — scripts/*.py 전체를 훑는다."""
    missing = []
    for path in sorted(SCRIPTS.glob("*.py")):
        for module_name, name in _private_imports(path):
            if not (SCRIPTS / f"{module_name}.py").is_file():
                missing.append(f"{path.name}: {module_name} (모듈 없음)")
                continue
            if name is not None and name != "*":
                module = importlib.import_module(module_name)
                if not hasattr(module, name):
                    missing.append(f"{path.name}: {module_name}.{name}")
    assert missing == []


def test_nothing_under_scripts_or_tests_imports_the_archive():
    root = SCRIPTS.parent
    archived = {
        path.stem for path in (root / "archive").rglob("*.py")
        if not path.stem.startswith("test_")
    } - {path.stem for path in SCRIPTS.glob("*.py")}
    assert archived, "보관소가 비어 있으면 이 테스트는 의미가 없다"
    offenders = []
    for path in sorted(list(SCRIPTS.glob("*.py")) + list((root / "tests").glob("*.py"))):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            elif isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            for name in names:
                if name.split(".")[0] in archived or name.startswith("archive"):
                    offenders.append(f"{path.name}: {name}")
    assert offenders == []
