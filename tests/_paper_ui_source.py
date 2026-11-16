"""Paper UI 소스 전체를 한 문자열로 — 배선 테스트(소스 검사)용 공용 헬퍼.

2026-11-12에 화면이 파이썬 문자열 `HTML_PAGE`에서 `scripts/paper_ui_static/`의 세 파일
(index.html · app.css · app.js)로 나왔다. 그 전까지 배선 테스트들은 `paper_ui.py` 한
파일만 읽어 서버 코드와 화면 문구를 함께 검사했다. 파일이 갈렸다고 테스트마다 경로를
따로 적으면 다음에 파일이 또 갈릴 때 조용히 빈 문자열을 검사하게 된다 — 여기 한 곳에
모은다.

서버 코드가 먼저 온다. `ui[ui.index('@app.get(...)'):]`처럼 서버 쪽을 잘라 보는
테스트가 화면 텍스트에 먼저 걸리지 않게 하기 위해서다.
"""
from __future__ import annotations

from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
STATIC_FILES = ("index.html", "app.css", "app.js")


def ui_source() -> str:
    """`paper_ui.py` + 화면 세 파일. 하나라도 없으면 그대로 실패한다(빈 값으로 넘기지 않는다)."""
    parts = [(SCRIPTS / "paper_ui.py").read_text(encoding="utf-8")]
    parts += [(SCRIPTS / "paper_ui_static" / name).read_text(encoding="utf-8")
              for name in STATIC_FILES]
    return "\n".join(parts)
