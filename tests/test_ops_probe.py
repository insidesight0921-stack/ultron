"""test_ops_probe.py — 운영 감시(순수 판정·전이·기록) 검증. 네트워크·lsof·launchctl 없음."""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import ops_probe as op

NOW = datetime(2026, 10, 8, 11, 0, 0)          # 목요일


# ─── 신선도 판정 ─────────────────────────────────────


def test_weekdays_between_skips_weekends_and_rejects_garbage():
    assert op.weekdays_between("20261007", "20261008") == 1
    assert op.weekdays_between("2026-10-02", "20261008") == 4      # 금→목: 월화수목
    assert op.weekdays_between("20261008", "20261008") == 0
    assert op.weekdays_between("nope", "20261008") == -1


def test_the_frozen_kospi_cache_is_caught():
    """2026-09-17에 멈춘 캐시 — 3주면 15평일, 문턱 3 이상이라 실패."""
    item = op.FRESHNESS[0]
    got = op.judge_freshness(item, "20260917", NOW)
    assert got["ok"] is False and got["lag"] == 15 and "≥ 3" in got["detail"]


def test_a_one_day_lag_is_fine():
    """음성 대조: 어제까지 있으면(오늘 16:20 전) 정상."""
    got = op.judge_freshness(op.FRESHNESS[0], "20261007", NOW)
    assert got["ok"] is True and got["lag"] == 1


def test_a_long_weekend_does_not_trip_the_default_threshold():
    """음성 대조: 추석 연휴(목·금 휴장) 뒤 월요일 아침 — 마지막 수요일, 평일 3개 = 문턱 3 → 실패.

    이게 바로 문턱의 경계다. 연휴 뒤 첫 아침은 울릴 수 있고, 그날 16:20 수집이
    돌면 꺼진다. 「2평일 지연은 항상 정상」만 고정한다.
    """
    monday = datetime(2026, 9, 28, 9, 0)
    assert op.judge_freshness(op.FRESHNESS[0], "20260925", monday)["ok"] is True   # 금 → 월: 0
    assert op.judge_freshness(op.FRESHNESS[0], "20260924", monday)["ok"] is True   # 목 → 월: 1


def test_missing_record_is_a_failure_not_a_pass():
    got = op.judge_freshness(op.FRESHNESS[0], None, NOW)
    assert got["ok"] is False and got["detail"] == "기록 없음"


def test_hour_based_freshness_for_the_bot_log():
    item = next(i for i in op.FRESHNESS if i["kind"] == "mtime_h")
    assert op.judge_freshness(item, "2026-10-08T10:30:00", NOW)["ok"] is True
    got = op.judge_freshness(item, "2026-10-08T03:00:00", NOW)
    assert got["ok"] is False and got["lag"] == 8.0


# ─── 포트·launchd 파서와 판정 ────────────────────────


LSOF = """COMMAND   PID        USER   FD   TYPE             DEVICE SIZE/OFF NODE NAME
java    59871 byunhyunjun   63u  IPv6 0xb9b66c0db96df612      0t0  TCP *:http-alt (LISTEN)
Python  89961 byunhyunjun    3u  IPv4 0xa915cc1a6f4f1a06      0t0  TCP *:http-alt (LISTEN)
Python  89979 byunhyunjun    3u  IPv4 0x1bfe0d60eeca2924      0t0  TCP localhost:http-alt (LISTEN)
"""


def test_the_three_listener_overlap_of_0909_is_flagged():
    rows = op.parse_lsof(LSOF)
    assert [r["pid"] for r in rows] == ["59871", "89961", "89979"]
    got = op.judge_port(op.SERVICES[0], rows)
    assert got["ok"] is False and "3개 겹침" in got["detail"] and "java(59871)" in got["detail"]


def test_one_listener_is_fine_and_none_is_dead():
    one = op.parse_lsof("\n".join(LSOF.splitlines()[:1] + LSOF.splitlines()[3:]))
    assert op.judge_port(op.SERVICES[0], one)["ok"] is True
    assert op.judge_port(op.SERVICES[0], [])["detail"] == "듣는 프로세스 없음"


LAUNCHCTL = """PID\tStatus\tLabel
-\t0\tcom.hyunjun.ai-agent.signal-review
-\t1\tcom.hyunjun.ai-agent.weekly-kium-scan
89979\t0\tcom.hyunjun.ai-agent.paper
-\t0\tcom.apple.something
"""


def test_launchctl_rows_are_filtered_to_the_project_and_nonzero_exit_fails():
    rows = op.parse_launchctl(LAUNCHCTL)
    assert [r["label"] for r in rows] == ["signal-review", "weekly-kium-scan", "paper"]
    verdicts = {v["name"]: v for v in op.judge_launchd(rows)}
    assert verdicts["launchd weekly-kium-scan"]["ok"] is False
    assert "종료 코드 1" in verdicts["launchd weekly-kium-scan"]["detail"]
    assert verdicts["launchd signal-review"]["ok"] is True
    assert verdicts["launchd paper"]["detail"] == "PID 89979"


# ─── 전이: 바뀔 때만 말한다 ──────────────────────────


def _rec(*failing, at="2026-10-08T11:00:00"):
    names = ["A", "B", "C"]
    return {"at": at, "n": 3, "failing": sorted(failing),
            "checks": [{"name": n, "ok": n not in failing, "detail": f"{n} 상세"} for n in names]}


def test_first_run_with_failures_alerts_and_a_clean_first_run_does_not():
    assert op.transition(None, _rec("A"))["changed"] is True
    assert op.transition(None, _rec())["changed"] is False


def test_the_same_failure_twice_is_silent():
    """음성 대조: 15분마다 같은 말을 하지 않는다."""
    tr = op.transition(_rec("A"), _rec("A"))
    assert tr == {"broke": [], "fixed": [], "changed": False}


def test_a_recovery_is_reported_once():
    tr = op.transition(_rec("A"), _rec())
    assert tr["fixed"] == ["A"] and tr["changed"] is True
    assert op.transition(_rec(), _rec())["changed"] is False


def test_the_alert_names_what_broke_what_recovered_and_what_remains():
    text = op.format_alert(op.transition(_rec("A", "B"), _rec("B", "C")), _rec("B", "C"))
    assert "새로 깨짐" in text and "C: C 상세" in text
    assert "다시 정상" in text and "· A" in text
    assert "계속 깨져 있음 1건: B" in text
    assert "고치지 않습니다" in text


# ─── 파일에서 '마지막 기록' 읽기 ─────────────────────


def _roots(tmp_path: Path) -> dict:
    r = {"shareable": tmp_path / "s", "state": tmp_path / "st", "logs": tmp_path / "l"}
    for p in r.values():
        p.mkdir()
    return r


def test_last_of_reads_series_jsonl_and_mtime(tmp_path):
    roots = _roots(tmp_path)
    d = roots["shareable"] / "cache" / "indices"
    d.mkdir(parents=True)
    (d / "market_index_KOSPI_20261008.json").write_text(json.dumps(
        {"series": {"date": ["20260916", "20260917"], "close": [1, 2]}}), encoding="utf-8")
    assert op.last_of(op.FRESHNESS[0], roots) == "20260917"
    (roots["state"] / "proxy_indicators.jsonl").write_text(
        '{"day":"20261006"}\n{"day":"20261007","x":1}\n', encoding="utf-8")
    item = next(i for i in op.FRESHNESS if i["name"] == "대리 지표 기록")
    assert op.last_of(item, roots) == "20261007"
    (roots["logs"] / "market_data_collector.out.log").write_text("x", encoding="utf-8")
    item = next(i for i in op.FRESHNESS if i["name"] == "수집기 로그")
    assert op.last_of(item, roots) == datetime.now().strftime("%Y%m%d")


def test_last_of_is_none_for_missing_or_broken_files(tmp_path):
    roots = _roots(tmp_path)
    assert op.last_of(op.FRESHNESS[0], roots) is None
    (roots["state"] / "proxy_indicators.jsonl").write_text("not json\n", encoding="utf-8")
    item = next(i for i in op.FRESHNESS if i["name"] == "대리 지표 기록")
    assert op.last_of(item, roots) is None


# ─── 한 바퀴: 재고·기록·알림 ─────────────────────────


def _fake_probe_kw(roots, listeners_by_port=None):
    return dict(
        now=NOW, roots=roots,
        health=lambda svc: {"name": f"{svc['name']} health", "ok": True, "detail": "HTTP 200"},
        listeners=lambda port: (listeners_by_port or {}).get(port, [{"command": "Python", "pid": "1", "name": "x"}]),
        launchctl=lambda: "PID\tStatus\tLabel\n-\t0\tcom.hyunjun.ai-agent.paper\n",
        ledger=lambda: [],        # 운영 원장을 읽지 않는다(hermetic)
        backup=lambda: [],        # 운영 백업 폴더를 읽지 않는다
    )


def test_run_once_records_and_alerts_only_on_change(tmp_path):
    roots = _roots(tmp_path)
    sent = []
    cur, tr = op.run_once(state_dir=roots["state"], sender=lambda t: sent.append(t) or 1,
                          **_fake_probe_kw(roots))
    # 신선도 항목은 파일이 없으니 전부 "기록 없음" — 첫 실행에 깨진 것이 있어 알린다
    assert tr["changed"] is True and len(sent) == 1 and "기록 없음" in sent[0]
    assert op.ledger_path(roots["state"]).exists() and op.latest_path(roots["state"]).exists()
    # 같은 상태로 한 번 더 — 조용하다
    cur2, tr2 = op.run_once(state_dir=roots["state"], sender=lambda t: sent.append(t) or 1,
                            **_fake_probe_kw(roots))
    assert tr2["changed"] is False and len(sent) == 1
    rows = op.ledger_path(roots["state"]).read_text(encoding="utf-8").splitlines()
    assert len(rows) == 2 and json.loads(rows[-1])["failing"] == cur2["failing"]


def test_the_ledger_row_is_compact_and_the_latest_file_is_full(tmp_path):
    roots = _roots(tmp_path)
    cur, _ = op.run_once(state_dir=roots["state"], sender=lambda t: 1, alert=False,
                         **_fake_probe_kw(roots))
    row = json.loads(op.ledger_path(roots["state"]).read_text(encoding="utf-8").splitlines()[0])
    assert set(row) == {"at", "n", "failing", "checks"} and "detail" not in row["checks"][0]
    latest = json.loads(op.latest_path(roots["state"]).read_text(encoding="utf-8"))
    assert latest["checks"][0]["detail"]


def test_no_lsof_means_the_port_check_is_skipped_not_failed(tmp_path):
    roots = _roots(tmp_path)
    kw = _fake_probe_kw(roots)
    kw["listeners"] = lambda port: None
    cur = op.probe(**kw)
    assert not any("포트" in c["name"] for c in cur["checks"])


def test_probe_does_not_write_anything(tmp_path):
    roots = _roots(tmp_path)
    op.probe(**_fake_probe_kw(roots))
    assert list(roots["state"].iterdir()) == []


def test_ledger_invariants_are_part_of_the_probe(tmp_path):
    """원장이 스스로와 어긋나면 운영 감시가 말한다 — 다른 추적 중에 우연히 찾지 않는다."""
    roots = _roots(tmp_path)
    kw = _fake_probe_kw(roots)
    kw["ledger"] = lambda: [
        {"name": "원장: 슬롯 현금 = 시드 + 거래 합", "ok": False,
         "detail": "키움: DB가 +5,000,000원"}]
    cur = op.probe(**kw)
    assert "원장: 슬롯 현금 = 시드 + 거래 합" in cur["failing"]


def test_the_default_ledger_check_never_raises(monkeypatch):
    """감시는 죽지 않고 이유를 말한다."""
    import ledger_invariants

    def boom():
        raise RuntimeError("db locked")

    monkeypatch.setattr(ledger_invariants, "run", boom)
    out = op.ledger_checks()
    assert out and out[0]["ok"] is False and "RuntimeError" in out[0]["detail"]


# ─── 계약표에서 만든 행 (2026-11-12) ──────────────────
#
# 팩터·universe·원/달러·종목 일봉은 감시 대상이 아니었다. 문턱은 series_cache
# 계약표 한 곳에 있고, 여기 행은 그 표에서 만들어진다.


def _item(name):
    return next(i for i in op.FRESHNESS if i["name"] == name)


def _cache(roots):
    d = roots["shareable"] / "cache"
    d.mkdir(parents=True, exist_ok=True)
    return d


def test_the_probe_thresholds_match_the_contract_table():
    import series_cache as sc

    pairs = {"KOSPI 지수 캐시": "index_kospi", "VKOSPI 지수 캐시": "index_vkospi",
             "외국인 순매수 이력": "flow", "VIX 이력": "vix"}
    for name, dataset in pairs.items():
        assert _item(name)["max_lag"] == sc.CONTRACTS[dataset]["probe_max_lag"], name
        assert _item(name)["glob"] == f"cache/{sc.CONTRACTS[dataset]['subdir']}/" \
                                      f"{sc.CONTRACTS[dataset]['glob']}", name
    for row in sc.probe_items():
        assert _item(row["name"]) == row            # 계약표의 행이 그대로 올라와 있다


def test_factors_universe_fx_and_ohlcv_are_now_registered():
    names = {i["name"] for i in op.FRESHNESS}
    assert {"팩터 스냅샷 KOSPI", "팩터 스냅샷 KOSDAQ", "universe KOSPI200",
            "원/달러 이력", "종목 일봉 커버리지(KOSPI200)"} <= names


def test_a_contract_row_reads_the_last_observation_not_the_file_name(tmp_path):
    roots = _roots(tmp_path)
    fx = _cache(roots) / "fx"
    fx.mkdir()
    (fx / "usdkrw_20261008.json").write_text(json.dumps(
        {"as_of": "20261008", "series": {"date": ["20260916", "20260917"],
                                         "close": [1380.0, 1381.0]}}), encoding="utf-8")
    assert op.last_of(_item("원/달러 이력"), roots) == "20260917"

    factors = _cache(roots) / "factors"
    factors.mkdir()
    (factors / "factor_snapshot_KOSPI_20261007.json").write_text(json.dumps(
        {"market": "KOSPI", "as_of": "20261007", "fundamentals": {}, "market_caps": {}}),
        encoding="utf-8")
    got = op.judge_freshness(_item("팩터 스냅샷 KOSPI"),
                             op.last_of(_item("팩터 스냅샷 KOSPI"), roots), NOW)
    assert got["ok"] is True and got["lag"] == 1
    assert op.last_of(_item("팩터 스냅샷 KOSDAQ"), roots) is None      # 없는 것은 없다고


def test_a_frozen_factor_snapshot_is_caught():
    got = op.judge_freshness(_item("팩터 스냅샷 KOSPI"), "20260917", NOW)
    assert got["ok"] is False and got["lag"] == 15


def test_coverage_is_judged_by_the_last_bar_and_the_minimum_share():
    item = _item("종목 일봉 커버리지(KOSPI200)")
    ok = op.judge_coverage(item, {"universe": 200, "fresh": 190, "stale": 6, "missing": 4,
                                  "undated": 0, "coverage": 0.95, "newest": "20261005",
                                  "examples": []})
    assert ok["ok"] is True and "190/200" in ok["detail"] and "낡음 6" in ok["detail"]
    bad = op.judge_coverage(item, {"universe": 200, "fresh": 120, "stale": 80, "missing": 0,
                                   "undated": 0, "coverage": 0.6, "newest": "20261005",
                                   "examples": ["005930(20260917)"]})
    assert bad["ok"] is False and "< 90%" in bad["detail"] and "005930(20260917)" in bad["detail"]


def test_an_unreadable_universe_fails_the_coverage_row_instead_of_passing_it():
    item = _item("종목 일봉 커버리지(KOSPI200)")
    assert op.judge_coverage(item, None)["ok"] is False
    assert op.judge_coverage(item, {"universe": 0, "coverage": None})["ok"] is False


def test_the_probe_measures_coverage_from_the_cache(tmp_path):
    roots = _roots(tmp_path)
    cache = _cache(roots)
    (cache / "universe_KOSPI200_20261008.json").write_text(json.dumps(
        [["000001", "에이"], ["000002", "비"]]), encoding="utf-8")
    (cache / "ohlcv").mkdir()
    # 파일명(요청일)은 둘 다 오늘인데 한 종목은 봉이 3주 전에 멈췄다.
    (cache / "ohlcv" / "000001_20261008.json").write_text(json.dumps(
        {"date": ["20261007"], "close": [1.0]}), encoding="utf-8")
    (cache / "ohlcv" / "000002_20261008.json").write_text(json.dumps(
        {"date": ["20260917"], "close": [1.0]}), encoding="utf-8")
    cur = op.probe(**_fake_probe_kw(roots))
    row = next(c for c in cur["checks"] if c["name"] == "종목 일봉 커버리지(KOSPI200)")
    assert row["ok"] is False and "1/2종목(50%)" in row["detail"]
    assert "000002(20260917)" in row["detail"]


def test_a_short_file_shadowing_a_long_history_fails_even_with_a_fresh_end(tmp_path):
    """2026-09-09~: 3개월 원/달러 파일이 502일 이력을 가렸다 — 끝은 늘 최신이었다."""
    roots = _roots(tmp_path)
    fx = _cache(roots) / "fx"
    fx.mkdir()
    long_days = [f"2025{1 + i // 28:02d}{1 + i % 28:02d}" for i in range(300)]
    (fx / "usdkrw_20260901.json").write_text(json.dumps(
        {"series": {"date": long_days, "close": [1300.0] * 300}}), encoding="utf-8")
    (fx / "usdkrw_20261007.json").write_text(json.dumps(
        {"series": {"date": ["20261006", "20261007"], "close": [1380.0, 1381.0]}}),
        encoding="utf-8")
    item = _item("원/달러 이력")
    shadow = op.shadow_of(item, roots)
    assert shadow == {"latest": "usdkrw_20261007.json", "latest_rows": 2,
                      "longest": "usdkrw_20260901.json", "longest_rows": 300}
    got = op.apply_shadow(op.judge_freshness(item, op.last_of(item, roots), NOW), shadow)
    assert got["ok"] is False and "이력 가려짐" in got["detail"] and "300행" in got["detail"]


def test_a_growing_history_is_not_reported_as_shadowed(tmp_path):
    roots = _roots(tmp_path)
    d = _cache(roots) / "indices"
    d.mkdir()
    days = [f"2025{1 + i // 28:02d}{1 + i % 28:02d}" for i in range(50)]
    for n, name in ((49, "20261006"), (50, "20261007")):
        (d / f"market_index_KOSPI_{name}.json").write_text(json.dumps(
            {"series": {"date": days[:n], "close": [1.0] * n}}), encoding="utf-8")
    assert op.shadow_of(op.FRESHNESS[0], roots) is None
    check = {"name": "x", "ok": True, "detail": "d"}
    assert op.apply_shadow(check, None) is check


def test_a_broken_contract_table_would_be_a_failing_row_not_a_missing_one():
    item = {"name": "신선도 계약표", "kind": "broken", "root": "shareable", "max_lag": 0,
            "detail": "series_cache 로드 실패 — SyntaxError"}
    got = op.judge_freshness(item, None, NOW)
    assert got["ok"] is False and "로드 실패" in got["detail"]


def test_a_stale_backup_is_reported_by_the_probe_not_by_refusing_to_start(monkeypatch):
    """백업 신선도는 기동 조건에서 내려왔다 — 그래서 감시가 말해야 한다."""
    import private_write_readiness as readiness

    monkeypatch.setattr(readiness, "backup_freshness_status", lambda: {
        "ok": False, "age_hours": 51.2, "detail": "검증된 백업이 24시간보다 오래됐습니다."})
    out = op.backup_checks()
    assert out[0]["ok"] is False and "51.2시간" in out[0]["detail"]

    monkeypatch.setattr(readiness, "backup_freshness_status", lambda: {
        "ok": True, "age_hours": 1.6, "detail": "검증된 백업이 24시간 안에 있습니다."})
    assert op.backup_checks()[0]["ok"] is True


def test_the_backup_check_never_raises(monkeypatch):
    import private_write_readiness as readiness

    def boom():
        raise OSError("backup root unreadable")

    monkeypatch.setattr(readiness, "backup_freshness_status", boom)
    out = op.backup_checks()
    assert out[0]["ok"] is False and "OSError" in out[0]["detail"]
