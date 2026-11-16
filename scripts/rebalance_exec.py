"""rebalance_exec.py — 승인된 리밸런싱의 실행 흐름 (키움 주간 · 콴텍 월간 공용)

**왜 필요한가 (2026-11-12).** 키움 승인 콜백과 콴텍 승인 콜백은 같은 흐름을 280줄씩
따로 들고 있었다.

    보유 조회 → 청산 → 청산 뒤 예산 → 관문(일일 손실 한도 · 목표 비중/긴급 ·
    스캔가 스테일 · 장외 대기) → 실시세 체결가 확정 → 2차 배분 → 기록 → 보고

그리고 고친 것이 **한쪽에만** 들어갔다. 콴텍에서 "청산가를 평균단가로 채우지 않는다",
"예산은 청산 뒤 스냅샷으로 잡는다"를 고친 뒤에도 키움 복제본에는 옛 코드가 남아
교체 매도가 전부 손익 0%로 기록됐다(같은 날 발견). 복사본이 둘이면 이 일은 또 난다.

여기에 흐름을 **한 벌만** 둔다. 전략마다 다른 것은 `Strategy`에 적는다 — 추천을
{ticker, name, price}로 읽는 법, 무엇을 왜 파는가, 문구·메모, 쓰기 식별자.

봇(telegram_bot)에 의존하지 않는다. 시세·원장·예산 같은 바깥일은 `Deps`로 받는다.
그래서 테스트는 가짜 `Deps`로 흐름 전체를 실제로 돌린다.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from service_ports import PAPER_UI_URL

_log = logging.getLogger("rebalance_exec")


def attr(rec: Any, key: str, default=None):
    """추천 1건에서 값을 읽는다. 객체(StockRecommendation)·dict(디스크 복원분) 모두 받는다."""
    if isinstance(rec, dict):
        return rec.get(key, default)
    value = getattr(rec, key, None)
    return default if value is None else value


@dataclass(frozen=True)
class Candidate:
    """정규화한 추천 1건. `price`는 **스캔가(신호가)** — 체결가가 아니다."""
    ticker: str
    name: str
    price: float
    raw: Any = field(compare=False, default=None)     # 원본(진입 태그 계산용)


def _candidate(rec: Any) -> Candidate:
    return Candidate(
        ticker=str(attr(rec, "ticker", "") or ""),
        name=str(attr(rec, "name", None) or "?"),
        price=float(attr(rec, "current_price", 0) or 0),
        raw=rec,
    )


# ─── 전략별 차이 ─────────────────────────────────────


@dataclass(frozen=True)
class Strategy:
    """한 전략의 승인 실행이 공용 흐름과 다른 점 전부."""
    kind: str                       # 승인 대기 저장소의 종류 키
    caller: str                     # Private 쓰기 식별자의 caller
    label: str                      # "키움봇" / "콴텍봇" — 주문 출처·로그
    exit_word: str                  # 추천에서 빠진 보유를 파는 일을 부르는 말
    stop_loss_pct: Optional[float]  # 추천에 남은 보유도 이 손익률 이하면 판다. None = 안 본다
    show_kept: bool                 # 유지 종목을 결과에 한 줄씩 보여주는가
    start_text: Callable[[str, int, float], str]
    done_title: Callable[[str], str]
    footer: str
    sell_notes: Callable[[str, float], str]
    buy_notes: Callable[[str], str]
    sold_suffix: Callable[[float, bool], str]            # 매도 줄 꼬리표
    make_tagger: Callable[[list, str], Callable[[Candidate], list]]

    def source(self, period: str) -> str:
        return f"{period} {self.label}"


KIUM_STOP_LOSS_PCT = -7.0      # 키움: 추천에 남아 있어도 이 손익률 이하면 승인 시점에 정리


def _kium_tagger(recs: list, period: str):
    import entry_tags

    # 스캔 순위는 필터 전 원본 목록 기준이라야 의미가 있다(v3.49)
    rank_of = {attr(r, "ticker"): i + 1 for i, r in enumerate(recs)}
    return lambda c: entry_tags.kium_tags(c.raw, rank_of.get(c.ticker))


def _quant_tagger(recs: list, period: str):
    import entry_tags

    # 국면은 스캔 때 기록해 둔 캐시에서 읽는다(추가 조회 없음, v3.49)
    phase = None
    try:
        import trade_analytics

        phase = trade_analytics.load_phase_months().get(period)
    except Exception:  # noqa: BLE001
        _log.warning("국면 캐시 조회 실패", exc_info=True)
    return lambda c: entry_tags.quant_tags(c.raw, phase)


def _kium_sold_suffix(pnl_pct: float, in_recs: bool) -> str:
    reason = f"손절({pnl_pct:.1f}%)" if pnl_pct <= KIUM_STOP_LOSS_PCT else "교체"
    return f" [{reason}]"


KIUM = Strategy(
    kind="kium",
    caller="telegram-kium",
    label="키움봇",
    exit_word="교체",
    stop_loss_pct=KIUM_STOP_LOSS_PCT,
    show_kept=False,
    start_text=lambda period, n, cap: (
        f"⏳ {period} 키움봇 실행 중... ({n}종목, 자본 {cap:,.0f}원)"),
    done_title=lambda period: f"✅ {period} 키움봇 paper 완료",
    footer=f"📊 {PAPER_UI_URL} → 📊 키움봇 신호 탭",
    sell_notes=lambda period, pnl: f"[AUTO] {period} 키움봇 청산 (pnl {pnl:.1f}%)",
    buy_notes=lambda period: f"[AUTO] {period} 키움봇",
    sold_suffix=_kium_sold_suffix,
    make_tagger=_kium_tagger,
)

QUANT = Strategy(
    kind="quant",
    caller="telegram-quant",
    label="콴텍봇",
    exit_word="퇴출",
    stop_loss_pct=None,
    show_kept=True,
    start_text=lambda period, n, cap: f"⏳ {period} 리밸런싱 실행 중... ({n}종목)",
    done_title=lambda period: f"✅ {period} 콴텍봇 paper 리밸런싱 완료",
    footer=f"📊 {PAPER_UI_URL} → 🌐 콴텍봇 탭",
    sell_notes=lambda period, pnl: f"[AUTO] {period} 콴텍봇 퇴출청산",
    buy_notes=lambda period: f"[AUTO] {period} 콴텍봇 신규",
    sold_suffix=lambda pnl, in_recs: "",
    make_tagger=_quant_tagger,
)


# ─── 바깥일 ──────────────────────────────────────────


@dataclass(frozen=True)
class Deps:
    """흐름이 바깥에 시키는 일. 동기 함수는 흐름이 스레드에서 부른다.

    `paper_sell`·`paper_buy`만 코루틴이다(쓰기 통로가 스레드·Private API를 고른다).
    """
    list_positions: Callable[[int], list]
    realtime_price: Callable[[str], Optional[float]]     # 청산 전용 — 폴백 허용
    execution_price: Callable[[str], Optional[float]]    # 매수 전용 — 폴백 금지
    post_exit_snapshot: Callable[[int, float, list, set], tuple]
    equity_budget: Callable[[float, list, list, str], tuple]
    equity_block_line: Callable[[dict], Optional[str]]
    hard_stop_reason: Callable[[str], Optional[str]]
    fill_stale_block: Callable[[dict], str]
    apply_second_pass: Callable[[dict, float, dict, str], None]
    now_kst: Callable[[], Any]
    paper_sell: Callable[..., Awaitable[Any]]
    paper_buy: Callable[..., Awaitable[Any]]


@dataclass
class Outcome:
    lines: list
    message: str
    sold: set
    bought: list


# ─── 흐름 (한 벌) ────────────────────────────────────


async def _exit_positions(spec: Strategy, deps: Deps, *, existing: list, rec_tickers: set,
                          slot_id: int, period: str, actor_id: Any, source_event_id: Any,
                          lines: list) -> set:
    """추천에서 빠진 보유(와, 전략이 정했으면 손절선을 넘은 보유)를 판다.

    **청산가는 실시세다.** 스캔 결과의 종가도, 평균단가도 쓰지 않는다 — 평균단가로
    채우면 손익 0%인 가짜 청산이 원장에 남는다. 시세를 못 얻으면 팔지 않고 둔다
    (장중 모니터가 다시 판정한다).
    """
    sold: set = set()
    for position_index, pos in enumerate(existing):
        ticker = pos.get("ticker", "")
        try:
            avg = float(pos.get("avg_price", 0) or 0)
            qty = int(pos.get("quantity", 0) or 0)
            if avg <= 0 or qty <= 0:
                continue
            in_recs = ticker in rec_tickers
            if in_recs and spec.stop_loss_pct is None:
                continue                      # 유지 — 손대지 않는다(시세 조회도 안 한다)
            cur = await asyncio.to_thread(deps.realtime_price, ticker)
            if not cur or cur <= 0:
                if not in_recs:
                    lines.append(
                        f"  ⚠ {pos.get('name', ticker)}: 시세를 얻지 못해 "
                        f"{spec.exit_word}청산 보류 — 장중 모니터가 다시 판정합니다")
                continue
            pnl_pct = (cur - avg) / avg * 100
            stopped = spec.stop_loss_pct is not None and pnl_pct <= spec.stop_loss_pct
            if in_recs and not stopped:
                continue
            await deps.paper_sell(
                caller=spec.caller,
                slot_id=int(slot_id),
                actor_id=actor_id,
                source_event_id=source_event_id,
                item_key=f"sell-{position_index}",
                ticker=ticker,
                quantity=qty,
                price=float(cur),
                notes=spec.sell_notes(period, pnl_pct),
                user_approved=True,
                policy_approved=False,
            )
            sold.add(ticker)
            lines.append(
                f"  📤 {pos.get('name', ticker)} {qty}주 @{cur:,.0f}원 매도 "
                f"(avg {avg:,.0f} / pnl {pnl_pct:+.1f}%)"
                + spec.sold_suffix(pnl_pct, in_recs))
        except Exception as ex:  # noqa: BLE001 — 한 종목 실패가 나머지 청산을 막지 않는다
            lines.append(f"  ⚠ {ticker or '?'} 매도 실패: {ex}")
    return sold


def _safe_tags(tagger, cand: Candidate, spec: Strategy) -> list:
    """태그는 부가 정보다 — 실패해도 매수·대기를 막지 않는다."""
    try:
        return list(tagger(cand) or [])
    except Exception:  # noqa: BLE001
        _log.warning("%s 진입 태그 생성 실패", spec.label, exc_info=True)
        return []


async def run_approval(spec: Strategy, deps: Deps, *, recs: list, slot: dict, period: str,
                       actor_id: Any, source_event_id: Any,
                       notify: Callable[[str], Awaitable[Any]]) -> Outcome:
    """승인된 추천 한 묶음을 실행한다. 결과 줄과 완성된 보고문을 돌려준다.

    매도는 어떤 관문에도 막히지 않는다. 관문은 전부 **신규 매수만** 비운다 —
    보유를 정리할 길까지 막으면 더 위험하다.
    """
    import execution_price as _ep
    import pending_orders as _po
    import price_sanity as _ps

    slot_id = int(slot["id"])
    slot_cap = slot.get("current_capital", 0)
    slot_name = slot.get("name", spec.label)
    source = spec.source(period)
    all_cands = [_candidate(r) for r in recs]
    rec_tickers = {c.ticker for c in all_cands}

    await notify(spec.start_text(period, len(recs), slot_cap))
    lines: list = []

    try:
        existing = await asyncio.to_thread(deps.list_positions, slot_id)
    except Exception:  # noqa: BLE001
        existing = []

    # 1) 청산
    sold = await _exit_positions(
        spec, deps, existing=existing, rec_tickers=rec_tickers, slot_id=slot_id,
        period=period, actor_id=actor_id, source_event_id=source_event_id, lines=lines)

    held = {p["ticker"]: p for p in existing if (p.get("quantity", 0) or 0) > 0}

    # 2) 유지 종목 현황
    if spec.show_kept:
        for ticker, pos in held.items():
            if ticker in rec_tickers and ticker not in sold:
                lines.append(
                    f"  ♻️ {pos.get('name', ticker)} {int(pos.get('quantity', 0))}주 유지 "
                    f"(평균가 {float(pos.get('avg_price', 0)):,.0f}원)")

    # 3) 신규 후보 — 이미 보유 중이면 건너뛴다(방금 판 종목도 다시 사지 않는다)
    candidates = [c for c in all_cands if c.ticker not in held]
    fresh = list(candidates)                    # 관문 전 후보(예산의 분모)
    tagger = spec.make_tagger(recs, period)

    # 관문 ① 슬롯 일일 손실 한도
    hard_stop = await asyncio.to_thread(deps.hard_stop_reason, slot_name)
    if hard_stop:
        candidates = []                         # 매도는 이미 끝났고, 신규 진입만 막는다
        lines.append(f"  🛑 {hard_stop}")

    alloc_per, budget = 0.0, {}
    if fresh:
        # 예산은 **청산 뒤** 현금·보유로 잡는다. 청산 전 값으로 잡으면 방금 판 금액이
        # 보유에 남고 현금에는 안 잡혀, 목표 비중에 맞춰진 슬롯은 예산이 0이 된다.
        cash_after, positions_after = await asyncio.to_thread(
            deps.post_exit_snapshot, slot_id, slot_cap, existing, sold)
        alloc_per, budget = await asyncio.to_thread(
            deps.equity_budget, cash_after, positions_after, [c.raw for c in fresh], source)
        # 관문 ② 목표 주식 비중 초과 · 긴급 상태
        over = deps.equity_block_line(budget)
        if over:
            candidates = []                     # 강제 매도는 하지 않는다 — 신규 진입만 막는다
            lines.append(f"  {over}")

    now = deps.now_kst()

    # 관문 ③ 스캔가 스테일(v3.51). 한 배치의 여러 종목이 같은 과거 날짜 종가와 원 단위까지
    # 일치하면 오래된 가격이다(2026-06-08: 8종목이 4거래일 전 종가와 일치 → −678만원).
    if candidates:
        try:
            verdict = await asyncio.to_thread(
                _ps.check_batch,
                [{"ticker": c.ticker, "name": c.name, "price": c.price} for c in candidates],
                now.strftime("%Y%m%d"))
            if verdict["stale"]:
                lines.append(_ps.format_block(verdict))
                candidates = []
            elif verdict.get("warnings"):
                lines.append(_ps.format_warnings(verdict))
        except Exception:  # noqa: BLE001
            _log.warning("진입가 점검 실패 — 통과시킴", exc_info=True)

    def _order(cand: Candidate, signal_price: float, name: Optional[str] = None) -> dict:
        return _po.make_order(
            slot=slot_name, ticker=cand.ticker, name=name or cand.name,
            signal_price=float(signal_price), alloc=float(alloc_per),
            signal_at=now, source=source, tags=_safe_tags(tagger, cand, spec))

    # 관문 ④ 장외(v3.50). 21시의 "현재가"는 당일 종가라 실전에서는 그 가격에 살 수 없다.
    if candidates and not _po.is_market_hours(now):
        queued = [_order(c, c.price) for c in candidates if c.price > 0]
        if queued:
            await asyncio.to_thread(_po.enqueue, queued)
            lines.append(_po.format_queued(queued))
            candidates = []

    # 체결가 확정(v3.53) — 스캔가(일봉 종가)가 아니라 실행 시점 실시세. 못 얻으면
    # 일봉으로 대체하지 않고 대기 큐로 보낸다.
    resolved: dict = {}
    if candidates:
        by_ticker = {c.ticker: c for c in candidates}
        _live = await asyncio.gather(
            *(asyncio.to_thread(deps.execution_price, c.ticker) for c in candidates))
        results = _ep.resolve_batch(
            [{"ticker": c.ticker, "name": c.name, "price": c.price} for c in candidates],
            {c.ticker: px for c, px in zip(candidates, _live)}, alloc_per)
        note = _ep.format_resolution(results)
        if note:
            lines.append(note)
        deferred = [r for r in results if r["verdict"] == "defer"]
        if deferred:
            queued = [_order(by_ticker[d["ticker"]], d["signal_price"], d["name"])
                      for d in deferred]
            await asyncio.to_thread(_po.enqueue, queued)
        resolved = {r["ticker"]: r for r in results if r["verdict"] == "fill"}
        # 체결가 자체가 오래된 종가면 여기서 막는다(스캔가 관문과 별개 — 손실을 만드는
        # 것은 기록되는 가격이다).
        fill_stale = await asyncio.to_thread(deps.fill_stale_block, resolved)
        if fill_stale:
            lines.append(fill_stale)
            resolved = {}
        candidates = [c for c in candidates if c.ticker in resolved]
        deps.apply_second_pass(resolved, alloc_per, budget, source)

    # 4) 기록
    bought: list = []
    for result_index, cand in enumerate(candidates):
        try:
            fill = resolved[cand.ticker]
            price, qty = fill["price"], fill["qty"]
            notes = spec.buy_notes(period)
            tags = _safe_tags(tagger, cand, spec)
            try:
                import entry_tags

                notes = entry_tags.format_note(notes, tags)
            except Exception:  # noqa: BLE001
                _log.warning("%s 진입 메모 생성 실패", spec.label, exc_info=True)
            await deps.paper_buy(
                caller=spec.caller,
                slot_id=slot_id,
                actor_id=actor_id,
                source_event_id=source_event_id,
                item_key=f"buy-{result_index}",
                ticker=cand.ticker,
                name=cand.name,
                quantity=qty,
                price=float(price),
                notes=notes,
                user_approved=True,
                policy_approved=False,
            )
            bought.append(cand.ticker)
            lines.append(
                f"  📥 {cand.name}({cand.ticker}) {qty}주 @{price:,.0f}원 = {qty*price:,.0f}원")
        except Exception as ex:  # noqa: BLE001
            lines.append(f"  ⚠ {cand.name} 매수 실패: {ex}")

    message = (
        f"{spec.done_title(period)}\n"
        f"슬롯: {slot_name} ({slot_cap:,.0f}원 / {len(recs)}종목)\n\n"
        + "\n".join(lines)
        + f"\n\n{spec.footer}"
    )
    return Outcome(lines=lines, message=message, sold=sold, bought=bought)
