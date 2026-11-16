"""ledger_invariants.py — 페이퍼 원장이 **스스로와 맞는지** 재는 검사 (2026-11-12)

왜 있나. 원장의 숫자는 세 군데에 따로 산다 — 거래 기록(`trades`), 보유(`positions`),
슬롯 현금(`slots.current_capital`). 셋은 한 가지 사실의 세 가지 표현이라 서로 맞아야
하는데, **맞는지 보는 코드가 없었다.** 그래서 어긋남이 매번 한참 뒤에, 다른 것을
추적하다가 드러났다.

  - 2026-08-29 슬롯 비중 합계 110% — 시드 1억이 아닌 1.1억에서 자산곡선이 시작했다.
  - 2026-10-27 슬롯 현금이 시드 기준보다 500만원씩 많았다 — 두 달 동안 봇이 없는 돈으로
    사고 있었다.
  - 자산곡선 재생이 달력에 없는 날의 거래를 버렸다(2026-11-12 수정) — 재생 현금과
    DB 현금을 대조했다면 첫 거래에서 보였을 일이다.

무엇을 재나 (전부 순수 함수, I/O는 맨 아래 `load`·`run`뿐):

  1. 슬롯 현금 = 시드(비중 × 포트폴리오 시드) + 거래 합       → `check_cash`
  2. 보유 수량 = 거래 순합(매수 − 매도)                       → `check_positions`
  3. 자산곡선 재생이 끝난 현금 = DB 슬롯 현금                 → `check_replay`
  4. 슬롯 비중 합계 = 100%                                    → `check_allocation`

무엇을 하지 않나: **고치지 않는다.** 어긋남을 고치는 일은 사람이 원인을 본 뒤
`migrate_slot_cash` 같은 운영자 도구로 한다. 여기서는 판정만 한다.
"""
from __future__ import annotations

import logging
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Iterable, Optional

log = logging.getLogger("ledger_invariants")

CASH_TOL = 1.0          # 원 — 부동소수 누적 오차는 어긋남이 아니다
ALLOCATION_TOL = 1e-6


def _check(name: str, problems: list[str], ok_detail: str) -> dict:
    return {"name": name, "ok": not problems,
            "detail": ok_detail if not problems else " / ".join(problems[:4])
            + (f" 외 {len(problems) - 4}건" if len(problems) > 4 else "")}


def expected_cash(seed: float, trades: Iterable[dict]) -> float:
    """시드 + 거래 기록 → 지금 있어야 할 현금(순수). `paper_db`가 현금을 움직이는 식."""
    cash = float(seed)
    for t in trades:
        qty = int(t.get("quantity") or 0)
        price = float(t.get("price") or 0)
        fees = float(t.get("fees") or 0)
        if t.get("side") == "buy":
            cash -= qty * price + fees
        elif t.get("side") == "sell":
            cash += qty * price - fees
    return cash


def check_cash(slots: list[dict], trades: list[dict], seed_total: float,
               *, tol: float = CASH_TOL) -> dict:
    """슬롯 현금 = 시드 + 거래 합."""
    problems = []
    for slot in slots:
        mine = [t for t in trades if t.get("slot_id") == slot["id"]]
        want = expected_cash(float(slot.get("allocation_pct") or 0) * seed_total, mine)
        diff = float(slot.get("current_capital") or 0) - want
        if abs(diff) > tol:
            problems.append(f"{slot.get('name')}: DB가 {diff:+,.0f}원")
    return _check("원장: 슬롯 현금 = 시드 + 거래 합", problems,
                  f"{len(slots)}개 슬롯 일치")


def net_quantities(trades: Iterable[dict]) -> dict[tuple, int]:
    """(slot_id, ticker) → 매수 − 매도 수량(순수). 0은 싣지 않는다."""
    net: dict[tuple, int] = {}
    for t in trades:
        key = (t.get("slot_id"), str(t.get("ticker")))
        qty = int(t.get("quantity") or 0)
        net[key] = net.get(key, 0) + (qty if t.get("side") == "buy" else -qty)
    return {k: v for k, v in net.items() if v != 0}


def check_positions(positions: list[dict], trades: list[dict]) -> dict:
    """보유 수량 = 거래 순합. 음수 순합(보유보다 많이 판 기록)도 여기서 걸린다."""
    held = {(p.get("slot_id"), str(p.get("ticker"))): int(p.get("quantity") or 0)
            for p in positions if int(p.get("quantity") or 0) != 0}
    net = net_quantities(trades)
    problems = []
    for key in sorted(set(held) | set(net), key=str):
        if held.get(key, 0) != net.get(key, 0):
            problems.append(f"슬롯{key[0]} {key[1]}: 보유 {held.get(key, 0)} "
                            f"≠ 거래 순합 {net.get(key, 0)}")
    return _check("원장: 보유 수량 = 거래 순합", problems,
                  f"{len(held)}개 포지션 일치")


def check_replay(slots: list[dict], trades: list[dict], seed_total: float,
                 calendar: list[str], *, tol: float = CASH_TOL) -> dict:
    """자산곡선 재생이 끝난 현금 = DB 슬롯 현금.

    달력(KOSPI 지수 캐시의 날짜열)보다 뒤의 거래는 **현금 대조에 한해** 그 날짜를
    달력 끝에 이어 붙여 재생한다. 현금은 가격 없이 셀 수 있다.

    처음 판본(2026-11-12)은 그런 거래가 있으면 "지수 캐시가 낡았다"로 실패했다.
    그런데 지수는 매일 16:20에 들어오므로 **장중 체결은 그날 오후까지 늘 달력 밖이다** —
    11-16 장중 손절 3건으로 오전 내내 실패가 떴다. 달력이 정말 낡은 것은
    "KOSPI 지수 캐시" 신선도 행이 따로 잡는다.
    """
    import equity_curve as ec

    name = "원장: 자산곡선 재생 현금 = DB 현금"
    if not trades:
        return _check(name, [], "거래 없음")
    if not calendar:
        return _check(name, ["거래일 달력을 읽지 못했다"], "")
    late = ec.unapplied_trades(trades, calendar)
    if late:
        last = max(calendar)
        extra = sorted({ec._day(t.get("executed_at")) for t in trades} - set(calendar))
        calendar = sorted(calendar) + [d for d in extra if d > last]
    by_name = {s["name"]: s for s in slots}
    seeds = {s["name"]: float(s.get("allocation_pct") or 0) * seed_total for s in slots}
    id_to_name = {s["id"]: s["name"] for s in slots}
    named = [dict(t, slot_name=t.get("slot_name") or id_to_name.get(t.get("slot_id")))
             for t in trades]
    frames = ec.replay(named, calendar, seeds)
    if not frames:
        return _check(name, ["재생 결과가 비었다"], "")
    problems = []
    for slot_name, state in frames[-1]["slots"].items():
        row = by_name.get(slot_name)
        if row is None:
            problems.append(f"{slot_name}: 거래는 있는데 슬롯이 없다")
            continue
        diff = float(row.get("current_capital") or 0) - float(state["cash"])
        if abs(diff) > tol:
            problems.append(f"{slot_name}: DB가 재생보다 {diff:+,.0f}원")
    note = f" · 지수 달력 이후 거래 {late}건 포함" if late else ""
    return _check(name, problems, f"{len(frames)}거래일 재생 일치{note}")


def check_allocation(slots: list[dict], *, tol: float = ALLOCATION_TOL) -> dict:
    """슬롯 비중 합계 = 100%."""
    total = sum(float(s.get("allocation_pct") or 0) for s in slots)
    problems = [] if abs(total - 1.0) <= tol else [
        f"합계 {total * 100:.1f}% — 시드가 실제 자본과 달라진다"]
    return _check("원장: 슬롯 비중 합계 = 100%", problems, "100.0%")


def evaluate(slots: list[dict], positions: list[dict], trades: list[dict],
             seed_total: float, calendar: list[str]) -> list[dict]:
    """네 가지 검사(순수)."""
    return [
        check_allocation(slots),
        check_cash(slots, trades, seed_total),
        check_positions(positions, trades),
        check_replay(slots, trades, seed_total, calendar),
    ]


# ─── 경계 (I-O) ──────────────────────────────────────


def load(db_path: Path | str) -> tuple[list[dict], list[dict], list[dict], float]:
    """(슬롯, 포지션, 거래, 포트폴리오 시드) — **읽기 전용**으로 연다."""
    with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2)) as con:
        con.row_factory = sqlite3.Row
        slots = [dict(r) for r in con.execute(
            "SELECT id, name, allocation_pct, current_capital FROM slots ORDER BY id")]
        positions = [dict(r) for r in con.execute(
            "SELECT slot_id, ticker, quantity FROM positions")]
        trades = [dict(r) for r in con.execute(
            "SELECT id, slot_id, ticker, side, quantity, price, fees, executed_at "
            "FROM trades ORDER BY id")]
        row = con.execute("SELECT seed_capital FROM portfolios LIMIT 1").fetchone()
    return slots, positions, trades, float(row[0]) if row else 0.0


def run(db_path: Optional[Path | str] = None) -> list[dict]:
    """운영 원장을 한 번 잰다. 읽지 못하면 그 사실을 실패 한 건으로 돌려준다."""
    try:
        if db_path is None:
            from storage_paths import PATHS
            db_path = PATHS.paper_db
        if not Path(db_path).is_file():
            return []          # 원장이 없는 환경(공개 저장소 등) — 검사 대상이 아니다
        slots, positions, trades, seed_total = load(db_path)
        import price_sanity as ps
        calendar = ps.trading_calendar()
    except Exception as exc:  # noqa: BLE001 — 감시는 죽지 않고 이유를 말한다
        log.warning("원장 불변식 검사 실패: %s", exc)
        return [{"name": "원장: 불변식 검사", "ok": False,
                 "detail": f"{type(exc).__name__}: {str(exc)[:80]}"}]
    return evaluate(slots, positions, trades, seed_total, calendar)


def _cli() -> int:
    import argparse

    ap = argparse.ArgumentParser(description="페이퍼 원장 불변식 검사 — 판정만, 고치지 않는다")
    ap.add_argument("--db")
    args = ap.parse_args()
    for check in run(args.db):
        print(f"{'✅' if check['ok'] else '❌'} {check['name']}: {check['detail']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
