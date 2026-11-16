"""test_weekly_kium_scan.py — 주간 스캔 푸시가 텔레그램에 실제로 닿는가 (hermetic).

**2026-11-12.** `parse_mode="HTML"`로 보내면서 본문을 이스케이프하지 않았다. 권고
문구에 맨 `<`가 들어가는 것은 방어 규칙이 발동한 주뿐이라, **경고가 필요한 주에만**
메시지가 거절됐다.
"""
from __future__ import annotations

import weekly_kium_scan as wk

DEFENSIVE = ("📐 권장 비중: 주식 50% / 채권 50%\n"
             "KOSPI < 200일선 → 균형(50%) · VKOSPI 18.0 < 20.7(하위 20%) → 주식 +10%p\n"
             "R&D 비중 > 10% 종목")


def test_the_body_is_escaped_and_the_header_tag_survives():
    text = wk.build_tg_text("2026-11-16", DEFENSIVE)
    assert text.startswith("🗓 <b>주간 모멘텀 스캔 (2026-11-16)</b>\n")
    body = text.split("\n", 1)[1]
    assert "<" not in body and ">" not in body
    assert "KOSPI &lt; 200일선" in body and "R&amp;D" in body


def test_chunks_break_on_lines_not_inside_an_entity():
    """글자 수로 자르면 `&lt;`가 `&l` + `t;`로 갈려 다시 거절된다."""
    line = "KOSPI &lt; 200일선 → 균형(50%)"
    chunks = wk.split_lines("\n".join([line] * 400), limit=1000)
    assert len(chunks) > 1 and all(len(c) <= 1000 for c in chunks)
    assert all(c.count("&") == c.count("&lt;") for c in chunks)
    assert "\n".join(chunks) == "\n".join([line] * 400)


def test_a_rejected_html_message_is_resent_as_plain_text():
    """그래도 거절되면 평문으로 보낸다 — 알림이 사라지는 것보다 낫다."""
    sent = []

    def post(url, payload):
        sent.append(payload)
        if payload.get("parse_mode") == "HTML":
            raise OSError("HTTP Error 400: Bad Request")
        return True

    ok = wk._tg_send("TOKEN", "1", wk.build_tg_text("2026-11-16", DEFENSIVE), post=post)

    assert ok is True
    plain = [p for p in sent if "parse_mode" not in p]
    assert len(plain) == 1
    assert "KOSPI < 200일선" in plain[0]["text"] and "<b>" not in plain[0]["text"]


def test_a_message_that_fails_both_ways_is_reported_as_failed():
    def post(url, payload):
        raise OSError("network down")

    assert wk._tg_send("TOKEN", "1", "본문", post=post) is False


# ─── 스캔은 한 번만 (2026-11-12) ───────────────────────
#
# 글을 얻으려고 한 번, HTML·기록을 위해 또 한 번 돌렸다 — 시세 조회가 두 배였고
# 두 결과가 어긋날 수 있었다.


def _fake_kium(monkeypatch, calls):
    rows = [{"ticker": "000001", "name": "에이", "score": 0.5, "current_price": 1000.0,
             "return_1m": 0.02, "return_12m": 0.5, "as_of": "20261116"},
            {"ticker": "000002", "name": "비", "score": 0.3, "current_price": 2000.0,
             "return_1m": -0.01, "return_12m": 0.3, "as_of": "20261116"}]

    def scan_universe(market="KOSPI200", top_n=10, log_path=None, **kw):
        calls.append({"market": market, "top_n": top_n, "log_path": log_path})
        wk.kium_bot.LAST_SCAN_COVERAGE.update(
            {"universe": 200, "scored": 150, "fetch_failed": 50, "short": 0, "stale": 0,
             "undated": 0, "as_of_min": "20261116", "as_of_max": "20261116"})
        return rows[:top_n]

    monkeypatch.setattr(wk.kium_bot, "scan_universe", scan_universe)
    monkeypatch.setattr(wk.kium_bot, "fetch_kospi_close", lambda *a, **k: None)
    monkeypatch.setattr(wk.kium_bot, "fetch_vkospi_latest", lambda: None)
    monkeypatch.setattr(wk.kium_bot, "active_thresholds", lambda: (60.6, 20.7, "테스트"))
    return rows


def test_the_weekly_scan_runs_the_universe_once_and_reuses_it(monkeypatch):
    calls = []
    rows = _fake_kium(monkeypatch, calls)
    monkeypatch.setattr(wk.kium_bot, "run",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("두 번째 스캔")))

    scan = wk.compute_scan("KOSPI200", 2, with_crash=True, log_path="ledger.jsonl")

    assert len(calls) == 1 and calls[0]["log_path"] == "ledger.jsonl"
    assert scan["results"] == rows
    for row in rows:                                   # 글의 종목 = HTML·기록의 종목
        assert f"({row['ticker']})" in scan["text"]
        assert row["ticker"] in wk.make_html_report(
            scan["results"], scan["crash_signals"], scan["weight"], "KOSPI200")
    assert "200종목 중 150종목 산출" in scan["text"]     # 빠진 종목 수가 글에 있다


def test_an_undetermined_index_reaches_both_the_text_and_the_html(monkeypatch):
    """지수를 못 읽은 주에 「정상 운용」으로 나가지 않는다 — 글·HTML 모두."""
    calls = []
    _fake_kium(monkeypatch, calls)
    scan = wk.compute_scan("KOSPI200", 2, with_crash=True)
    assert scan["crash_signals"]["determined"] is False
    assert scan["weight"]["determined"] is False
    assert "판정 불가" in scan["text"]
    html_report = wk.make_html_report(scan["results"], scan["crash_signals"],
                                      scan["weight"], "KOSPI200")
    assert "signal-ok" not in html_report.split("</style>")[1]
    tg = wk.build_tg_text("2026-11-16", scan["text"])
    assert "<" not in tg.split("\n", 1)[1]             # 방어 문구의 '<'가 이스케이프된다


def test_a_dry_run_does_not_record_and_no_crash_skips_the_index(monkeypatch):
    calls = []
    _fake_kium(monkeypatch, calls)
    monkeypatch.setattr(wk.kium_bot, "fetch_kospi_close",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("지수 조회")))
    scan = wk.compute_scan("kospi200", 100, with_crash=False, log_path=None)
    assert calls == [{"market": "KOSPI200", "top_n": 50, "log_path": None}]
    assert scan["crash_signals"] is None and scan["weight"] is None


def test_a_failing_index_fetch_does_not_lose_the_scan(monkeypatch):
    calls = []
    rows = _fake_kium(monkeypatch, calls)
    monkeypatch.setattr(wk.kium_bot, "fetch_kospi_close",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("KRX down")))
    scan = wk.compute_scan("KOSPI200", 2, with_crash=True)
    assert scan["results"] == rows and scan["crash_signals"] is None
    assert "에이" in scan["text"]


def test_an_unknown_universe_is_rejected_before_any_fetch(monkeypatch):
    import pytest

    calls = []
    _fake_kium(monkeypatch, calls)
    with pytest.raises(ValueError, match="지원하지 않는 universe"):
        wk.compute_scan("NASDAQ", 10)
    assert calls == []


def test_importing_the_runner_does_not_open_the_operational_log_files():
    """import만으로 루트 로거에 운영 로그 파일이 달리면 테스트 세션의 경고가 거기 쌓인다."""
    import logging

    targets = {str(wk.LOG_DIR / "weekly_kium.err.log"), str(wk.LOG_DIR / "weekly_kium.out.log")}
    attached = [h for h in logging.getLogger().handlers
                if isinstance(h, logging.FileHandler) and h.baseFilename in targets]
    assert attached == []


def test_a_failed_scan_is_announced_and_exits_nonzero(monkeypatch):
    """조용히 끝나면 그 주의 스캔이 없었다는 것을 아무도 모른다(2026-11-09 DNS)."""
    import pytest

    pushed = []
    monkeypatch.setattr(wk, "_setup_runtime", lambda: None)
    monkeypatch.setattr(wk, "_bot_signal_path", lambda: None)
    monkeypatch.setattr(wk, "compute_scan",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("nodename nor servname")))
    monkeypatch.setattr(wk, "push_telegram", lambda text: pushed.append(text) or 1)
    monkeypatch.setattr("sys.argv", ["weekly_kium_scan.py"])

    with pytest.raises(SystemExit) as info:
        wk.main()

    assert info.value.code == 1
    assert len(pushed) == 1 and "주간 스캔 실패" in pushed[0] and "nodename" in pushed[0]


def test_main_scans_once_and_pushes_the_same_text_it_saved(monkeypatch, tmp_path, capsys):
    calls, pushed = [], []
    _fake_kium(monkeypatch, calls)
    monkeypatch.setattr(wk, "_setup_runtime", lambda: None)
    monkeypatch.setattr(wk, "_bot_signal_path", lambda: "ledger.jsonl")
    monkeypatch.setattr(wk, "REPORT_DIR", tmp_path)
    monkeypatch.setattr(wk, "push_telegram", lambda text: pushed.append(text) or 1)
    monkeypatch.setattr(wk, "push_slack", lambda text: False)
    monkeypatch.setattr("sys.argv", ["weekly_kium_scan.py", "--top", "2"])

    wk.main()

    assert len(calls) == 1 and calls[0]["log_path"] == "ledger.jsonl"
    saved = next(tmp_path.glob("kium_weekly_*.txt")).read_text(encoding="utf-8")
    assert saved in capsys.readouterr().out
    assert "(000001)" in saved and "000001" in next(tmp_path.glob("*.html")).read_text(encoding="utf-8")
    assert len(pushed) == 1 and "에이" in pushed[0]
