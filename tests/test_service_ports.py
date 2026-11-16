"""서비스 포트는 한 곳(`service_ports`)에서 정한다 — 흩어진 사본이 어긋나지 않게.

**2026-11-16.** Paper UI를 8080 → 8092로 옮겼다(팀 프로젝트 기본 포트와 계속 겹쳤다).
포트 번호가 여섯 군데에 따로 적혀 있어, 하나라도 빠지면 텔레그램 링크·운영 감시·
예약 포트 검사가 조용히 옛 포트를 가리킨다.
"""
from __future__ import annotations

import re
from pathlib import Path

import service_ports as sp

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def test_the_ports_are_distinct_and_off_8080():
    ports = {sp.SHAREABLE_API_PORT, sp.PRIVATE_API_PORT, sp.PAPER_UI_PORT}
    assert len(ports) == 3 and 8080 not in ports


def test_the_launchd_plist_template_uses_the_same_paper_port():
    """`agent_services.sh`는 셸이라 모듈을 못 읽는다 — 값을 대조한다."""
    sh = (SCRIPTS / "agent_services.sh").read_text(encoding="utf-8")
    ports = re.findall(r"<string>--port</string>\s*<string>(\d+)</string>", sh)
    assert str(sp.PAPER_UI_PORT) in ports
    assert str(sp.SHAREABLE_API_PORT) in sh and str(sp.PRIVATE_API_PORT) in sh


def _python_values_with_8080(path: Path) -> list[int]:
    """파이썬 파일에서 8080이 **값**으로 쓰인 줄 — 숫자 상수, 또는 `:8080`이 든 문자열.

    독스트링·주석은 사연을 적는 곳이라 세지 않는다.
    """
    import ast

    tree = ast.parse(path.read_text(encoding="utf-8"))
    docstrings = {
        id(node.body[0].value) for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        and node.body and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
    }
    lines = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or id(node) in docstrings:
            continue
        if node.value == 8080 or (isinstance(node.value, str) and re.search(r":8080(?!\d)", node.value)):
            lines.append(node.lineno)
    return lines


def test_no_script_hardcodes_the_old_paper_port_as_a_value():
    """옛 포트는 사연을 적은 주석·문서에만 남는다. 코드 값으로는 없어야 한다."""
    offenders = []
    for path in sorted(SCRIPTS.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix == ".py":
            offenders += [f"{path.name}:{n}" for n in _python_values_with_8080(path)]
        elif path.suffix in {".sh", ".js", ".html"}:
            for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                code = line.split("#", 1)[0] if path.suffix == ".sh" else line
                if re.search(r"(?<!\d)8080(?!\d)", code) and "옛 포트" not in line:
                    offenders.append(f"{path.name}:{i}")
    assert not offenders, offenders


def test_every_consumer_reads_the_paper_port_from_one_place():
    import ops_probe
    import private_data_api
    import rebalance_exec
    import system_info

    assert {s["port"] for s in ops_probe.SERVICES} == {
        sp.PAPER_UI_PORT, sp.SHAREABLE_API_PORT, sp.PRIVATE_API_PORT}
    assert system_info.PAPER_PORT == sp.PAPER_UI_PORT
    assert sp.PAPER_UI_PORT in private_data_api.RESERVED_SERVICE_PORTS
    assert rebalance_exec.KIUM.footer.startswith(f"📊 {sp.PAPER_UI_URL}")
