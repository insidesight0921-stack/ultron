#!/usr/bin/env python3
"""(호환) `PrivateWriteCutoverError` 이름만 남긴 얇은 모듈.

cutover dry-run 도구 본체는 2026-11-12에 `archive/private_write_migration/`으로 보관했다
(전환은 2026-08-26~27에 끝났고, 런타임이 기동 때마다 dry-run을 다시 돌리던 것도 없앴다).

`telegram_bot._start_private_write_runtime`이 이 예외를 잡는 목록에 넣고 있어 이름만
유지한다. **런타임은 더 이상 이 예외를 내지 않는다** — 잠금 사유는
`PrivateWriteRuntimeError`·`PrivateWriteReadinessError` 둘뿐이다. telegram_bot.py에서
import와 except 항목을 지우면 이 파일도 지울 수 있다.
"""
from __future__ import annotations


class PrivateWriteCutoverError(RuntimeError):
    def __init__(self, failed_codes: tuple[str, ...]) -> None:
        super().__init__("Private write cutover dry-run failed: " + ", ".join(failed_codes))
        self.failed_codes = failed_codes
