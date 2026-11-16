#!/usr/bin/env python3
"""Private 쓰기 런타임: 활성화 파일 하나 + 디스크에서 확인되는 조건.

`AI_AGENT_PRIVATE_WRITE_BUNDLE_PATH`가 없으면 아무 파일도 읽지 않고 None을 돌려준다
(쓰기 미도입 환경). 있으면 **한 번** 아래만 확인한다.

  1. 활성화 파일이 Private 루트의 정해진 자리에 있고 소유자 전용인가
  2. JSON이 온전하고 `enabled`가 true인가, 일정·Paper 구획의 `enabled`가 bool인가
  3. Private API 토큰이 환경에 있는가(32자 이상, 공백 없음)
  4. 대상 DB가 소유자 전용이고 `PRAGMA quick_check`가 ok이며 전제 테이블이 있는가

2026-11-12 이전에는 여기서 "dry-run cutover"를 다시 돌려 번들 지문을 재계산했다.
그 지문에는 고정 백업 manifest의 내용 해시와 코드 상수(호출자 정책표 등)가 들어가서,
백업 스냅샷 하나를 지우거나 정책표를 고치면 번들을 재발급해야 서비스가 떴다. 번들이
스스로 적어 둔 플래그(`rollback_verified` 등)도 검사했지만 그것은 자기 증명이었다.
지금은 그 필드들을 **읽지 않는다** — 기존 파일은 그대로 실리고, 재발급은 필요 없다.

백업 신선도는 기동 조건이 아니다(`private_write_readiness.backup_freshness_status`).
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from private_data_api_client import TOKEN_ENV, PrivateDataClient, validate_client_token
from private_paper_write_consumer import PaperTradeWriteExecutor
from private_paper_write_readiness import PAPER_NON_EMPTY_TABLES, PAPER_REQUIRED_TABLES
from private_paper_write_store import PaperTradeWriteStore
from private_schedule_write_consumer import ScheduleWriteExecutor
from private_schedule_write_store import ScheduleWriteStore
from private_watchlist_write_consumer import WatchlistWriteExecutor
from private_watchlist_write_store import WatchlistWriteStore
from private_write_readiness import (
    PrivateWriteActivationPermit,
    PrivateWriteReadinessError,
    _canonical_path_text,
    issue_private_write_activation_permit,
)
from storage_paths import PATHS

BUNDLE_PATH_ENV = "AI_AGENT_PRIVATE_WRITE_BUNDLE_PATH"
BUNDLE_FILENAME = "private-write-activation.json"
# v1=관심종목, v2=+일정, v3=+Paper. 구획이 없는 버전은 그 도메인이 꺼진 것이다.
SUPPORTED_BUNDLE_VERSIONS = frozenset({1, 2, 3})
MAX_BUNDLE_BYTES = 16_384
# assistant.db에 쓰기를 켜려면 있어야 하는 테이블. 빈 파일·엉뚱한 파일을 걸러낸다.
WATCHLIST_REQUIRED_TABLES = frozenset({"watchlist"})
SCHEDULE_REQUIRED_TABLES = frozenset({"events"})


class PrivateWriteRuntimeError(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(f"Private write runtime bundle rejected: {code}")
        self.code = code


@dataclass(frozen=True)
class PrivateWriteRuntimeBundle:
    """검사를 통과한 활성화. writer·client·executor는 여기서만 만든다."""

    version: int
    _database_path: Path = field(repr=False)
    _permit: PrivateWriteActivationPermit = field(repr=False)
    schedule_writes_enabled: bool = False
    paper_writes_enabled: bool = False
    _paper_database_path: Path | None = field(repr=False, default=None)
    _paper_permit: PrivateWriteActivationPermit | None = field(
        repr=False,
        default=None,
    )

    def build_api_writer(self) -> WatchlistWriteStore:
        return WatchlistWriteStore(self._database_path, writes_enabled=True)

    def build_client(
        self,
        *,
        token: str | None = None,
        opener: Any = None,
    ) -> PrivateDataClient:
        kwargs: dict[str, Any] = {
            "token": token,
            "writes_enabled": True,
            "write_activation_permit": self._permit,
        }
        if opener is not None:
            kwargs["opener"] = opener
        return PrivateDataClient(**kwargs)

    def build_executor(self, client: PrivateDataClient) -> WatchlistWriteExecutor:
        return WatchlistWriteExecutor(
            client,
            enabled=True,
            write_activation_permit=self._permit,
        )

    def _require_schedule_enabled(self) -> None:
        if not self.schedule_writes_enabled:
            raise PrivateWriteRuntimeError("schedule_capability_disabled")

    def build_schedule_api_writer(self) -> ScheduleWriteStore:
        self._require_schedule_enabled()
        return ScheduleWriteStore(self._database_path, writes_enabled=True)

    def build_schedule_executor(
        self,
        client: PrivateDataClient,
    ) -> ScheduleWriteExecutor:
        self._require_schedule_enabled()
        return ScheduleWriteExecutor(
            client,
            enabled=True,
            write_activation_permit=self._permit,
        )

    def _require_paper_enabled(self) -> None:
        if (
            not self.paper_writes_enabled
            or self._paper_database_path is None
            or self._paper_permit is None
        ):
            raise PrivateWriteRuntimeError("paper_capability_disabled")

    def build_paper_api_writer(self) -> PaperTradeWriteStore:
        self._require_paper_enabled()
        return PaperTradeWriteStore(self._paper_database_path, writes_enabled=True)

    def build_paper_client(
        self,
        *,
        token: str | None = None,
        opener: Any = None,
    ) -> PrivateDataClient:
        self._require_paper_enabled()
        kwargs: dict[str, Any] = {
            "token": token,
            "paper_writes_enabled": True,
            "paper_write_activation_permit": self._paper_permit,
            "paper_write_database_path": self._paper_database_path,
        }
        if opener is not None:
            kwargs["opener"] = opener
        return PrivateDataClient(**kwargs)

    def build_paper_executor(
        self,
        client: PrivateDataClient,
    ) -> PaperTradeWriteExecutor:
        self._require_paper_enabled()
        return PaperTradeWriteExecutor(
            client,
            enabled=True,
            paper_write_activation_permit=self._paper_permit,
        )

    @property
    def activation_permit(self) -> PrivateWriteActivationPermit:
        return self._permit

    @property
    def paper_activation_permit(self) -> PrivateWriteActivationPermit:
        self._require_paper_enabled()
        assert self._paper_permit is not None
        return self._paper_permit


def _require_private_config_file(path: Path, private_root: Path) -> Path:
    """활성화 파일은 Private 루트의 정해진 이름 하나뿐이다 — 다른 경로는 받지 않는다."""
    try:
        root_valid = (
            private_root.is_absolute()
            and not private_root.is_symlink()
            and private_root.is_dir()
            and private_root.stat().st_mode & 0o077 == 0
        )
        expected = (private_root / BUNDLE_FILENAME).resolve()
        valid = (
            root_valid
            and path.is_absolute()
            and _canonical_path_text(path) == _canonical_path_text(expected)
            and not path.is_symlink()
            and path.is_file()
            and path.stat().st_mode & 0o077 == 0
            and 0 < path.stat().st_size <= MAX_BUNDLE_BYTES
        )
    except OSError:
        valid = False
    if not valid:
        raise PrivateWriteRuntimeError("invalid_bundle_file")
    return path


def _section_enabled(payload: dict[str, object], name: str, *, present: bool) -> bool:
    """일정·Paper 구획의 `enabled`. 그 버전에 없는 구획은 꺼진 것으로 본다."""
    if not present:
        return False
    section = payload.get(name)
    if not isinstance(section, dict) or type(section.get("enabled")) is not bool:
        raise PrivateWriteRuntimeError(f"invalid_{name}_bundle_schema")
    return bool(section["enabled"])


def _load_activation(path: Path) -> tuple[int, bool, bool]:
    """활성화 파일 → (version, 일정 켜짐, Paper 켜짐).

    읽는 필드는 `version`, `enabled`, `schedule.enabled`, `paper.enabled`뿐이다.
    예전 번들의 나머지 필드(bundle_id, backup_manifest, *_enabled, *_owner,
    caller_policies …)는 있어도 읽지 않는다 — 번들이 스스로에 대해 적어 둔 말이라
    확인할 방법이 없다. DB 경로와 토큰은 애초에 이 파일에서 오지 않는다.
    """

    def reject_duplicate_keys(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                # 같은 키가 두 번이면 어느 `enabled`를 믿을지 정할 수 없다.
                raise PrivateWriteRuntimeError("duplicate_bundle_key")
            result[key] = value
        return result

    try:
        payload = json.loads(
            path.read_text(encoding="utf-8"),
            object_pairs_hook=reject_duplicate_keys,
        )
    except (OSError, UnicodeError, ValueError, TypeError) as exc:
        raise PrivateWriteRuntimeError("invalid_bundle_json") from exc
    if not isinstance(payload, dict):
        raise PrivateWriteRuntimeError("invalid_bundle_schema")
    version = payload.get("version")
    if type(version) is not int or version not in SUPPORTED_BUNDLE_VERSIONS:
        raise PrivateWriteRuntimeError("unsupported_bundle_version")
    enabled = payload.get("enabled")
    if type(enabled) is not bool:
        raise PrivateWriteRuntimeError("invalid_bundle_flags")
    if enabled is not True:
        # 파일이 "꺼짐"이라고 말하면 None(=쓰기 미도입)으로 돌려주면 안 된다. 그러면
        # 소비자가 예전 직접 DB 쓰기 경로로 내려간다. 잠금으로 답한다.
        raise PrivateWriteRuntimeError("activation_disabled")
    schedule = _section_enabled(payload, "schedule", present=version >= 2)
    paper = _section_enabled(payload, "paper", present=version >= 3)
    return version, schedule, paper


def load_private_write_runtime_bundle(
    environ: Mapping[str, str] | None = None,
    *,
    database_path: Path = PATHS.watchlist_db,
    paper_database_path: Path = PATHS.paper_db,
    private_root: Path = PATHS.private_root,
) -> PrivateWriteRuntimeBundle | None:
    """활성화 키가 없으면 None. 있으면 한 번 검사하고, 실패하면 예외로 답한다.

    예외는 두 가지뿐이다(둘 다 RuntimeError): 활성화 파일·토큰 문제는
    `PrivateWriteRuntimeError(code)`, DB 문제는 `PrivateWriteReadinessError(codes)`.
    호출자는 이를 "쓰기 잠금"으로 처리한다 — 8091은 읽기 전용으로 뜨고
    (`private_data_api.load_runtime_bundle_or_lock`), 봇과 UI도 뜬 채 쓰기만 잠근다.
    """
    source = os.environ if environ is None else environ
    configured = str(source.get(BUNDLE_PATH_ENV, "")).strip()
    if not configured:
        return None
    bundle_path = _require_private_config_file(Path(configured), Path(private_root))
    version, schedule_enabled, paper_enabled = _load_activation(bundle_path)
    try:
        validate_client_token(str(source.get(TOKEN_ENV, "")))
    except ValueError as exc:
        # 토큰이 없으면 client 생성에서 ValueError로 죽던 것을 잠금 사유로 바꾼다.
        raise PrivateWriteRuntimeError("invalid_private_api_token") from exc

    failed: list[str] = []
    permit: PrivateWriteActivationPermit | None = None
    paper_permit: PrivateWriteActivationPermit | None = None
    database = Path(database_path).resolve()
    assistant_tables = WATCHLIST_REQUIRED_TABLES | (
        SCHEDULE_REQUIRED_TABLES if schedule_enabled else frozenset()
    )
    try:
        permit = issue_private_write_activation_permit(
            database, required_tables=assistant_tables
        )
    except PrivateWriteReadinessError as exc:
        failed.extend(exc.failed_codes)
    paper_database: Path | None = None
    if paper_enabled:
        paper_database = Path(paper_database_path).resolve()
        try:
            paper_permit = issue_private_write_activation_permit(
                paper_database,
                required_tables=PAPER_REQUIRED_TABLES,
                non_empty_tables=PAPER_NON_EMPTY_TABLES,
            )
        except PrivateWriteReadinessError as exc:
            failed.extend(exc.failed_codes)
    if failed or permit is None:
        # 하나라도 실패하면 전부 잠근다. 도메인별로 반쯤 켜진 상태는 소비자 쪽
        # 잠금(봇·UI는 전역 잠금 하나)과 맞지 않는다.
        raise PrivateWriteReadinessError(tuple(failed))
    return PrivateWriteRuntimeBundle(
        version=version,
        _database_path=database,
        _permit=permit,
        schedule_writes_enabled=schedule_enabled,
        paper_writes_enabled=paper_enabled,
        _paper_database_path=paper_database,
        _paper_permit=paper_permit,
    )
