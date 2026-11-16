"""service_ports.py — 이 프로젝트의 상시 서비스 포트 (한 곳에서 정한다)

모두 127.0.0.1에만 바인딩한다. 포트는 **8090번대에 모아 둔다**:

    8090  Shareable Data API   (data_api.py)
    8091  Private Data API     (private_data_api.py)
    8092  Paper UI             (paper_ui.py)

**Paper UI는 2026-11-16에 8080 → 8092로 옮겼다.** 8080은 팀 프로젝트(Spring 등)의
기본 포트라 계속 겹쳤다(2026-10에는 Docker 컨테이너가 같은 포트를 잡아 ops_probe가
"리스너 2개 겹침"을 반복 보고했다). 예전에는 포트 번호가 paper_ui·system_info·
ops_probe·rebalance_exec·telegram_bot·private_data_api 여섯 군데에 따로 적혀 있었다 —
바꿀 때 하나라도 빠지면 링크·감시·예약 포트 검사가 조용히 어긋난다. 여기서 읽는다.

`scripts/agent_services.sh`(launchd plist 생성)는 셸이라 이 모듈을 못 읽는다. 그쪽 값은
`tests/test_service_ports.py`가 이 모듈과 같은지 검사한다.
"""
from __future__ import annotations

SHAREABLE_API_PORT = 8090
PRIVATE_API_PORT = 8091
PAPER_UI_PORT = 8092

# 사용자가 브라우저로 여는 주소. 텔레그램 메시지의 링크와 접속 안내에 쓴다.
PAPER_UI_URL = f"http://localhost:{PAPER_UI_PORT}"
