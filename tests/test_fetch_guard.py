"""test_fetch_guard.py — 외부 호출 한 겹: 끝나는 시간 제한·유한한 재시도·조용한 출력.

가짜 함수(멈춤·예외·빈 응답)만 쓴다. 네트워크 없음. 멈춘 호출은 Event로 풀어 준다.
"""
from __future__ import annotations

import sys
import threading
import time

import pytest

import fetch_guard as fg


@pytest.fixture(autouse=True)
def _clean_abandoned():
    fg._abandoned.clear()
    yield
    fg._abandoned.clear()


def _no_sleep(_seconds):
    return None


# ─── 네 가지 상태가 갈린다 ────────────────────────────


def test_a_value_is_ok_and_carries_rows_and_source():
    got = fg.guarded_fetch("t:ok", lambda x: [1, 2, x], 3, timeout=1)
    assert got.status == "ok" and got.ok and not got.failed
    assert got.value == [1, 2, 3] and got.rows == 3
    assert got.source == "t:ok" and got.attempts == 1 and got.fetched_at


def test_an_empty_answer_is_not_an_error_and_is_not_retried():
    """휴장일의 빈 응답과 장애는 다르다 — 예전에는 둘 다 `[]`였다."""
    calls = []
    got = fg.guarded_fetch("t:empty", lambda: calls.append(1) or [], timeout=1,
                           retries=3, sleep=_no_sleep)
    assert got.status == "empty" and got.rows == 0 and not got.failed
    assert len(calls) == 1
    assert fg.guarded_fetch("t:none", lambda: None, timeout=1).status == "empty"


def test_an_exception_becomes_an_error_status_with_its_reason():
    def boom():
        raise ConnectionError("KRX down")

    got = fg.guarded_fetch("t:err", boom, timeout=1, retries=0)
    assert got.status == "error" and got.failed and got.value is None
    assert "ConnectionError" in got.detail and "KRX down" in got.detail
    assert isinstance(got.error, ConnectionError)


def test_a_hung_call_returns_within_the_timeout():
    """「3초만 대기」가 무제한이었던 자리 — 기다림은 반드시 끝난다."""
    release = threading.Event()
    started = time.monotonic()
    try:
        got = fg.guarded_fetch("t:hang", release.wait, 30, timeout=0.1)
        waited = time.monotonic() - started
    finally:
        release.set()
    assert got.status == "timeout" and got.failed
    assert waited < 2.0
    assert "0.1초" in got.detail


def test_empty_error_and_timeout_are_three_different_statuses():
    release = threading.Event()
    try:
        statuses = {
            fg.guarded_fetch("t:a", lambda: [], timeout=1).status,
            fg.guarded_fetch("t:b", lambda: 1 / 0, timeout=1, retries=0).status,
            fg.guarded_fetch("t:c", release.wait, 30, timeout=0.05).status,
        }
    finally:
        release.set()
    assert statuses == {"empty", "error", "timeout"}


# ─── 재시도는 유한하다 ────────────────────────────────


def test_an_error_is_retried_with_backoff_and_then_succeeds():
    calls, slept = [], []

    def flaky():
        calls.append(1)
        if len(calls) < 3:
            raise TimeoutError("일시 장애")
        return {"value": 1}

    got = fg.guarded_fetch("t:flaky", flaky, timeout=1, retries=2, backoff=0.5,
                           sleep=slept.append)
    assert got.status == "ok" and got.attempts == 3
    assert slept == [0.5, 1.0]


def test_retries_stop_at_the_limit():
    calls = []

    def boom():
        calls.append(1)
        raise RuntimeError("계속 실패")

    got = fg.guarded_fetch("t:dead", boom, timeout=1, retries=2, sleep=_no_sleep)
    assert got.status == "error" and got.attempts == 3 and len(calls) == 3


def test_a_timeout_is_not_retried_unless_asked():
    release = threading.Event()
    calls = []

    def hang():
        calls.append(1)
        release.wait(30)

    try:
        got = fg.guarded_fetch("t:noretry", hang, timeout=0.05, retries=3, sleep=_no_sleep)
        assert got.status == "timeout" and len(calls) == 1
        again = fg.guarded_fetch("t:retry", hang, timeout=0.05, retries=1,
                                 retry_timeout=True, sleep=_no_sleep)
        assert again.status == "timeout" and again.attempts == 2
    finally:
        release.set()


def test_backoff_doubles():
    assert fg.backoff_delays(3, 0.5) == [0.5, 1.0, 2.0]
    assert fg.backoff_delays(0, 0.5) == []


# ─── 버려진 스레드는 쌓이지 않는다 ─────────────────────


def test_abandoned_calls_are_counted_and_released_when_they_finish():
    release = threading.Event()
    got = fg.guarded_fetch("t:count", release.wait, 30, timeout=0.05)
    assert got.status == "timeout" and fg.abandoned("t:count") == 1
    release.set()
    deadline = time.monotonic() + 2
    while fg.abandoned("t:count") and time.monotonic() < deadline:
        time.sleep(0.01)
    assert fg.abandoned("t:count") == 0


def test_a_stuck_source_stops_starting_new_calls(monkeypatch):
    """상류가 멈춘 동안 호출마다 스레드를 하나씩 버리면 수백 개가 쌓인다."""
    monkeypatch.setattr(fg, "MAX_ABANDONED", 2)
    release = threading.Event()
    calls = []

    def hang():
        calls.append(1)
        release.wait(30)

    try:
        for _ in range(2):
            assert fg.guarded_fetch("t:stuck", hang, timeout=0.05).status == "timeout"
        blocked = fg.guarded_fetch("t:stuck", hang, timeout=0.05)
        assert blocked.status == "timeout" and "새로 부르지 않았다" in blocked.detail
        assert len(calls) == 2                       # 세 번째는 시작도 안 했다
        # 다른 source는 막히지 않는다.
        assert fg.guarded_fetch("t:other", lambda: [1], timeout=1).status == "ok"
    finally:
        release.set()


def test_the_worker_is_a_daemon_thread_so_it_cannot_hold_the_process():
    seen = {}

    def probe():
        seen["daemon"] = threading.current_thread().daemon
        seen["name"] = threading.current_thread().name
        return 1

    fg.guarded_fetch("t:daemon", probe, timeout=1)
    assert seen == {"daemon": True, "name": "fetch:t:daemon"}


def test_without_a_timeout_the_call_runs_in_the_calling_thread():
    seen = {}
    got = fg.guarded_fetch("t:inline", lambda: seen.setdefault("t", threading.current_thread()) and 1,
                           timeout=None)
    assert got.status == "ok" and seen["t"] is threading.current_thread()


# ─── 조용한 출력 ──────────────────────────────────────


def test_a_chatty_client_does_not_reach_stdout(capsys):
    def chatty():
        print("로그인 ID: secret-user")
        sys.stderr.write("warning: secret-user\n")
        return [1]

    got = fg.guarded_fetch("t:chatty", chatty, timeout=1)
    out = capsys.readouterr()
    assert got.status == "ok"
    assert "secret-user" not in out.out and "secret-user" not in out.err


def test_quiet_false_lets_the_output_through(capsys):
    fg.guarded_fetch("t:loud", lambda: print("보여야 한다") or [1], timeout=1, quiet=False)
    assert "보여야 한다" in capsys.readouterr().out


def test_a_hung_quiet_call_does_not_swallow_the_main_threads_output(capsys):
    """redirect_stdout이었다면 버려진 스레드가 stdout을 쥔 채 남아 요약 JSON이 사라진다."""
    release = threading.Event()
    try:
        got = fg.guarded_fetch("t:hungquiet", release.wait, 30, timeout=0.05)
        print("수집기 요약")
        assert got.status == "timeout"
        assert "수집기 요약" in capsys.readouterr().out
    finally:
        release.set()


def test_quiet_output_is_per_thread_and_restores_the_stream(capsys):
    before = sys.stdout
    with fg.quiet_output():
        print("이 스레드 — 버려진다")
        other = threading.Thread(target=lambda: print("다른 스레드 — 보인다"))
        other.start()
        other.join()
    print("끝난 뒤 — 보인다")
    out = capsys.readouterr().out
    assert "버려진다" not in out
    assert "다른 스레드 — 보인다" in out and "끝난 뒤 — 보인다" in out
    assert sys.stdout is before


# ─── 값에서 행 수·마지막 관측일 ───────────────────────


def test_rows_and_last_obs_are_read_from_a_frame_or_a_payload():
    import pandas as pd

    frame = pd.DataFrame({"Close": [1.0, 2.0]},
                         index=pd.to_datetime(["2026-09-16", "2026-09-17"]))
    got = fg.guarded_fetch("t:frame", lambda: frame, timeout=1)
    assert got.rows == 2 and got.last_obs == "20260917"
    assert fg.guarded_fetch("t:emptyframe", lambda: frame.iloc[0:0], timeout=1).status == "empty"

    payload = {"as_of": "20261008", "series": {"date": ["20260916", "20260917"],
                                              "close": [1.0, 2.0]}}
    got = fg.guarded_fetch("t:payload", lambda: payload, timeout=1)
    assert got.rows == 2 and got.last_obs == "20260917"      # 요청일(as_of)이 아니다
    assert fg.guarded_fetch("t:scalar", lambda: 18.5, timeout=1).rows == 1


def test_callers_can_say_how_to_count():
    got = fg.guarded_fetch("t:custom", lambda: {"rows": []}, timeout=1,
                           rows_of=lambda v: len(v["rows"]))
    assert got.status == "empty"


# ─── 꺼내 쓰기·비밀값 ─────────────────────────────────


def test_unwrap_returns_the_value_or_raises_with_the_status():
    assert fg.guarded_fetch("t:u", lambda: [1], timeout=1).unwrap() == [1]
    assert fg.guarded_fetch("t:u", lambda: [], timeout=1).unwrap() == []
    with pytest.raises(fg.FetchFailed) as info:
        fg.guarded_fetch("t:u", lambda: [], timeout=1).unwrap(allow_empty=False)
    assert info.value.fetched.status == "empty"
    with pytest.raises(fg.FetchFailed, match="t:u error"):
        fg.guarded_fetch("t:u", lambda: 1 / 0, timeout=1, retries=0).unwrap()


def test_secrets_in_an_error_message_are_not_logged():
    def boom():
        raise RuntimeError("GET https://x/y?series_id=VIXCLS&api_key=abc123SECRET&file_type=json "
                           "https://api.telegram.org/bot12345:AAsecret/sendMessage")

    got = fg.guarded_fetch("t:secret", boom, timeout=1, retries=0)
    assert "abc123SECRET" not in got.detail and "AAsecret" not in got.detail
    assert "api_key=***" in got.detail and "series_id=VIXCLS" in got.detail


def test_failures_are_logged_with_their_status(caplog):
    with caplog.at_level("INFO", logger="fetch_guard"):
        fg.guarded_fetch("t:log-empty", lambda: [], timeout=1)
        fg.guarded_fetch("t:log-error", lambda: 1 / 0, timeout=1, retries=0)
    text = caplog.text
    assert "t:log-empty → empty" in text and "t:log-error → error" in text
    levels = {r.getMessage().split(" ")[1]: r.levelname for r in caplog.records}
    # 빈 응답은 휴장일마다 나온다 — 기록이지 경고가 아니다.
    assert levels == {"t:log-empty": "INFO", "t:log-error": "WARNING"}
