"""승인 대기는 재시작을 넘기고, 자기 기간의 버튼으로만 실행된다 (hermetic).

**2026-11-12.** 2026-07 콴텍에서 겪은 구멍(메모리에만 둔 승인 대기가 재시작으로
사라짐)이 키움 주간·IPO 주간에는 그대로 남아 있었다. 주간 플래그는 이미 "보냄"이라
그 주는 다시 알리지도 않는다.

두 번째 구멍: 버튼에는 기간(`2026-W46`)이 박혀 있는데 저장된 대기의 기간과 비교하는
코드가 없었다. 지난주 알림의 버튼을 누르면 **이번 주 추천이 지난주 이름으로** 실행됐다.

세 번째: 슬롯을 이름으로 못 찾으면 `slots[1]`·`slots[0]`·`slots[2]`로 물러났다 —
다른 전략의 슬롯에 매매가 기록된다.
"""
from __future__ import annotations

import asyncio
import json
import os
import stat
from datetime import date
from types import SimpleNamespace

import pytest

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test-token")
os.environ.setdefault("ALLOWED_TELEGRAM_USER_ID", "1")

import rebalance_pending as rp  # noqa: E402
import telegram_bot as tb  # noqa: E402

UID, OTHER = 1, 2
W45, W46 = "2026-W45", "2026-W46"
RECS = [{"ticker": "000003", "name": "신규종목", "current_price": 5000}]


# ─── 저장소 (rebalance_pending v2) ───────────────────


def test_a_kium_pending_survives_a_restart(tmp_path):
    p = tmp_path / "approvals.json"
    assert rp.save_approval(p, "kium", UID, W46, RECS)
    assert rp.load_approval(p, "kium", UID, W46) == RECS


def test_only_the_exact_period_is_returned(tmp_path):
    """지난주 버튼으로 이번 주 추천을 꺼낼 수 없다."""
    p = tmp_path / "approvals.json"
    rp.save_approval(p, "kium", UID, W46, RECS)
    assert rp.load_approval(p, "kium", UID, W45) == []
    assert rp.pending_period(p, "kium", UID) == W46


def test_a_new_period_supersedes_the_old_one_for_the_same_user_and_kind(tmp_path):
    """새 추천이 나오면 옛 추천은 죽는다 — 지난주 스캔을 이번 주에 실행하지 않는다."""
    p = tmp_path / "approvals.json"
    rp.save_approval(p, "kium", UID, W45, [{"ticker": "OLD"}])
    rp.save_approval(p, "kium", UID, W46, RECS)
    assert rp.load_approval(p, "kium", UID, W45) == []
    assert rp.load_approval(p, "kium", UID, W46) == RECS


def test_kinds_and_users_do_not_overwrite_each_other(tmp_path):
    p = tmp_path / "approvals.json"
    rp.save_approval(p, "kium", UID, W46, [{"ticker": "K"}])
    rp.save_approval(p, "ipo", UID, W46, [{"corp_name": "I"}])
    rp.save_approval(p, "quant", UID, "2026-11", [{"ticker": "Q"}])
    rp.save_approval(p, "kium", OTHER, W46, [{"ticker": "K2"}])

    assert rp.load_approval(p, "kium", UID, W46) == [{"ticker": "K"}]
    assert rp.load_approval(p, "ipo", UID, W46) == [{"corp_name": "I"}]
    assert rp.load_approval(p, "quant", UID, "2026-11") == [{"ticker": "Q"}]
    assert rp.load_approval(p, "kium", OTHER, W46) == [{"ticker": "K2"}]


def test_clearing_removes_only_that_users_period(tmp_path):
    p = tmp_path / "approvals.json"
    rp.save_approval(p, "quant", UID, "2026-11", [{"ticker": "Q"}])
    rp.save_approval(p, "quant", OTHER, "2026-11", [{"ticker": "Q2"}])

    rp.clear_approval(p, "quant", UID, "2026-11")
    rp.clear_approval(p, "quant", UID, "2026-11")           # 두 번 불러도 된다

    assert rp.load_approval(p, "quant", UID, "2026-11") == []
    assert rp.load_approval(p, "quant", OTHER, "2026-11") == [{"ticker": "Q2"}]


def test_the_file_is_private_and_written_atomically(tmp_path):
    p = tmp_path / "state" / "approvals.json"
    rp.save_approval(p, "kium", UID, W46, RECS)

    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    assert [f.name for f in p.parent.iterdir()] == ["approvals.json"]   # 임시 파일이 안 남는다
    assert json.loads(p.read_text(encoding="utf-8"))["version"] == rp.APPROVAL_STORE_VERSION


def test_a_failed_write_leaves_the_previous_file_intact(tmp_path, monkeypatch):
    p = tmp_path / "approvals.json"
    rp.save_approval(p, "kium", UID, W45, RECS)

    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(rp.os, "replace", boom)
    assert rp.save_approval(p, "kium", UID, W46, [{"ticker": "NEW"}]) is False
    monkeypatch.undo()

    assert rp.load_approval(p, "kium", UID, W45) == RECS      # 옛 내용 그대로
    assert [f.name for f in tmp_path.iterdir()] == ["approvals.json"]


def test_a_broken_store_is_empty_not_an_error(tmp_path):
    p = tmp_path / "approvals.json"
    p.write_text("{깨진", encoding="utf-8")
    assert rp.load_approval(p, "kium", UID, W46) == []
    assert rp.pending_period(p, "kium", UID) is None
    assert rp.save_approval(p, "kium", UID, W46, RECS)          # 그 위에 다시 쓸 수 있다


def test_scan_values_that_are_not_plain_json_are_still_stored(tmp_path):
    """스캔 결과에는 numpy 스칼라·날짜가 섞여 온다 — 저장 실패가 곧 대기 유실이다."""
    class NumpyLike:
        def item(self):
            return 1.5

    p = tmp_path / "approvals.json"
    assert rp.save_approval(p, "ipo", UID, W46, [
        {"corp_name": "A", "score": NumpyLike(), "listing": date(2026, 11, 20)}])
    assert rp.load_approval(p, "ipo", UID, W46) == [
        {"corp_name": "A", "score": 1.5, "listing": "2026-11-20"}]


def test_the_legacy_clear_does_not_delete_another_users_pending(tmp_path):
    """예전 콴텍 "건너뜀"은 누가 눌러도 파일을 통째로 지웠다."""
    p = tmp_path / "pending.json"
    rp.save_pending(p, OTHER, "2026-11", [{"ticker": "Q"}])

    rp.clear_pending(p, UID, "2026-11")
    assert p.exists()
    rp.clear_pending(p, OTHER, "2026-10")
    assert p.exists()
    rp.clear_pending(p, OTHER, "2026-11")
    assert not p.exists()


# ─── 봇: 콜백 실행 경로 ──────────────────────────────


class _Message:
    def __init__(self):
        self.replies: list[str] = []

    async def reply_text(self, text, **kwargs):
        self.replies.append(text)


class _Query:
    def __init__(self, data):
        self.data = data
        self.message = _Message()
        self.buttons_removed = 0

    async def answer(self, *args, **kwargs):
        return None

    async def edit_message_reply_markup(self, reply_markup=None):
        self.buttons_removed += 1


def _tap(handler, data, uid=UID):
    update = SimpleNamespace(update_id=9001, callback_query=_Query(data),
                             effective_user=SimpleNamespace(id=uid, username="u"))
    asyncio.run(getattr(tb, handler)(update, None))
    return update.callback_query


@pytest.fixture
def bot(monkeypatch, tmp_path):
    """슬롯 셋(콴텍·키움·IPO), 보유 없음. 신규 매수는 한도 차단으로 막아 둔다 —
    이 파일이 보는 것은 "실행을 시작했는가"까지다."""
    state = {"slots": [{"id": 1, "name": "콴텍", "current_capital": 4_000_000.0},
                       {"id": 2, "name": "키움", "current_capital": 3_000_000.0},
                       {"id": 3, "name": "IPO", "current_capital": 2_000_000.0}],
             "ipo": [], "flags": {}}
    monkeypatch.setattr(tb, "ALLOWED_IDS", {UID, OTHER})
    monkeypatch.setattr(tb, "APPROVAL_PENDING_FILE", tmp_path / "approval_pending.json")
    monkeypatch.setattr(tb, "REBALANCE_PENDING_FILE", tmp_path / "quant_pending.json")
    monkeypatch.setattr(tb, "_PRIVATE_PAPER_WRITE_EXECUTOR", None)
    monkeypatch.setattr(tb, "_list_runtime_paper_slots", lambda: list(state["slots"]))
    monkeypatch.setattr(tb._pdb, "list_slots", lambda: list(state["slots"]))
    monkeypatch.setattr(tb, "_list_runtime_paper_positions", lambda slot=None: [])
    monkeypatch.setattr(tb, "_runtime_paper_slot_summary",
                        lambda slot_id: {"id": slot_id, "current_capital": 1.0})
    monkeypatch.setattr(tb, "_equity_budget", lambda *a, **k: (0.0, {}))
    monkeypatch.setattr(tb, "_slot_hard_stop_reason", lambda name: "시험용 차단")
    monkeypatch.setattr(tb, "_equity_block_line", lambda budget: None)
    monkeypatch.setattr(tb, "_direct_paper_write", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("이 시험에서는 매매가 기록되면 안 된다")))
    monkeypatch.setattr(tb._pdb, "ipo_upsert",
                        lambda **kw: state["ipo"].append(kw) or {"id": len(state["ipo"])})
    monkeypatch.setattr(tb, "_load_rebalance_flag", lambda: state["flags"])
    monkeypatch.setattr(tb, "_save_rebalance_flag", lambda flag: None)
    tb._PENDING_APPROVALS.clear()
    yield state
    tb._PENDING_APPROVALS.clear()


def _restart():
    """봇 재시작 — 메모리는 날아가고 디스크만 남는다."""
    tb._PENDING_APPROVALS.clear()


def test_the_kium_button_still_works_after_a_restart(bot):
    tb._pending_put("kium", UID, W46, RECS)
    _restart()

    query = _tap("handle_kium_paper_callback", f"kium_paper:approve:{UID}:{W46}")

    text = "\n".join(query.message.replies)
    assert "저장된 스캔 결과가 없습니다" not in text
    assert f"✅ {W46} 키움봇 paper 완료" in text


def test_the_ipo_button_still_works_after_a_restart(bot):
    tb._pending_put("ipo", UID, W46, [{"corp_name": "새내기", "grade": "A+",
                                        "total_score": 88, "final_price": 20000}])
    _restart()

    query = _tap("handle_ipo_paper_callback", f"ipo_paper:approve:{UID}:{W46}")

    assert [r["name"] for r in bot["ipo"]] == ["새내기"]
    assert bot["ipo"][0]["alloc_amount"] == 2_000_000.0
    assert f"✅ {W46} IPO봇 paper 구독 완료" in "\n".join(query.message.replies)


def test_a_quant_pending_written_by_the_old_format_is_still_honoured(bot):
    """배포 전에 나간 알림의 버튼 — v3.59 단일 파일에서 되살린다."""
    rp.save_pending(tb.REBALANCE_PENDING_FILE, UID, "2026-11",
                    [{"ticker": "005930", "name": "삼성전자", "current_price": 70000}])

    query = _tap("handle_quant_paper_callback", f"quant_paper:approve:{UID}:2026-11")

    assert "✅ 2026-11 콴텍봇 paper 리밸런싱 완료" in "\n".join(query.message.replies)
    assert not tb.REBALANCE_PENDING_FILE.exists()


@pytest.mark.parametrize("kind,handler,prefix,old,new", [
    ("kium", "handle_kium_paper_callback", "kium_paper", W45, W46),
    ("quant", "handle_quant_paper_callback", "quant_paper", "2026-10", "2026-11"),
    ("ipo", "handle_ipo_paper_callback", "ipo_paper", W45, W46),
])
def test_last_periods_button_does_not_execute_this_periods_pending(
        bot, kind, handler, prefix, old, new):
    tb._pending_put(kind, UID, new, [{"ticker": "000003", "name": "신규", "corp_name": "신규",
                                      "current_price": 5000}])

    query = _tap(handler, f"{prefix}:approve:{UID}:{old}")

    text = "\n".join(query.message.replies)
    assert old in text and new in text and "실행하지 않습니다" in text
    assert "완료" not in text and bot["ipo"] == []
    # 대기는 그대로 — 맞는 버튼은 여전히 된다
    assert tb._pending_take(kind, UID, new)[0]


def test_a_second_tap_finds_nothing_left_to_execute(bot):
    tb._pending_put("kium", UID, W46, RECS)
    _tap("handle_kium_paper_callback", f"kium_paper:approve:{UID}:{W46}")

    again = _tap("handle_kium_paper_callback", f"kium_paper:approve:{UID}:{W46}")

    assert again.message.replies == [
        "저장된 스캔 결과가 없습니다. 봇이 재시작됐거나 이미 처리됐을 수 있습니다."]


@pytest.mark.parametrize("kind,handler,prefix,period,missing", [
    ("kium", "handle_kium_paper_callback", "kium_paper", W46, "키움"),
    ("quant", "handle_quant_paper_callback", "quant_paper", "2026-11", "콴텍"),
    ("ipo", "handle_ipo_paper_callback", "ipo_paper", W46, "IPO"),
])
def test_a_missing_slot_aborts_instead_of_borrowing_another_strategys_slot(
        bot, kind, handler, prefix, period, missing):
    tb._pending_put(kind, UID, period, [{"ticker": "000003", "name": "신규",
                                         "corp_name": "신규", "current_price": 5000}])
    everything = list(bot["slots"])
    bot["slots"][:] = [s for s in everything if s["name"] != missing]

    query = _tap(handler, f"{prefix}:approve:{UID}:{period}")

    text = "\n".join(query.message.replies)
    assert f"'{missing}' 슬롯을 찾지 못해 실행하지 않았습니다" in text
    assert "완료" not in text and bot["ipo"] == []
    assert query.buttons_removed == 0                 # 버튼을 남겨 다시 누를 수 있게 한다

    # 슬롯을 고치면 같은 버튼이 그대로 실행된다
    bot["slots"][:] = everything
    retry = _tap(handler, f"{prefix}:approve:{UID}:{period}")
    assert "완료" in "\n".join(retry.message.replies)


def test_slot_lookup_ignores_case_and_never_falls_back():
    slots = [{"id": 1, "name": "콴텍"}, {"id": 3, "name": "ipo 슬롯"}]
    assert tb._find_slot(slots, "IPO")["id"] == 3
    assert tb._find_slot(slots, "키움") is None
    assert tb._find_slot([], "키움") is None


def test_one_users_skip_leaves_the_other_users_pending_alone(bot):
    """예전 `quant_paper:skip`은 uid와 무관하게 디스크의 대기를 지웠다."""
    tb._pending_put("quant", UID, "2026-11", [{"ticker": "A", "name": "가"}])
    tb._pending_put("quant", OTHER, "2026-11", [{"ticker": "B", "name": "나"}])
    _restart()

    query = _tap("handle_quant_paper_callback", f"quant_paper:skip:{UID}:2026-11")

    assert query.message.replies == ["⏭ 2026-11 리밸런싱 건너닙니다."]
    assert tb._pending_take("quant", UID, "2026-11") == ([], None)
    assert tb._pending_take("quant", OTHER, "2026-11")[0] == [{"ticker": "B", "name": "나"}]
    assert UID in bot["flags"]["2026-11"]["executed"]     # 건너뜀도 판단이다 — 다시 조르지 않는다


def test_skipping_an_old_button_does_not_discard_the_current_pending(bot):
    tb._pending_put("kium", UID, W46, RECS)

    _tap("handle_kium_paper_callback", f"kium_paper:skip:{UID}:{W45}")

    assert tb._pending_take("kium", UID, W46)[0] == RECS


def test_a_test_scan_replaces_the_real_pending_and_says_so_on_the_old_button(bot):
    """`/test_kium`은 `…-test` 기간으로 덮는다 — 진짜 주의 버튼은 거절돼야 한다."""
    tb._pending_put("kium", UID, W46, RECS)
    tb._pending_put("kium", UID, W46 + "-test", [{"ticker": "T", "name": "시험"}])

    query = _tap("handle_kium_paper_callback", f"kium_paper:approve:{UID}:{W46}")

    assert f"{W46}-test" in "\n".join(query.message.replies)
    assert "완료" not in "\n".join(query.message.replies)
