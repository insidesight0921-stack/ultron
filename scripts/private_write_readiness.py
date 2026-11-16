#!/usr/bin/env python3
"""Private 쓰기 활성화가 **실제로 확인할 수 있는 것만** 확인한다.

2026-11-12 정리. 이전 readiness는 검사 50여 개 가운데 6개만 실제 파일·DB를 봤다.
나머지는 활성화 번들 JSON이 스스로 적어 둔 값(`rollback_verified=true`,
`telegram_direct_writes_disabled=true` …)을 코드 상수와 비교했을 뿐이다 — 적혀 있다고
사실이 되지 않고, 실제로 코드와 어긋난 주장도 있었다. 그 자기 증명은 전부 뺐다.

남긴 것(전부 디스크를 직접 본다):
  - DB 파일이 개인 전용인가(정규 파일·심볼릭 링크 아님·group/other 권한 없음, WAL 포함)
  - ``PRAGMA quick_check``가 ok인가 (읽기 전용 연결)
  - 쓰기가 전제하는 테이블이 있는가

백업 신선도는 **기동 조건이 아니라 경고**다(`backup_freshness_status`). 기동 조건일 때는
백업 잡이 두 번 실패하거나 Mac이 하루 넘게 꺼져 있었다는 이유로 서비스가 뜨지 못했고,
한 번 뜬 프로세스에 대해서는 몇 주가 지나도 아무것도 보장하지 않았다.

이 모듈은 환경 변수를 읽지 않고, 서비스 설정을 바꾸지 않으며, 어떤 파일도 쓰지 않는다.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
import unicodedata
from collections.abc import Iterable
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path


DEFAULT_MAX_BACKUP_AGE = timedelta(hours=24)
_CLOCK_SKEW_TOLERANCE = timedelta(minutes=-5)
SUPPORTED_PRIVATE_WRITE_DATABASE_NAMES = frozenset({"assistant.db", "paper.db"})
_SQLITE_SIDECAR_SUFFIXES = ("-wal", "-shm")


class PrivateWriteReadinessError(RuntimeError):
    """Raised with non-sensitive check codes when readiness is incomplete."""

    def __init__(self, failed_codes: tuple[str, ...]) -> None:
        super().__init__("Private write readiness failed: " + ", ".join(failed_codes))
        self.failed_codes = failed_codes


class PrivateWriteActivationError(ValueError):
    """Raised when a write component receives no valid common permit."""


_PERMIT_SEAL = object()


def _canonical_path_text(path: Path) -> str:
    """Use a stable path spelling across macOS NFC/NFD process contexts."""
    return unicodedata.normalize("NFD", os.fspath(path.resolve()))


class PrivateWriteActivationPermit:
    """DB 검사를 통과한 뒤에만 발급되는 프로세스 내부 증표.

    writer·client·executor가 "활성화 검사를 거치지 않고 켜진 쓰기"를 받지 않게 하는
    배선 안전장치다. 비밀이 아니며 프로세스 밖으로 나가지 않는다.
    """

    __slots__ = ("_database_path", "_fingerprint", "_seal")

    def __init__(self, database_path: Path, fingerprint: str, seal: object) -> None:
        if seal is not _PERMIT_SEAL:
            raise PrivateWriteActivationError("activation permit cannot be constructed directly")
        self._database_path = database_path.resolve()
        self._fingerprint = fingerprint
        self._seal = seal

    @property
    def fingerprint(self) -> str:
        return self._fingerprint

    def __repr__(self) -> str:
        return "PrivateWriteActivationPermit(validated=True)"


class PrivateWriteReadinessEvidence:
    """(호환) 검사할 DB 경로만 담는다.

    2026-11-12 이전에는 `api_writer_enabled`·`rollback_verified` 같은 플래그와 고정
    백업 manifest를 담는 "증거"였다. 그 값들은 호출자가 적어 넣는 자기 증명이라 더는
    읽지 않는다. `tests/conftest.py`의 fixture가 예전 키워드로 만들기 때문에 받기는
    하되 버린다 — conftest가 `issue_private_write_activation_permit(경로)`를 직접
    부르게 바뀌면 이 클래스는 지워도 된다.
    """

    __slots__ = ("database_path",)

    def __init__(self, *, database_path: Path, **_self_attested: object) -> None:
        if not isinstance(database_path, Path):
            raise TypeError("database_path must be pathlib.Path")
        self.database_path = database_path


def _is_private_regular_file(path: Path, *, expected_name: str | None = None) -> bool:
    try:
        return (
            path.is_absolute()
            and (expected_name is None or path.name == expected_name)
            and not path.is_symlink()
            and path.is_file()
            and path.stat().st_mode & 0o077 == 0
        )
    except OSError:
        return False


def _database_files_private(path: Path) -> bool:
    """DB와 WAL·SHM 사이드카 모두 소유자 전용이어야 한다(사이드카에도 같은 행이 있다)."""
    if not _is_private_regular_file(path):
        return False
    for suffix in _SQLITE_SIDECAR_SUFFIXES:
        sidecar = path.with_name(path.name + suffix)
        try:
            if sidecar.is_symlink():
                return False
            if sidecar.exists() and sidecar.stat().st_mode & 0o077 != 0:
                return False
        except OSError:
            return False
    return True


def assess_private_database(
    path: Path,
    *,
    required_tables: Iterable[str] = (),
    non_empty_tables: Iterable[str] = (),
) -> tuple[str, ...]:
    """DB 하나를 **읽기 전용으로** 검사한다 → 실패한 검사 코드(없으면 빈 튜플).

    코드에는 경로·테이블 내용이 들어가지 않는다(로그·텔레그램 알림에 그대로 나간다).
      - ``<db>_database_not_private``  파일 없음·심볼릭 링크·group/other 권한
      - ``<db>_database_quick_check_failed``  열 수 없거나 quick_check가 ok가 아님
      - ``<db>_database_schema_missing``  쓰기가 전제하는 테이블이 없음
      - ``<db>_database_table_empty``  비어 있으면 안 되는 테이블이 빔

    스키마를 보는 이유: store는 `CREATE TABLE IF NOT EXISTS`로 스키마를 만든다. 경로가
    잘못 잡혀 **빈 파일**을 가리키면 조용히 새 DB를 초기화하고 거기에 쓰게 된다.
    """
    if not isinstance(path, Path) or path.name not in SUPPORTED_PRIVATE_WRITE_DATABASE_NAMES:
        return ("database_name_unsupported",)
    label = path.stem
    if not _database_files_private(path):
        return (f"{label}_database_not_private",)
    try:
        # mode=ro: 검사가 운영 DB를 고치거나 빈 파일을 만들어서는 안 된다.
        uri = f"{path.resolve().as_uri()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as connection:
            if connection.execute("PRAGMA quick_check(1)").fetchall() != [("ok",)]:
                return (f"{label}_database_quick_check_failed",)
            tables = {
                str(row[0])
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            if not set(required_tables) <= tables:
                return (f"{label}_database_schema_missing",)
            for table in non_empty_tables:
                # 테이블 이름은 호출자의 코드 상수다(사용자 입력이 아니다).
                if connection.execute(f'SELECT 1 FROM "{table}" LIMIT 1').fetchone() is None:
                    return (f"{label}_database_table_empty",)
    except (OSError, ValueError, sqlite3.Error):
        return (f"{label}_database_quick_check_failed",)
    return ()


def issue_private_write_activation_permit(
    target: object,
    *,
    required_tables: Iterable[str] = (),
    non_empty_tables: Iterable[str] = (),
) -> PrivateWriteActivationPermit:
    """DB 검사를 통과하면 그 DB에 묶인 permit을 발급한다.

    ``target``은 DB 경로(또는 `.database_path`를 가진 호환 객체)다.
    """
    database_path = getattr(target, "database_path", target)
    if not isinstance(database_path, Path):
        raise TypeError("database path must be pathlib.Path")
    failed = assess_private_database(
        database_path,
        required_tables=required_tables,
        non_empty_tables=non_empty_tables,
    )
    if failed:
        raise PrivateWriteReadinessError(failed)
    resolved = database_path.resolve()
    # 지문은 "어느 DB에 대한 permit인가"만 담는다. 예전에는 고정 백업 manifest의 내용
    # 해시가 들어가, 그 스냅샷 하나를 지우면 서비스가 다시 뜨지 못했다.
    fingerprint = hashlib.sha256(
        "\0".join(
            (
                "private-write-activation-v2",
                hashlib.sha256(_canonical_path_text(resolved).encode("utf-8")).hexdigest(),
            )
        ).encode("utf-8")
    ).hexdigest()
    return PrivateWriteActivationPermit(resolved, fingerprint, _PERMIT_SEAL)


def require_private_write_activation_permit(
    permit: object,
    *,
    database_path: Path | str | None = None,
    matching_permit: object | None = None,
) -> PrivateWriteActivationPermit:
    """Validate permit authenticity, database scope, and optional peer match."""
    if (
        type(permit) is not PrivateWriteActivationPermit
        or getattr(permit, "_seal", None) is not _PERMIT_SEAL
    ):
        raise PrivateWriteActivationError("validated activation permit is required")
    validated = permit
    if database_path is not None:
        try:
            candidate = Path(database_path).resolve()
        except (OSError, TypeError, ValueError) as exc:
            raise PrivateWriteActivationError("activation permit database scope mismatch") from exc
        if _canonical_path_text(candidate) != _canonical_path_text(validated._database_path):
            raise PrivateWriteActivationError("activation permit database scope mismatch")
    if matching_permit is not None:
        peer = require_private_write_activation_permit(matching_permit)
        if not hmac.compare_digest(validated.fingerprint, peer.fingerprint):
            raise PrivateWriteActivationError("activation permits do not match")
    return validated


# ─── 백업 신선도: 기동 조건이 아니라 경고 ──────────────────────────────


def _newest_verified_backup(
    backup_root: Path, now: datetime, *, database_name: str
) -> tuple[timedelta, datetime] | None:
    """가장 최근 검증 완료 백업의 (나이, 생성 시각). 없으면 None."""
    found: list[tuple[timedelta, datetime]] = []
    try:
        manifests = sorted(backup_root.glob("*/manifest.json"))
    except OSError:
        return None
    for manifest in manifests:
        if not _is_private_regular_file(manifest, expected_name="manifest.json"):
            continue
        try:
            payload = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError, TypeError):
            continue
        if not isinstance(payload, dict) or payload.get("all_restore_verified") is not True:
            continue
        databases = payload.get("databases")
        if not isinstance(databases, list) or not any(
            isinstance(item, dict)
            and item.get("database") == database_name
            and item.get("restore_verified") is True
            and item.get("integrity") == "ok"
            for item in databases
        ):
            continue
        # manifest의 `created_at`으로 잰다. 파일 mtime을 쓰지 않는다 — 백업 디렉터리를
        # 복사하면 mtime은 갱신되지만 백업이 새것이 되는 것은 아니다.
        try:
            created_at = datetime.fromisoformat(payload["created_at"])
            if created_at.tzinfo is None:
                continue
            age = now.astimezone(created_at.tzinfo) - created_at
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        # 미래로 찍힌 백업은 아예 후보에서 뺀다. 그냥 최소값을 취하면 시계가
        # 틀린 스냅샷 하나가 멀쩡한 최근 백업까지 무효로 만든다.
        if age >= _CLOCK_SKEW_TOLERANCE:
            found.append((age, created_at))
    return min(found, key=lambda item: item[0]) if found else None


def newest_backup_age(
    backup_root: Path, now: datetime, *, database_name: str
) -> timedelta | None:
    """백업 루트에서 **가장 최근** 검증 완료 백업의 나이. 없으면 None.

    특정 스냅샷을 가리키지 않고 루트 전체에서 잰다(2026-08-28) — 그래야 백업을 매일
    돌리거나 오래된 스냅샷을 지워도 판정이 흔들리지 않는다. "검증 완료"는 백업 도구
    (`private_data_security.backup_all`)가 manifest에 적은 복구 검증 결과를 믿는다는
    뜻이다. 여기서 백업 DB를 다시 열어 보지는 않는다.
    """
    if now.tzinfo is None:
        return None
    newest = _newest_verified_backup(backup_root, now, database_name=database_name)
    return newest[0] if newest else None


def backup_freshness_status(
    backup_root: Path | None = None,
    *,
    now: datetime | None = None,
    max_age: timedelta = DEFAULT_MAX_BACKUP_AGE,
    database_names: Iterable[str] = ("assistant.db", "paper.db"),
) -> dict[str, object]:
    """최근 검증 백업이 있는지 **지금** 잰다 — 운영 감시(ops_probe)·기동 로그용.

    반환 키:
      - ``ok``          모든 DB에 한도 안의 검증 백업이 있으면 True
      - ``newest_at``   **가장 뒤처진 DB**의 최근 백업 시각(ISO). 하나라도 없으면 None
      - ``age_hours``   그 백업의 나이(시간). 하나라도 없으면 None
      - ``detail``      사람이 읽는 한 줄(경로·내용 없음)
      - ``max_age_hours``, ``databases``(DB별 ``{ok, newest_at, age_hours}``)

    파일을 읽기만 하고, 읽지 못하면 예외 대신 ok=False로 답한다. 쓰기를 잠그지 않는다 —
    판단은 사람이 한다.
    """
    checked_at = now or datetime.now().astimezone()
    if checked_at.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    if max_age <= timedelta(0):
        raise ValueError("max_age must be positive")
    if backup_root is None:
        from private_data_security import default_paths

        backup_root = default_paths().backup_root
    root = Path(backup_root)
    databases: dict[str, dict[str, object]] = {}
    for name in database_names:
        newest = _newest_verified_backup(root, checked_at, database_name=name)
        if newest is None:
            databases[name] = {"ok": False, "newest_at": None, "age_hours": None}
        else:
            age, created_at = newest
            databases[name] = {
                "ok": age <= max_age,
                "newest_at": created_at.isoformat(),
                "age_hours": round(age.total_seconds() / 3600, 2),
            }
    max_hours = round(max_age.total_seconds() / 3600, 2)
    ok = bool(databases) and all(item["ok"] for item in databases.values())
    missing = [name for name, item in databases.items() if item["age_hours"] is None]
    oldest = None
    if databases and not missing:
        oldest = max(databases.values(), key=lambda item: float(item["age_hours"]))
    if ok:
        detail = f"검증된 백업이 {max_hours:g}시간 안에 있습니다."
    else:
        parts = [f"{name}=없음" for name in missing] + [
            f"{name}={item['age_hours']:g}h"
            for name, item in databases.items()
            if item["age_hours"] is not None and not item["ok"]
        ]
        detail = (
            f"검증된 최근 백업이 없습니다({', '.join(parts) or '대상 없음'}, "
            f"한도 {max_hours:g}h). 복구: python3 scripts/private_data_security.py all"
        )
    return {
        "ok": ok,
        "newest_at": oldest["newest_at"] if oldest else None,
        "age_hours": oldest["age_hours"] if oldest else None,
        "detail": detail,
        "max_age_hours": max_hours,
        "databases": databases,
    }
