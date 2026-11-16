"""test_state_isolation.py — 테스트가 봇의 운영 상태 파일을 건드리지 못하게 한다.

**2026-11-12.** `handle_text`를 부르는 테스트가 `MODE_LOG_FILE`을 그대로 둬 운영
`mode_decisions.jsonl`에 실행마다 6줄씩 쌓였다(발견 시 144행 전부가 테스트 행).
conftest가 봇의 상태 파일 경로를 전부 임시 경로로 돌리는데, **새 상태 파일이 생길
때 목록에 넣는 것을 잊으면** 같은 일이 다시 난다. 그래서 목록 자체를 시험한다.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test-token")
os.environ.setdefault("ALLOWED_TELEGRAM_USER_ID", "1")

import conftest  # noqa: E402
import telegram_bot as tb  # noqa: E402
from storage_paths import PATHS  # noqa: E402

SOURCE = (Path(__file__).resolve().parents[1] / "scripts" / "telegram_bot.py")


def test_every_telegram_state_file_is_isolated():
    """모듈 상수 중 Private state를 가리키는 파일 경로는 전부 격리 목록에 있어야 한다."""
    names = re.findall(
        r"^(_?[A-Z][A-Z0-9_]*(?:_FILE|_PATH))\s*=", SOURCE.read_text(encoding="utf-8"),
        flags=re.M)
    assert names, "상태 파일 상수를 하나도 찾지 못했다 — 정규식을 확인할 것"
    missing = sorted(set(names) - set(conftest._TELEGRAM_STATE_FILES))
    assert not missing, f"conftest._TELEGRAM_STATE_FILES에 없는 상태 파일: {missing}"


def test_state_files_point_away_from_the_operational_directory():
    for name in conftest._TELEGRAM_STATE_FILES:
        path = Path(getattr(tb, name))
        assert PATHS.private_state_dir not in path.parents, name
