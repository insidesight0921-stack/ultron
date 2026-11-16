"""test_ledger_invariants.py — 원장이 스스로와 맞는지 재는 검사 (hermetic)."""
from __future__ import annotations

import paper_db as pdb

import ledger_invariants as li

CAL = ["20260601", "20260602", "20260603"]


def _slots():
    return [{"id": 1, "name": "콴텍", "allocation_pct": 0.5, "current_capital": 500.0},
            {"id": 2, "name": "키움", "allocation_pct": 0.5, "current_capital": 500.0}]


def _t(tid, slot_id, side, qty, price, day="2026-06-01", ticker="005930", fees=0.0):
    return {"id": tid, "slot_id": slot_id, "ticker": ticker, "side": side,
            "quantity": qty, "price": price, "fees": fees,
            "executed_at": f"{day} 10:00:00"}


def test_a_clean_ledger_passes_every_check():
    slots = _slots()
    trades = [_t(1, 1, "buy", 2, 100.0, fees=1.0)]
    slots[0]["current_capital"] = 500.0 - 201.0
    positions = [{"slot_id": 1, "ticker": "005930", "quantity": 2}]

    checks = li.evaluate(slots, positions, trades, 1000.0, CAL)

    assert [c["ok"] for c in checks] == [True, True, True, True]


def test_cash_that_drifted_from_seed_plus_trades_is_named():
    """2026-10-27 — 슬롯 현금이 시드 기준보다 500만원씩 많았다."""
    slots = _slots()
    slots[1]["current_capital"] += 50.0
    check = li.check_cash(slots, [], 1000.0)
    assert check["ok"] is False and "키움" in check["detail"] and "+50" in check["detail"]


def test_a_trade_row_without_its_position_is_caught():
    """거래 행만 남고 포지션이 안 바뀐 상태(원자적이지 않던 쓰기의 흔적)."""
    check = li.check_positions([], [_t(1, 1, "buy", 2, 100.0)])
    assert check["ok"] is False and "005930" in check["detail"]


def test_selling_more_than_was_bought_is_caught():
    trades = [_t(1, 1, "buy", 1, 100.0), _t(2, 1, "sell", 3, 100.0)]
    assert li.check_positions([], trades)["ok"] is False


def test_replay_cash_must_match_the_db():
    slots = _slots()
    trades = [_t(1, 1, "buy", 2, 100.0)]
    slots[0]["current_capital"] = 300.0
    assert li.check_replay(slots, trades, 1000.0, CAL)["ok"] is True
    slots[0]["current_capital"] = 500.0          # 매수가 현금에 반영되지 않았다
    assert li.check_replay(slots, trades, 1000.0, CAL)["ok"] is False


def test_todays_trades_after_the_calendar_still_reconcile():
    """**2026-11-16.** 지수는 16:20에 들어온다 — 장중 체결은 그때까지 달력 밖이다.

    처음 판본은 그것을 "지수 캐시가 낡았다"로 실패시켜 오전 내내 경보가 떴다.
    현금 대조는 가격이 필요 없으므로 그 날짜를 이어 붙여 그대로 맞춘다.
    """
    slots = _slots()
    trades = [_t(1, 1, "buy", 2, 100.0), _t(2, 1, "sell", 1, 120.0, day="2026-06-09")]
    slots[0]["current_capital"] = 500.0 - 200.0 + 120.0
    check = li.check_replay(slots, trades, 1000.0, CAL)
    assert check["ok"] is True and "이후 거래 1건" in check["detail"]


def test_a_cash_mismatch_after_the_calendar_is_still_caught():
    slots = _slots()
    trades = [_t(1, 1, "sell", 1, 120.0, day="2026-06-09")]
    slots[0]["current_capital"] = 500.0          # 매도 대금이 현금에 안 들어왔다
    assert li.check_replay(slots, trades, 1000.0, CAL)["ok"] is False


def test_allocation_must_sum_to_one():
    """2026-08-29 — 합계 110%."""
    slots = _slots() + [{"id": 3, "name": "마이퀀트", "allocation_pct": 0.1,
                         "current_capital": 100.0}]
    check = li.check_allocation(slots)
    assert check["ok"] is False and "110.0%" in check["detail"]


def test_run_against_a_real_sqlite_ledger(tmp_path):
    """`paper_db`가 쓴 원장은 불변식을 지킨다 — 쓰기 경로와 검사가 같은 식을 쓴다."""
    db = tmp_path / "paper.db"
    pdb.ensure_seed(db_path=db, seed_capital=100_000_000)
    pdb.record_buy("콴텍", "005930", "삼성전자", 10, 70_000, db_path=db)
    pdb.record_buy("키움", "000660", "SK하이닉스", 5, 200_000, db_path=db)
    pdb.record_sell("콴텍", "005930", 4, 71_000, db_path=db)

    slots, positions, trades, seed = li.load(db)
    checks = li.evaluate(slots, positions, trades, seed, [])

    assert [c["ok"] for c in checks[:3]] == [True, True, True]


def test_run_without_a_ledger_is_silent(tmp_path):
    assert li.run(tmp_path / "missing.db") == []
