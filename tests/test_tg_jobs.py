"""반복 잡 등록 · 고정 작업 목록 · 상태 파일 저장 (hermetic).

**2026-11-12.** 세 가지를 같이 본다.

1. 콴텍·키움·IPO 잡은 `job_kwargs` 없이 등록돼 APScheduler 기본값(놓친 회차 허용
   1초)으로 돌았다. 주기가 6~24시간인 잡이라 한 번 버려지면 다음 검사가 한참 뒤다.
2. "자동작업 목록"에 나오는 고정 작업 설명이 손으로 적은 6줄이었다. 장중 모니터가
   30분(실제 5분)으로 남아 있었고 뒤에 생긴 잡 7개가 빠져 있었다.
3. 상태 JSON을 `write_text`로 썼다 — 쓰는 도중 죽으면 반쯤 쓴 파일이 남는다.
"""
from __future__ import annotations

import ast
import json
import os
import stat
from pathlib import Path

import pytest

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test-token")
os.environ.setdefault("ALLOWED_TELEGRAM_USER_ID", "1")

import telegram_bot as tb  # noqa: E402

SRC = (Path(__file__).resolve().parents[1] / "scripts" / "telegram_bot.py").read_text(
    encoding="utf-8")


class _JobQueue:
    def __init__(self):
        self.calls: list[dict] = []

    def run_repeating(self, callback, **kwargs):
        self.calls.append({"callback": callback, **kwargs})


@pytest.fixture(scope="module")
def registered():
    queue = _JobQueue()
    tb._register_jobs(queue)
    return queue.calls


def test_every_job_states_what_happens_to_a_missed_run(registered):
    """기본값(1초)에 맡긴 잡이 하나라도 있으면 실패한다."""
    assert len(registered) >= 13
    for call in registered:
        kwargs = call.get("job_kwargs") or {}
        assert kwargs.get("max_instances") == 1, call["name"]
        assert kwargs.get("coalesce") is True, call["name"]
        assert isinstance(kwargs.get("misfire_grace_time"), int), call["name"]
        assert kwargs["misfire_grace_time"] >= 30, call["name"]


def test_the_grace_never_exceeds_the_interval(registered):
    """허용이 주기보다 길면 밀린 회차가 다음 회차와 겹친다."""
    for call in registered:
        assert call["job_kwargs"]["misfire_grace_time"] <= call["interval"], call["name"]


def test_slow_jobs_tolerate_a_late_start(registered):
    """주기가 6시간 이상인 잡은 몇 초 밀렸다고 회차를 버리면 안 된다."""
    for call in registered:
        if call["interval"] >= 6 * 3600:
            assert call["job_kwargs"]["misfire_grace_time"] >= 300, call["name"]


def test_job_names_are_unique_and_callbacks_are_coroutines(registered):
    import inspect

    names = [c["name"] for c in registered]
    assert len(names) == len(set(names))
    assert all(inspect.iscoroutinefunction(c["callback"]) for c in registered)


def test_every_registered_job_is_described_to_the_user(registered):
    """등록과 설명이 1:1 — 잡을 더하고 목록을 잊으면 여기서 걸린다."""
    assert {c["name"] for c in registered} == set(tb._JOB_DESCRIPTIONS)
    assert tb._BUILTIN_JOBS == list(tb._JOB_DESCRIPTIONS.values())


def test_the_monitor_interval_shown_is_the_real_one():
    line = tb._JOB_DESCRIPTIONS["intraday_monitor"]
    assert f"{tb.INTRADAY_MONITOR_INTERVAL_SEC // 60}분" in line and "30분" not in line


def test_the_automation_list_shows_the_fixed_jobs(monkeypatch):
    monkeypatch.setattr(tb._asch, "format_list", lambda: "등록된 자동 작업이 없습니다.")
    text = tb._full_automation_list()
    for line in tb._JOB_DESCRIPTIONS.values():
        assert f"• {line}" in text


def test_no_repeating_job_is_registered_without_job_kwargs_anywhere_in_the_module():
    """`_register_jobs` 밖에서 등록하는 코드가 생겨도 잡는다(소스 전체)."""
    calls = [n for n in ast.walk(ast.parse(SRC))
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
             and n.func.attr in ("run_repeating", "run_daily", "run_once")]
    assert calls
    for call in calls:
        keywords = {kw.arg for kw in call.keywords}
        assert {"name", "job_kwargs"} <= keywords, f"{call.lineno}행"


def test_the_unregistered_news_digest_job_is_gone():
    assert not hasattr(tb, "news_digest_job")
    assert not any(name.startswith("NEWS_") for name in dir(tb))


# ─── 상태 파일 저장 ──────────────────────────────────


def test_state_is_written_atomically_and_privately(tmp_path):
    path = tmp_path / "state" / "flag.json"
    tb.save_json_atomic(path, {"2026-W46": [1], "한글": "값"}, indent=2)

    assert json.loads(path.read_text(encoding="utf-8")) == {"2026-W46": [1], "한글": "값"}
    assert "한글" in path.read_text(encoding="utf-8")            # ensure_ascii=False
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert [f.name for f in path.parent.iterdir()] == ["flag.json"]


def test_a_crash_mid_write_keeps_the_previous_state(tmp_path, monkeypatch):
    """반쯤 쓴 파일은 '파일 없음'으로 읽혀 플래그가 통째로 사라진다."""
    import rebalance_pending as rp

    path = tmp_path / "flag.json"
    tb.save_json_atomic(path, {"2026-W45": [1]})
    monkeypatch.setattr(rp.os, "replace",
                        lambda src, dst: (_ for _ in ()).throw(OSError("죽음")))

    with pytest.raises(OSError):
        tb.save_json_atomic(path, {"2026-W46": [1]})

    assert json.loads(path.read_text(encoding="utf-8")) == {"2026-W45": [1]}


def test_the_flag_savers_go_through_the_atomic_helper(tmp_path, monkeypatch):
    monkeypatch.setattr(tb, "KIUM_FLAG_FILE", tmp_path / "kium.json")
    monkeypatch.setattr(tb, "IPO_FLAG_FILE", tmp_path / "ipo.json")
    monkeypatch.setattr(tb, "REBALANCE_FLAG_FILE", tmp_path / "quant.json")
    monkeypatch.setattr(tb, "_INTRADAY_PEAKS_PATH", tmp_path / "peaks.json")

    tb._save_kium_flag({"2026-W46": [1]})
    tb._save_ipo_flag({"2026-W46": [1]})
    tb._save_rebalance_flag({"2026-11": {"pushed": [1], "executed": [], "pushes": {}}})
    tb._save_intraday_state({"peaks": {"k": 0.1}, "px": {}, "naver_streak": 0})

    assert tb._load_kium_flag() == {"2026-W46": [1]}
    assert tb._load_ipo_flag() == {"2026-W46": [1]}
    assert tb._load_rebalance_flag()["2026-11"]["pushed"] == [1]
    assert tb._load_intraday_state()["peaks"] == {"k": 0.1}
    assert sorted(f.name for f in tmp_path.iterdir()) == [
        "ipo.json", "kium.json", "peaks.json", "quant.json"]


def test_no_state_file_is_written_with_write_text():
    assert ".write_text(" not in SRC


# ─── main()을 실제로 돌린다 (네트워크 없이) ──────────


def test_main_wires_handlers_jobs_and_the_error_handler(monkeypatch, tmp_path):
    """`main()`은 폴링 직전까지 실제 PTB 객체로 돈다 — 등록 코드의 오타·인자 오류가
    부팅 때가 아니라 여기서 드러난다(2026-09-01 `/파라미터` 사고와 같은 종류)."""
    pytest.importorskip("apscheduler")
    started = []

    monkeypatch.setattr(tb, "TOKEN", tb.TOKEN)
    monkeypatch.setattr(tb, "ALLOWED_IDS", set(tb.ALLOWED_IDS))
    monkeypatch.setattr(tb, "load_config", lambda environ=None: ("123456:TEST-TOKEN", {1}))
    monkeypatch.setattr(tb, "_configure_logging", lambda: None)
    monkeypatch.setattr(tb, "_start_private_write_runtime", lambda: None)
    monkeypatch.setattr(tb, "_setup_agent_tools", lambda: None)
    monkeypatch.setattr(tb, "_seed_default_schedules", lambda: None)
    monkeypatch.setattr(tb, "RAW_INBOX", tmp_path / "inbox")
    monkeypatch.setattr(tb.Application, "run_polling",
                        lambda self, **kwargs: started.append(self))

    tb.main()

    app = started[0]
    assert tb.ALLOWED_IDS == {1} and tb.TOKEN == "123456:TEST-TOKEN"
    assert tb._on_error in app.error_handlers
    assert sum(len(group) for group in app.handlers.values()) >= 20
    assert {job.name for job in app.job_queue.jobs()} == set(tb._JOB_DESCRIPTIONS)
