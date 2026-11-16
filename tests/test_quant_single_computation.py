"""콴텍 월간 추천은 **한 번** 계산하고, 믿을 수 없으면 실행 버튼을 붙이지 않는다.

**2026-11-12.** 예전에는 보여 줄 글·국면·실행 목록을 세 번 따로 계산했다. 종목 시세
조회가 호출마다 다르게 실패하므로 승인한 목록과 사는 목록이 달라질 수 있었고, 시세를
못 얻은 보유 종목은 추천에서 빠져 **탈락으로 읽혔다**(승인하면 팔린다).
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test-token")
os.environ.setdefault("ALLOWED_TELEGRAM_USER_ID", "1")

import telegram_bot as tb  # noqa: E402

SOURCE = Path(__file__).resolve().parents[1] / "scripts" / "telegram_bot.py"


def _bundle(**kw):
    base = dict(text="추천 글", recs=[{"ticker": "005930"}], phase="Expansion",
                ok=True, error="", coverage={"held_unscored": []})
    base.update(kw)
    return SimpleNamespace(**base)


def test_a_complete_computation_can_be_executed():
    assert tb._quant_executable(_bundle()) == (True, "")


def test_an_empty_recommendation_is_not_executable():
    ok, why = tb._quant_executable(_bundle(recs=[], error="국면 계산 실패"))
    assert ok is False and "국면 계산 실패" in why


def test_low_coverage_is_not_executable(monkeypatch):
    import quant_bot

    monkeypatch.setattr(quant_bot, "coverage_problems",
                        lambda coverage: ["커버리지 72% (기준 90%)"])
    ok, why = tb._quant_executable(_bundle(ok=False))
    assert ok is False and "72%" in why


def test_a_held_ticker_without_a_score_blocks_execution():
    """점수를 못 낸 보유 종목은 탈락이 아니다 — 승인하면 팔리므로 실행을 막는다."""
    ok, why = tb._quant_executable(
        _bundle(coverage={"held_unscored": ["000660"]}))
    assert ok is False and "000660" in why and "탈락" in why


def _function(name: str) -> ast.AST:
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    return next(node for node in ast.walk(tree)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name == name)


def _names_used(node: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def test_the_monthly_job_computes_the_recommendation_once():
    """글과 목록을 따로 계산하는 옛 호출(`quant_run`·`quant_snapshot`·`quant_recommend`)이
    월간 잡에 다시 들어오면 승인한 목록과 사는 목록이 또 갈린다."""
    job = next(
        node for node in ast.walk(ast.parse(SOURCE.read_text(encoding="utf-8")))
        if isinstance(node, ast.AsyncFunctionDef)
        and "quant_recommend_bundle" in _names_used(node)
        and node.name != "cmd_test_quant")
    used = _names_used(job)
    assert "quant_recommend_bundle" in used
    assert not {"quant_run", "quant_snapshot", "quant_recommend"} & used
    assert "_quant_executable" in used


def test_the_manual_command_uses_the_same_single_computation():
    used = _names_used(_function("cmd_test_quant"))
    assert "quant_recommend_bundle" in used
    assert not {"quant_run", "quant_snapshot", "quant_recommend"} & used
