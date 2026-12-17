#!/usr/bin/env python3
"""exit_policy_compare.py — 익절 vs 트레일링 우선순위 정책 비교 (순수 코어 + 로컬 캐시 CLI)

**왜 필요한가 (2026-12-17).** 현행 `exit_rules.should_exit`는 +20% 익절선을 트레일링보다
먼저 본다. 그래서 트레일링은 최고 수익률이 +10~20%인 구간에서만 일하고, +20%를 넘는
상승은 항상 +20%에서 잘린다. "상황에 따라 트레일링을 우선하면 낫지 않나"를 운영
코드를 바꾸기 **전에** 실제 페이퍼 라운드트립으로 비교한다. **이 스크립트는 판정만 한다.**

`exit_backtest.py`와 다른 점 — **경로를 실제 매도일 뒤로 늘린다.**
  기존 경로는 매수일~실제 매도일이라, +20%에서 익절된 건은 "안 팔았으면 어땠나"가
  경로에 없다(익절 없는 정책도 매도일에 '만기'로 끝나 결과가 같아진다).
  여기서는 매수일부터 `horizon` 거래일(기본 60)까지 본다.
  단, 실제 청산 사유가 **리밸런싱·수동**인 건은 어떤 청산 정책이든 그날 팔렸을 것이므로
  실제 매도일에서 자른다(`cap_non_rule_exits`).

비교 정책
  현행          take +20% → 트레일링(arm +10%, drop 7%p) — 운영과 동일
  트레일링만    익절선 없음, 트레일링·손절만
  A_슬롯별      키움 슬롯만 트레일링만, 나머지 현행
  B_국면별      매수 직전 KOSPI가 200일선 위면 트레일링만, 아래·판정불가면 현행
  D_분할익절    +20% 도달 시 절반 익절, 나머지 절반은 트레일링만

한계(출력에도 찍는다)
  - 일봉 종가 근사. 장중 5분 감시보다 청산이 늦다(익절은 실제로 +20% 근처, 여기선 그날 종가).
  - horizon 끝까지 안 걸리면 그날 종가로 평가('만기') — 정책 간 비교용 평가값이다.
  - 표본이 작다. 전후반 분할·재표집 1위 비율이 흔들리면 결론을 내리지 말 것.
  - 국면 판정은 매수 **전날까지**의 KOSPI 종가로 한다(look-ahead 차단).

채택 기준 (2026-12-17 사전 등록 — 결과를 본 뒤 바꾸지 않는다)
  후보 `B_국면별`을 현 규칙 기간(`--since` = RULES_SINCE) 표본에서 아래 **모두** 충족 시 '채택 검토':
    ① 현행과 결과가 갈린 거래 ≥ 20건   (첫 실행: 3건 — 몇 건이 결론을 좌우하지 않게)
    ② 현행 대비 합계 차 > 0
    ③ 전반·후반 모두 1위가 후보
    ④ 재표집 1위 비율 ≥ 70%            (첫 실행: 53.7%)
  충족해도 자동 적용하지 않는다. 사람 승인 → exit_rules 변경 → RULES_SINCE 갱신 → 위키·log.

사용:
    .venv/bin/python scripts/exit_policy_compare.py
    .venv/bin/python scripts/exit_policy_compare.py --horizon 40 --since 2026-07-23
    .venv/bin/python scripts/exit_policy_compare.py --report --notify   # 월간 자동 실행용
"""
from __future__ import annotations

import argparse
import random
from typing import Callable, Optional

import exit_rules

INF = 9e9
DEFAULT_HORIZON = 60
MA_WINDOW = 200
RULE_EXIT_REASONS = {"손절", "익절"}   # trade_analytics._classify_reason 중 청산 규칙이 낸 것
KIUM_SLOTS = {"키움", "키움봇"}

# 채택 기준 — 사전 등록(2026-12-17). 값을 바꾸면 그 사실과 이유를 위키 log에 남길 것.
ADOPTION_CANDIDATE = "B_국면별"
ADOPTION_BASE = "현행"
ADOPTION_MIN_DIFF_TRADES = 20
ADOPTION_MIN_BOOT_PCT = 70.0
ADOPTION_REGISTERED = "2026-12-17"


# ─── 시뮬레이션 (순수) ───────────────────────────────

def simulate(prices: list[float], entry: float, *, take: Optional[float],
             arm: float = exit_rules.TRAIL_ARM_PCT, drop: float = exit_rules.TRAIL_DROP_PCT,
             stop: float = exit_rules.STOP_PCT, hard_stop: float = exit_rules.HARD_STOP_PCT,
             partial_at: Optional[float] = None, partial_frac: float = 0.5) -> dict:
    """일별 종가 경로에 청산 규칙 적용(순수). take=None → 익절선 없음.

    partial_at: 이 수익률에 처음 닿으면 partial_frac만 그날 종가로 확정하고,
                나머지는 익절선 없이(트레일링·손절만) 계속 간다.
    반환: {ret, reason, day}
    """
    if not prices or entry <= 0:
        return {"ret": 0.0, "reason": "데이터없음", "day": 0}
    peak: Optional[float] = None
    realized, remaining, partial_done = 0.0, 1.0, False
    for i, px in enumerate(prices):
        pnl = (px - entry) / entry
        peak = pnl if peak is None else max(peak, pnl)
        if partial_at is not None and not partial_done and pnl >= partial_at:
            realized += partial_frac * pnl
            remaining -= partial_frac
            partial_done = True
            continue  # 같은 날 나머지까지 트레일링으로 파는 이중 판정 방지
        cur_take = INF if (take is None or partial_done) else take
        verdict = exit_rules.should_exit(pnl, peak, stop=stop, take=cur_take,
                                         hard_stop=hard_stop, trail_arm=arm, trail_drop=drop)
        if verdict:
            reason = verdict[1] + ("+분할" if partial_done else "")
            return {"ret": realized + remaining * pnl, "reason": reason, "day": i}
    last = (prices[-1] - entry) / entry
    return {"ret": realized + remaining * last,
            "reason": "만기" + ("+분할" if partial_done else ""), "day": len(prices) - 1}


def above_ma(index_pairs: list[tuple[str, float]], day: str,
             window: int = MA_WINDOW) -> Optional[bool]:
    """day **전날까지**의 종가로 지수가 window일 이동평균 위인가(순수). 데이터 부족 → None."""
    closes = [c for d, c in index_pairs if d < day and c]
    if len(closes) < window:
        return None
    return closes[-1] > sum(closes[-window:]) / window


# ─── 정책 (순수) ─────────────────────────────────────

def _current(t: dict) -> dict:
    return simulate(t["path"], t["entry"], take=exit_rules.TAKE_PCT)


def _trail_only(t: dict) -> dict:
    return simulate(t["path"], t["entry"], take=None)


POLICIES: dict[str, Callable[[dict], dict]] = {
    "현행": _current,
    "트레일링만": _trail_only,
    "A_슬롯별": lambda t: _trail_only(t) if t.get("slot") in KIUM_SLOTS else _current(t),
    "B_국면별": lambda t: _trail_only(t) if t.get("above_ma") is True else _current(t),
    "D_분할익절": lambda t: simulate(t["path"], t["entry"], take=None,
                                    partial_at=exit_rules.TAKE_PCT),
}


def run_matrix(trades: list[dict], policies=POLICIES) -> dict[str, list[dict]]:
    """정책별 거래별 결과를 한 번만 계산(순수)."""
    return {name: [fn(t) for t in trades] for name, fn in policies.items()}


def summarize(results: list[dict]) -> dict:
    n = len(results)
    rets = [r["ret"] for r in results]
    reasons: dict[str, int] = {}
    for r in results:
        key = r["reason"].split("+")[0]
        reasons[key] = reasons.get(key, 0) + 1
    return {
        "n": n,
        "total": round(sum(rets), 4),
        "avg": round(sum(rets) / n, 4) if n else 0.0,
        "win_rate": round(sum(1 for x in rets if x > 0) / n * 100, 1) if n else 0.0,
        "reasons": reasons,
    }


def summarize_by(trades: list[dict], matrix: dict[str, list[dict]],
                 key: Callable[[dict], str]) -> dict[str, dict[str, dict]]:
    """그룹(국면·슬롯)별 정책 요약(순수)."""
    groups: dict[str, list[int]] = {}
    for i, t in enumerate(trades):
        groups.setdefault(key(t), []).append(i)
    return {g: {name: summarize([res[i] for i in idx]) for name, res in matrix.items()}
            for g, idx in sorted(groups.items())}


def split_halves(trades: list[dict], matrix: dict[str, list[dict]]) -> dict:
    """매수일 순 전/후반 각각 합계 1위 정책(순수). trades는 매수일 순이어야 한다."""
    n = len(trades)
    mid = n // 2
    if mid < 2:
        return {"usable": False, "reason": f"표본 {n}건 — 분할 불가"}
    def best(lo, hi):
        return max(matrix, key=lambda p: sum(r["ret"] for r in matrix[p][lo:hi]))
    first, second = best(0, mid), best(mid, n)
    return {"usable": True, "n_first": mid, "n_second": n - mid,
            "first": first, "second": second, "agree": first == second}


def bootstrap_wins(matrix: dict[str, list[dict]], *, rounds: int = 1000,
                   seed: int = 7) -> dict[str, float]:
    """복원추출 재표집에서 각 정책이 합계 1위를 한 비율(%)(순수, 시드 고정)."""
    names = list(matrix)
    n = len(next(iter(matrix.values()), []))
    if n < 2:
        return {}
    rets = {p: [r["ret"] for r in matrix[p]] for p in names}
    rng = random.Random(seed)
    wins = {p: 0 for p in names}
    for _ in range(rounds):
        idx = [rng.randrange(n) for _ in range(n)]
        wins[max(names, key=lambda p: sum(rets[p][i] for i in idx))] += 1
    return {p: round(w / rounds * 100, 1) for p, w in sorted(wins.items(), key=lambda kv: -kv[1])}


def paired_diff(matrix: dict[str, list[dict]], base: str = "현행") -> dict[str, dict]:
    """정책별 '현행 대비' 거래 단위 차이(순수): 좋아진/나빠진/같은 건수와 합계 차."""
    out = {}
    b = [r["ret"] for r in matrix[base]]
    for p, res in matrix.items():
        if p == base:
            continue
        d = [r["ret"] - x for r, x in zip(res, b)]
        out[p] = {"better": sum(1 for x in d if x > 1e-9), "worse": sum(1 for x in d if x < -1e-9),
                  "same": sum(1 for x in d if abs(x) <= 1e-9), "total_diff": round(sum(d), 4)}
    return out


def adoption_verdict(trades: list[dict], matrix: dict[str, list[dict]], *,
                     candidate: str = ADOPTION_CANDIDATE, base: str = ADOPTION_BASE,
                     min_diff: int = ADOPTION_MIN_DIFF_TRADES,
                     min_boot: float = ADOPTION_MIN_BOOT_PCT, rounds: int = 1000) -> dict:
    """사전 등록된 채택 기준 판정(순수). 판정만 하고 아무것도 바꾸지 않는다."""
    d = paired_diff(matrix, base)[candidate]
    halves = split_halves(trades, matrix)
    boot = bootstrap_wins(matrix, rounds=rounds).get(candidate, 0.0)
    diff_n = d["better"] + d["worse"]
    checks = [
        ("결과가 갈린 거래", f"{diff_n}건", f"≥ {min_diff}건", diff_n >= min_diff),
        ("현행 대비 합계 차", f"{d['total_diff']*100:+.1f}%p", "> 0", d["total_diff"] > 0),
        ("전·후반 1위", (f"{halves['first']} / {halves['second']}" if halves["usable"]
                        else halves["reason"]), f"둘 다 {candidate}",
         bool(halves["usable"] and halves["first"] == candidate == halves["second"])),
        ("재표집 1위 비율", f"{boot}%", f"≥ {min_boot}%", boot >= min_boot),
    ]
    return {"candidate": candidate, "met": all(c[3] for c in checks), "checks": checks}


def render_verdict(v: dict) -> str:
    L = [f"■ 채택 기준 판정 — 후보 {v['candidate']} (사전 등록 {ADOPTION_REGISTERED})"]
    for name, val, th, ok in v["checks"]:
        L.append(f"  {'✅' if ok else '❌'} {name}: {val} (기준 {th})")
    L.append("  → " + ("**기준 충족 — 채택 검토 대상.** 자동 적용 안 함: 승인 → exit_rules 변경 → "
                       "RULES_SINCE 갱신 → 위키·log" if v["met"] else "기준 미충족 — 현행 유지"))
    return "\n".join(L)


# ─── 렌더 (순수) ─────────────────────────────────────

def _fmt_row(name: str, s: dict) -> str:
    rs = " · ".join(f"{k} {v}" for k, v in sorted(s["reasons"].items(), key=lambda kv: -kv[1]))
    return (f"  {name:<10} 합계 {s['total']*100:+7.1f}%  평균 {s['avg']*100:+6.2f}%  "
            f"승률 {s['win_rate']:5.1f}%  ({rs})")


def render(trades, matrix, info: dict) -> str:
    L = [f"📊 청산 정책 비교 — 라운드트립 {info['paths']}건 "
         f"(품질 제외 {info['excluded']} · 일봉 없음 {info['no_price']} · "
         f"리밸런싱/수동이라 실제 매도일에서 자름 {info['capped']} · "
         f"horizon {info['horizon']}거래일, 데이터 끝이 먼저 온 건 {info['short']})", ""]
    L.append("■ 전체 (거래당 수익률 단순합, 일봉 근사)")
    for name, res in matrix.items():
        L.append(_fmt_row(name, summarize(res)))
    L += ["", "■ 현행 대비 거래 단위 변화 (좋아짐 / 나빠짐 / 같음, 합계 차)"]
    for p, d in paired_diff(matrix).items():
        L.append(f"  {p:<10} {d['better']:3d} / {d['worse']:3d} / {d['same']:3d}   "
                 f"{d['total_diff']*100:+.1f}%p")
    for title, key in (("매수 직전 KOSPI 200일선", lambda t: {True: "위", False: "아래"}.get(t.get("above_ma"), "판정불가")),
                       ("슬롯", lambda t: t.get("slot") or "?")):
        L += ["", f"■ {title}별"]
        for g, by in summarize_by(trades, matrix, key).items():
            L.append(f" [{g}] {next(iter(by.values()))['n']}건")
            for name, s in by.items():
                L.append(_fmt_row(name, s))
    h = split_halves(trades, matrix)
    L += ["", "■ 안정성"]
    if h["usable"]:
        L.append(f"  전반 {h['n_first']}건 1위: {h['first']} / 후반 {h['n_second']}건 1위: {h['second']} → "
                 + ("같음" if h["agree"] else "**다름 — 구간에 맞춘 결과일 수 있음**"))
    else:
        L.append(f"  {h['reason']}")
    L.append("  재표집 1위 비율: " + " · ".join(f"{p} {w}%" for p, w in bootstrap_wins(matrix).items()))
    L += ["", "⚠️ 일봉 근사·작은 표본·horizon 평가값이다. 전후반이 갈리거나 1위 비율이 낮으면",
          "   규칙을 바꾸지 말 것. 바꾸면 `RULES_SINCE` 갱신 + 위키 매매_청산_조건·log 기록."]
    return "\n".join(L)


# ─── I/O 경계 (로컬 캐시, 네트워크 없음) ─────────────

def build_trade(rt: dict, series: list[tuple[str, float]], index_pairs, *,
                horizon: int = DEFAULT_HORIZON, cap_non_rule_exits: bool = True) -> Optional[dict]:
    """라운드트립 + 종목 일봉 → 시뮬레이션 입력(순수). 경로가 없으면 None."""
    if not (rt.get("buy_at") and rt.get("sell_at") and rt.get("cost")):
        return None
    start = rt["buy_at"][:10].replace("-", "")
    end = rt["sell_at"][:10].replace("-", "")
    after = [(d, c) for d, c in series if d >= start and c]
    capped = cap_non_rule_exits and rt.get("reason") not in RULE_EXIT_REASONS
    if capped:
        after = [(d, c) for d, c in after if d <= end]
    path = [c for _, c in after[:horizon]]
    if not path:
        return None
    qty = rt.get("qty") or 0
    return {
        "slot": rt.get("slot"), "ticker": rt.get("ticker"), "buy_day": start,
        "entry": (rt["cost"] / qty) if qty else path[0], "path": path,
        "above_ma": above_ma(index_pairs, start), "capped": capped,
        "short": (not capped) and len(path) < horizon, "actual_ret": rt.get("ret"),
    }


def _load_index_pairs() -> list[tuple[str, float]]:
    import json
    import price_sanity as ps
    files = sorted((ps._cache_root() / "indices").glob("market_index_KOSPI_*.json"))
    for path in reversed(files):
        try:
            s = json.loads(path.read_text(encoding="utf-8"))["series"]
            return [(str(d), float(c)) for d, c in zip(s["date"], s["close"]) if c]
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return []


def load_trades(db_path=None, *, horizon: int = DEFAULT_HORIZON,
                since: Optional[str] = None) -> tuple[list[dict], dict]:
    import paper_db
    import price_sanity as ps
    import trade_analytics as ta

    kwargs = {"db_path": db_path} if db_path else {}
    kept, dropped = ta.roundtrips_for_analysis(paper_db.list_trades(limit=100000, **kwargs))
    if since:
        kept = [r for r in kept if (r.get("sell_at") or "")[:10] >= since]
    calendar = ps.trading_calendar()
    index_pairs = _load_index_pairs()
    cache: dict = {}
    trades, no_price = [], 0
    for r in kept:
        t = r.get("ticker")
        if t not in cache:
            cache[t] = sorted(ps.load_series(t, calendar))
        tr = build_trade(r, cache[t], index_pairs, horizon=horizon)
        if tr is None:
            no_price += 1
            continue
        trades.append(tr)
    trades.sort(key=lambda x: x["buy_day"])
    return trades, {"kept": len(kept), "excluded": len(dropped), "no_price": no_price,
                    "paths": len(trades), "horizon": horizon,
                    "capped": sum(t["capped"] for t in trades),
                    "short": sum(t["short"] for t in trades)}


def telegram_summary(v: dict, info: dict, since: Optional[str]) -> str:
    """기준 충족 시 보낼 짧은 알림(순수)."""
    lines = [f"🔔 청산 정책 채택 기준 충족 — {v['candidate']}",
             f"표본 {info['paths']}건 (매도일 {since or '전체'}~, horizon {info['horizon']}거래일)"]
    lines += [f"✅ {name}: {val}" for name, val, _th, _ok in v["checks"]]
    lines.append("자동 적용 안 함. 리포트 확인 후 승인 여부 결정 → RULES_SINCE 갱신 필요.")
    return "\n".join(lines)


def _default_since() -> Optional[str]:
    try:
        from paper_weekly_report import RULES_SINCE
        return RULES_SINCE.isoformat()
    except Exception:  # noqa: BLE001
        return None


def _write_report(text: str) -> "object":
    from datetime import date
    from storage_paths import PATHS
    out_dir = PATHS.reports_dir / "exit_policy"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{date.today().isoformat()}.txt"
    path.write_text(text + "\n", encoding="utf-8")
    return path


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="익절 vs 트레일링 우선순위 정책 비교 (판정만)")
    ap.add_argument("--db")
    ap.add_argument("--horizon", type=int, default=DEFAULT_HORIZON, help="매수 후 최대 관찰 거래일")
    ap.add_argument("--since", help="실제 매도일 YYYY-MM-DD 이후만 (예: RULES_SINCE 2026-07-23)")
    ap.add_argument("--report", action="store_true",
                    help="월간 모드: --since 기본값을 RULES_SINCE로, 결과를 reports/exit_policy/에 저장")
    ap.add_argument("--notify", action="store_true", help="채택 기준을 충족할 때만 텔레그램 알림")
    args = ap.parse_args(argv)
    since = args.since or (_default_since() if args.report else None)
    trades, info = load_trades(args.db, horizon=args.horizon, since=since)
    if not trades:
        print("평가할 라운드트립이 없습니다.", info)
        return 0
    matrix = run_matrix(trades)
    verdict = adoption_verdict(trades, matrix)
    text = render(trades, matrix, info) + "\n\n" + render_verdict(verdict)
    if since:
        text = f"(매도일 {since} 이후 표본)\n" + text
    print(text)
    if args.report:
        print(f"\n📄 저장: {_write_report(text)}")
    if args.notify and verdict["met"]:
        try:
            import telegram_notify
            telegram_notify.send(telegram_summary(verdict, info, since))
        except Exception as exc:  # noqa: BLE001 — 알림 실패가 리포트를 막지 않게
            print(f"텔레그램 발송 실패: {exc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
