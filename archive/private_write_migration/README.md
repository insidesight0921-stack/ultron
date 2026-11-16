# Private write 마이그레이션 도구 보관소

Private API 쓰기 전환(직접 SQLite 쓰기 → 8091 Private Data API 단일 writer)에 쓰던
**일회성 도구**를 보관한다. 전환은 끝났고(watchlist·일정 2026-08-26, Paper v3 bundle
2026-08-27), 2026-11-12에 런타임이 이 도구들에 걸고 있던 마지막 의존(기동 때마다
dry-run cutover를 다시 돌려 번들 지문을 재계산하던 것)을 없앤 뒤 여기로 옮겼다.

- `pytest`는 `tests/`만 수집하고(`pyproject.toml`의 `testpaths`), `ruff`는 `archive`를
  제외한다. 여기 있는 테스트는 **돌지 않는다.**
- `scripts/`·`tests/` 아래 어떤 파일도 이 디렉터리를 import하지 않는다. 그 상태를 유지한다.
- 운영 중인 활성화 파일(`data/private/private-write-activation.json`)은 **그대로 유효하다.**
  새 런타임은 `version`, `enabled`, `schedule.enabled`, `paper.enabled`만 읽는다.
  재발급(`private_write_reissue.py`)은 더 이상 필요 없다.

## 보관 목록 (모두 2026-11-12)

| `scripts/` | 무엇이었나 |
|---|---|
| `private_write_cutover.py`, `private_schedule_write_cutover.py`, `private_paper_write_cutover.py` | 전환 순서·rollback 순서를 고정한 "dry-run cutover" 계획과 그 지문(`bundle_id`) 계산. 런타임이 기동 때마다 다시 돌렸다 |
| `private_write_candidate.py`, `private_schedule_write_candidate.py`, `private_paper_write_candidate.py` | 미설치 활성화 번들 후보(JSON)를 staging 디렉터리에 만들던 도구 |
| `private_write_reissue.py` | 백업을 새로 뜬 뒤·정책표를 고친 뒤 번들을 재발급하던 운영자 CLI (`--adopt-code-policies` 포함) |
| `private_write_rollback.py`, `private_schedule_write_rollback.py`, `private_paper_write_rollback.py` | 검증된 backup을 격리 workspace로 복제해 "API writer 중지 → legacy 직접 writer 복귀"를 리허설하던 도구 |
| `private_schedule_write_readiness.py` | 일정 notifier 소유권에 대한 자기 증명 검사(번들이 적은 값끼리 비교). cutover 도구만 썼다 |
| `legacy_runtime/private_write_readiness.py`, `legacy_runtime/private_paper_write_readiness.py`, `legacy_runtime/private_write_runtime.py` | 위 도구들이 import하던 **옛 버전**. 같은 이름의 현행 모듈이 `scripts/`에 있다(훨씬 작다) |

`tests/`에는 위 모듈의 테스트와, 옛 readiness·runtime의 테스트(`tests/legacy_runtime/`)가 있다.

`scripts/private_write_cutover.py`는 이름만 남긴 얇은 모듈이다 — `telegram_bot.py`가
`PrivateWriteCutoverError`를 import하기 때문이다(런타임은 그 예외를 더 이상 내지 않는다).

rollback 리허설 도구를 옮기면서 `scripts/paper_trade_identity.py`의
`PAPER_DIRECT_WRITER_INVENTORY`에서 `verified-backup-clone-rehearsal` 항목을 뺐다 —
그 목록은 `scripts/*.py`의 직접 writer 호출부와 정확히 일치해야 한다.

## 무엇이 없어졌나 (되살리기 전에 읽을 것)

- **고정 백업 manifest**: 번들이 특정 스냅샷의 manifest 경로를 적고 그 내용 해시가 지문에
  들어갔다. 그 스냅샷을 지우면 서비스가 뜨지 않았다. 지금은 어떤 스냅샷도 고정하지 않는다.
- **24시간 백업 신선도 기동 조건**: 경고로 내렸다
  (`private_write_readiness.backup_freshness_status()`).
- **번들 지문·자기 증명 플래그 검사**: `rollback_verified`, `telegram_direct_writes_disabled`
  같은 값은 번들이 스스로 적은 말이라 확인할 방법이 없었다. 읽지 않는다.
- **번들 속 Paper 정책표 사본 대조**: 코드의 `PAPER_TARGET_CALLER_POLICIES`가 유일한 표다.

## 되살리는 법

1. 파일을 `scripts/`·`tests/`의 원래 이름으로 되돌린다(이 디렉터리 또는 git 이력에서).
   도구들은 `legacy_runtime/`의 옛 readiness·runtime API에 의존하므로, 현행 모듈을 덮어쓰지
   말고 옛 버전을 다른 이름으로 두고 import를 고쳐 쓴다.
2. 되돌린 테스트를 먼저 돌려 어긋난 곳을 맞춘다. 보관된 테스트는 `tests/conftest.py`의
   `private_write_readiness_evidence_factory` fixture(옛 Evidence 키워드)에 의존한다.
3. 새 전환이 필요하면 이 도구를 되살리기보다 현행 활성화 파일의 `enabled` 플래그와
   `docs/PRIVATE_WRITE_CUTOVER_RUNBOOK.md`의 순서를 먼저 본다.
