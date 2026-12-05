# KRX 영문 혼합 종목코드 지원 + universe 수집 날짜 보정 (2026-12-05)

브랜치: `fix/krx-alnum-ticker` (기준 `review/2026-11-hardening` d33fdb0) · 커밋 안 함

## 1. 증상
- ops-probe: universe(KOSPI200/KOSDAQ150)·팩터 스냅샷·외국인 순매수가 11/20 이후 갱신 안 됨.
- weekly-kium-scan 종료코드 1, paper-monthly-report -9.
- 수동 복구 후에도 KOSPI200이 KRX 원본 201개 → 울트론 저장 199개.

## 2. 원인 추적 (순서대로)
1. **KRX 로그인** — pykrx 1.2.6부터 `KRX_ID`/`KRX_PW` 필요. `.env`에 있고 collector `main()`·`weekly_kium_scan.py`가 읽는다. 수동 실행으로 지수·팩터·순매수 12/4까지 복구(이번 수정 전에 완료).
2. **주말 날짜(문제 A)** — `collect_all_public()`이 universe를 `as_of=today`로 조회. 토요일(20261205)엔 `get_index_portfolio_deposit_file`이 빈 값 → "유효한 universe 종목이 없습니다"로 실패. 팩터는 이미 하루씩 거슬러 올라가는 루프가 있어 직전 거래일을 썼다 → 두 수집의 날짜 규칙이 달랐던 것이 원인.
3. **영문 혼합 코드(문제 B)** — 빠진 3종목: `0126Z0` 삼성에피스홀딩스, `0220W0` 한화머시너리앤서비스홀딩스(1028), `0009K0` 에임드바이오(2203). `shareable_store._TICKER_RE = ^[0-9]{6}$`가 수집 단계에서 조용히 걸러냈다(`fetch_universe_data`가 `ValueError`를 `continue`).

## 3. 결정과 근거
| 결정 | 근거 |
|---|---|
| 코드 규칙 `^[0-9][0-9A-Z]{5}$` 하나로 통일 | 실제 영문 코드 3개 모두 숫자로 시작. 소문자는 거부(정규화는 입력 경계 몫 — paper_ui는 이미 `.upper()` 후 검사) |
| **공용 모듈 `scripts/krx_ticker.py` 신설**(복사본 각각 수정 대신) | 같은 검사가 정규식 2곳 + `len==6 and isdigit()` 11곳 + paper_ui의 다른 정규식(`[0-9A-Z]{6}`)까지 **3가지 규칙으로 흩어져 있었다** — 이번 버그 자체가 규칙 불일치(paper_ui는 영문 허용, 나머지는 거부)에서 생겼다. Private 모듈은 `shareable_store`를 import하지 않는 경계가 있어, 양쪽이 이미 공유하는 `storage_paths`처럼 **의존성 없는 작은 모듈**로 뒀다 |
| universe 날짜: 팩터 루프를 `recent_date_candidates()`로 뽑아 **둘이 같이 쓴다** | 요청대로 새 로직을 만들지 않고 기존 팩터 규칙을 재사용. 팩터 동작은 동일(같은 후보 순서·같은 0~31 검증) |
| 빈 응답만 이전 날짜로, 오류는 그대로 올림(`EmptyUniverseError`) | 팩터도 빈 응답만 건너뛰고 수집 예외는 올린다. 시간 초과를 휴장일로 착각해 며칠 전 구성종목을 저장하면 안 됨. `MarketCollectionError`의 하위 클래스라 기존 `except`는 그대로 |
| 요약의 universe `as_of`를 실제 저장 날짜로 | 기존엔 `today`를 적어 파일명(실제 날짜)과 달라질 수 있었다 |
| `signal_bot` `is_etf` 판별도 수정 | 표의 code가 KRX 코드면 KRX 경로, 아니면 yfinance 티커(SPY·^VIX·GC=F 등). 영문 혼합 KRX ETF 코드가 yfinance로 잘못 가는 것을 막는다. yfinance 티커는 숫자로 시작하지 않아 새 규칙과 겹치지 않음 |
| `invest_bot` 판별 수정 | 텔레그램에서 `0126Z0`을 입력하면 이름 검색으로 빠져 못 찾았다 |

## 4. 바꾼 파일
- 신규 `scripts/krx_ticker.py` — `TICKER_PATTERN`, `TICKER_RE`, `TICKER_FORMAT_HINT`, `is_krx_ticker()`
- `scripts/shareable_store.py` — `_TICKER_RE`, `_OHLCV_RE`(파일명 앞부분), 에러 메시지
- `scripts/private_paper_write_contract.py` — 복사본 정규식 → 공용, 메시지, 안 쓰게 된 `import re` 제거
- `scripts/watchlist_store.py`, `private_read_store.py`(3곳), `private_data_api_client.py`(5곳), `private_watchlist_write_store.py`, `private_watchlist_write_consumer.py` — `len==6 and isdigit()` → `is_krx_ticker()`
- `scripts/paper_ui.py` — `[0-9A-Z]{6}` → 공용 규칙(첫 자리 숫자 강제가 추가됨: `A12345` 이제 거부)
- `scripts/invest_bot.py`(2곳), `scripts/signal_bot.py`(1곳)
- `scripts/market_data_collector.py` — `recent_date_candidates()`, `EmptyUniverseError`, `collect_latest_universe()`; `collect_universe()`는 반환형 그대로(list) 감싸기만
- `tests/test_shareable_store.py` — 영문 코드 통과/거부, universe·OHLCV 캐시 통과
- `tests/test_market_data_collector.py` — 주말→금요일 보정, 날짜 규칙 공유, lookback 소진, 오류 비은폐, 요약 as_of. 기존 3개 테스트의 monkeypatch 대상을 `collect_universe` → `collect_latest_universe`로 변경(호출 경로가 바뀌어서)

영향 없음 확인: `corp_code_loader.py`(zfill만), `paper_ui_static/*.js·html`(클라이언트 검증 없음 — 서버가 검증).

## 5. 테스트 결과
실행 환경: **Mac의 `.venv`가 아니라** Cowork 리눅스 VM의 Python 3.12 + `requirements.txt` 새 설치.
- 수정 전: 6 failed / 3760 passed / 1 skipped
- 수정 후: 6 failed / 3778 passed / 1 skipped (신규 18개 통과, 실패 6개는 수정 전과 같은 목록)
- ruff(변경 파일): All checks passed
- 수정 전부터 실패한 6개(이번 수정과 무관, 원인 미확인):
  - `test_audit_shareable_mcp::test_codex_config_audit_accepts_exact_six_tool_boundary` — VM 경로라 Codex 설정 drift로 보임
  - `test_kium_bot::test_weight_high_vkospi_reduces_equity`, `test_weight_clamping`, `test_paper_ui::test_kium_scan_high_vkospi_reduces_equity`
  - `test_market_data_collector::test_the_scheduled_entry_point_collects_every_dataset_end_to_end` — 토요일이라 지수 `last == today` 단언에서 실패(universe 단언까지 못 감)
  - `test_private_schedule_write_store::test_schema_ddl_runs_once_per_database_file_not_per_connection`

**실행 못 함**
- 실데이터 검증(KOSPI200 201 / KOSDAQ150 150): VM 네트워크가 `data.krx.co.kr`를 막음(403 allow list). 이 실패로 "오류는 휴장일로 착각하지 않는다"(1회만 시도)는 실환경에서도 확인됨.
- `agent_services.sh restart/status`: macOS launchd라 VM에서 불가.

### Mac 실환경 결과 (2026-12-05 17:3x, 사용자 실행)
- 실데이터: `KOSPI200 201 ['0126Z0','0220W0']` / `KOSDAQ150 150 ['0009K0']` / `KOSPI200+KOSDAQ150 351` — 기대값과 일치. 20261204 universe 캐시도 이 실행으로 갱신됨.
- `get_market_ticker_name`이 영문 코드 3종목 이름을 정상 반환(삼성에피스홀딩스·한화머시너리앤서비스홀딩스·에임드바이오).
- Mac `.venv` pytest: **4 failed / 3781 passed**. 리눅스에서 실패하던 Codex MCP 설정·스케줄 DB 스키마 2개는 Mac에선 통과 → 실행 환경 차이였다. 남은 4개(kium VKOSPI 밴드 3개 + 토요일 end-to-end)는 수정 전부터 있던 실패.
- `agent_services.sh restart` → `status`: 상주 서비스 5개 실행 중, 예약 작업 8개 로드됨.

## 6. 남은 과제
- [x] Mac에서 실데이터 검증 — 201 / 150 / 351, 영문 3종목 포함
- [x] Mac `.venv` 전체 테스트 — 4 failed(기존) / 3781 passed
- [x] `agent_services.sh restart` → `status` 정상
- [x] `get_market_ticker_name` 영문 코드 이름 정상
- [x] kium VKOSPI 밴드 테스트 3개 — 원인: 테스트가 **운영 승인 원장**(`data/private/state/vkospi_thresholds.json`, 11/30 승인 상단 62.8)을 읽음. `VKOSPI_HIGH+1`=61.6이 'mid'. 테스트에서 원장 경로를 tmp로 격리해 해결(운영 코드 무변경)
- [x] end-to-end 수집 테스트 주말 실패 — 원인: VKOSPI는 영업일만 남아 토요일엔 last=금요일(stale 0, 정상 동작). 단언을 `last <= today and stale 0` + KOSPI는 today로 수정
- [ ] pykrx를 collector 밖에서 직접 부르면 `로그인 ID`가 stdout에 찍힌다(collector는 `quiet_output`으로 막음)
- [ ] `status`에서 paper 줄이 `PID - / - / 7067`로 깨져 표시 — 표시 문제로 보임(미확인)
- [ ] `kium_bot.fetch_universe()`는 여전히 `today`로 직접 조회한다 — Data API universe의 `as_of != today`면 새로 조회. 주말 수동 스캔 시 빈 응답 가능(미확인, 이번 범위 밖)
- [ ] 12/5 17:12 launchd collector 실패(KRX 시간 초과 + KeyError) vs 수동 성공 차이
- [ ] paper-monthly-report 12/1 -9(SIGKILL) 원인
- [ ] 12/7(월) 09:00 weekly-kium-scan, 16:20 정기 수집 정상 여부

## 7. push 중 발견 (pre-push 훅)
- `git push`가 pre-push 훅(`githooks/pre-push`: pytest + ruff)에서 위 4개 기존 실패로 막힘 → `--no-verify` 대신 테스트를 고치는 쪽을 선택.
- 배운 점: **테스트가 운영 데이터를 읽으면 운영에서 값이 승인되는 날 테스트가 깨진다.** kium 테스트는 11/30 임계값 승인 직후부터 실패했다. 모듈 상수를 기대값으로 쓰는 테스트는 그 상수를 덮어쓰는 외부 입력(원장·설정 파일)을 함께 격리해야 한다.
- 수정 후(리눅스 VM): 2 failed / 3782 passed — 남은 2개는 Mac에서 통과하는 환경 차이(Codex MCP 설정, 스케줄 DB 스키마).
