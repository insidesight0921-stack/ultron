"""launchd 서비스 구성의 핵심 안전 경계를 정적으로 검증한다."""
from pathlib import Path


SCRIPT = (Path(__file__).resolve().parents[1] / "scripts" / "agent_services.sh").read_text(
encoding="utf-8"
)


def test_data_api_is_loopback_only_launchd_service():
    assert 'LABEL_DATA_API="com.hyunjun.ai-agent.data-api"' in SCRIPT
    assert "<string>${SCRIPTS}/data_api.py</string>" in SCRIPT
    assert "<string>127.0.0.1</string>" in SCRIPT
    assert "<string>8090</string>" in SCRIPT


def test_private_data_api_is_distinct_authenticated_launchd_service():
    assert 'LABEL_PRIVATE_DATA_API="com.hyunjun.ai-agent.private-data-api"' in SCRIPT
    begin = SCRIPT.index("write_plist_private_data_api()")
    end = SCRIPT.index("write_plist_watch()", begin)
    plist = SCRIPT[begin:end]
    assert "<string>${SCRIPTS}/private_data_api.py</string>" in plist
    assert "<string>127.0.0.1</string>" in plist
    assert "<string>8091</string>" in plist
    assert "AI_AGENT_PRIVATE_API_TOKEN" not in plist
    assert "TELEGRAM_BOT_TOKEN" not in plist
    assert "AI_AGENT_PRIVATE_WRITE_BUNDLE_PATH" not in plist


def test_consumers_enable_api_first_with_local_fallback():
    telegram = SCRIPT[SCRIPT.index("write_plist_telegram()") : SCRIPT.index("write_plist_paper()")]
    paper = SCRIPT[SCRIPT.index("write_plist_paper()") : SCRIPT.index("write_plist_weekly()")]
    watch = SCRIPT[SCRIPT.index("write_plist_watch()") : SCRIPT.index("write_plist_telegram()")]
    assert "<key>AI_AGENT_DATA_API_ENABLED</key>" in telegram
    assert "<key>AI_AGENT_PRIVATE_API_ENABLED</key>" in telegram
    assert "<key>AI_AGENT_DATA_API_ENABLED</key>" in paper
    assert "<key>AI_AGENT_PRIVATE_API_ENABLED</key>" in paper
    assert "AI_AGENT_PRIVATE_API_TOKEN" not in paper
    assert "AI_AGENT_PRIVATE_WRITE_BUNDLE_PATH" not in telegram
    assert "<key>AI_AGENT_DATA_API_ENABLED</key>" not in watch
    assert "소비자는 기존 로컬 DB로 fallback" in SCRIPT


def test_data_api_is_loaded_before_consumers():
    start = SCRIPT.index("cmd_start()")
    body = SCRIPT[start:SCRIPT.index("cmd_stop()", start)]
    api_load = body.index('launchctl load "$PLIST_DATA_API"')
    private_api_load = body.index('launchctl load "$PLIST_PRIVATE_DATA_API"')
    watch_load = body.index('launchctl load "$PLIST_WATCH"')
    telegram_load = body.index('launchctl load "$PLIST_TG"')
    paper_load = body.index('launchctl load "$PLIST_PAPER"')
    assert api_load < private_api_load < watch_load < telegram_load < paper_load


def test_private_api_has_dedicated_install_and_readiness():
    assert "cmd_install_private_data_api()" in SCRIPT
    assert '"http://127.0.0.1:8091/health"' in SCRIPT
    assert "install-private-data-api) cmd_install_private_data_api" in SCRIPT


def test_telegram_has_dedicated_private_api_restart():
    assert "cmd_restart_telegram()" in SCRIPT
    assert "restart-telegram) cmd_restart_telegram" in SCRIPT


def test_market_data_collector_is_scheduled_and_managed():
    assert 'LABEL_MARKET_COLLECTOR="com.hyunjun.ai-agent.market-data-collector"' in SCRIPT
    assert "<string>${SCRIPTS}/market_data_collector.py</string>" in SCRIPT
    assert "<string>--dataset</string>" in SCRIPT
    assert "<integer>16</integer>" in SCRIPT
    assert "<integer>20</integer>" in SCRIPT
    assert 'launchctl load "$PLIST_MARKET_COLLECTOR"' in SCRIPT


def test_ops_probe_runs_every_15_minutes_and_is_managed():
    """운영 감시(2026-10-08): 15분 간격, 설치·시작·중지·상태·제거 전부에 들어간다."""
    assert 'LABEL_OPS_PROBE="com.hyunjun.ai-agent.ops-probe"' in SCRIPT
    assert "<string>${SCRIPTS}/ops_probe.py</string>" in SCRIPT
    assert "<key>StartInterval</key>\n    <integer>900</integer>" in SCRIPT
    assert 'launchctl load "$PLIST_OPS_PROBE"' in SCRIPT
    assert 'launchctl unload "$PLIST_OPS_PROBE"' in SCRIPT
    assert '[ -f "$PLIST_OPS_PROBE" ] && LABELS+=("$LABEL_OPS_PROBE")' in SCRIPT
    assert "install-ops-probe) cmd_install_ops_probe ;;" in SCRIPT
    # lsof는 /usr/sbin에 있다 — PATH에 없으면 포트 검사가 조용히 빠진다
    probe_plist = SCRIPT[SCRIPT.index("write_plist_ops_probe()"):SCRIPT.index("write_plist_paper_monthly()")]
    assert "/usr/sbin" in probe_plist


# ─── 화면에 찍는 말이 실제 동작과 같아야 한다 (2026-11-12) ────────────


def test_private_api_wait_failure_does_not_claim_consumers_are_skipped():
    """예전 문구는 "Private 소비자는 시작하지 않음"이었는데 실제로는 시작했다."""
    printed = [line for line in SCRIPT.splitlines() if line.lstrip().startswith("echo ")]
    assert not any("소비자는 시작하지 않음" in line for line in printed)
    start = SCRIPT.index("cmd_start()")
    body = SCRIPT[start:SCRIPT.index("cmd_stop()", start)]
    failed = body.index("if ! wait_for_private_data_api; then")
    said = body.index("Telegram·Paper는 그대로 시작합니다")
    telegram_load = body.index('launchctl load "$PLIST_TG"')
    paper_load = body.index('launchctl load "$PLIST_PAPER"')
    # 말한 대로 한다: 실패를 알린 뒤에도 소비자를 올린다
    assert failed < said < telegram_load < paper_load
    assert "wait_for_private_data_api || true" not in SCRIPT


def test_private_api_wait_covers_a_cold_start():
    """5초(50회)는 재부팅 직후 기동보다 짧아 멀쩡한 서비스에 실패를 찍었다."""
    assert "PRIVATE_API_WAIT_ATTEMPTS=300" in SCRIPT
    begin = SCRIPT.index("wait_for_private_data_api() {")
    block = SCRIPT[begin:SCRIPT.index("\n}\n", begin)]
    assert "attempt <= PRIVATE_API_WAIT_ATTEMPTS" in block
    assert "sleep 0.1" in block


def test_status_does_not_advertise_an_unreachable_tailscale_url():
    """모든 서비스가 127.0.0.1 바인딩이라 Tailscale IP URL은 열리지 않는다."""
    assert "http://${TS_IP}" not in SCRIPT
    assert "tailscale ip" not in SCRIPT
    for plist in ("write_plist_paper()", "write_plist_private_data_api()"):
        begin = SCRIPT.index(plist)
        block = SCRIPT[begin:SCRIPT.index("\nEOF", begin)]
        assert "<string>127.0.0.1</string>" in block


def test_wiki_index_runs_daily_and_is_managed():
    """wiki 인덱싱(2026-12-17): 성과·직접 작성 노트가 RAG에서 빠지지 않게 매일 증분 인덱싱."""
    assert 'LABEL_WIKI_INDEX="com.hyunjun.ai-agent.wiki-index"' in SCRIPT
    plist = SCRIPT[SCRIPT.index("write_plist_wiki_index()") : SCRIPT.index("write_plist_paper_monthly()")]
    assert '"${SCRIPTS}/index_wiki.py"' in plist
    assert '"${SCRIPTS}/build_vault_index.py"' in plist
    # index.md는 이미 있을 때만 갱신 (병합 전 main에 새 파일을 만들지 않음)
    assert 'if [ -f "${VAULT}/index.md" ]' in plist
    # 인덱싱 실패 코드가 status에 드러나야 한다 (heredoc 안에서 이스케이프)
    assert "rc=\\$?" in plist and "exit \\$rc" in plist
    # XML 특수문자(& <)를 셸 명령에 쓰지 않는다
    cmd = plist[plist.index("<string>-c</string>") : plist.index("</array>")]
    assert "&&" not in cmd and "<string>\"" in cmd
    assert "<key>Hour</key>\n        <integer>17</integer>" in plist
    for snippet in ('write_plist_wiki_index\n', 'launchctl load "$PLIST_WIKI_INDEX"',
                    'launchctl unload "$PLIST_WIKI_INDEX"', 'LABELS+=("$LABEL_WIKI_INDEX")'):
        assert snippet in SCRIPT, snippet
    assert '"$PLIST_WIKI_INDEX"' in _uninstall_rm_line()


def test_exit_policy_report_runs_monthly_and_is_managed():
    """청산 정책 비교(2026-12-17): 매월 1일 판정만. 규칙 변경은 사람 승인."""
    assert 'LABEL_EXIT_POLICY="com.hyunjun.ai-agent.exit-policy-report"' in SCRIPT
    plist = SCRIPT[SCRIPT.index("write_plist_exit_policy()") : SCRIPT.index("write_plist_paper_monthly()")]
    assert "<string>${SCRIPTS}/exit_policy_compare.py</string>" in plist
    assert "<string>--report</string>" in plist and "<string>--notify</string>" in plist
    assert "<key>Day</key>\n        <integer>1</integer>" in plist
    assert "<key>Minute</key>\n        <integer>20</integer>" in plist
    for snippet in ('write_plist_exit_policy\n', 'launchctl load "$PLIST_EXIT_POLICY"',
                    'launchctl unload "$PLIST_EXIT_POLICY"', 'LABELS+=("$LABEL_EXIT_POLICY")'):
        assert snippet in SCRIPT, snippet
    assert '"$PLIST_EXIT_POLICY"' in _uninstall_rm_line()


def _uninstall_rm_line() -> str:
    body = SCRIPT[SCRIPT.index("cmd_uninstall()") : SCRIPT.index("cmd_help()")]
    return next(line for line in body.splitlines() if line.strip().startswith('rm -f "$PLIST_DATA_API"'))
