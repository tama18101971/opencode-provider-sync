"""Protected pair commit protocol and crash-recovery marker for config/state."""

from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import transaction
from .backup import BACKUP_SCHEMA, BackupInfo, BackupManager, parse_restorable_config
from .config import ConfigDocument, detect_codec
from .errors import (
    BackupError,
    ConfigError,
    LockError,
    PlanChanged,
    StateError,
    ToolError,
    TransactionError,
)
from .logging_utils import (
    make_redacted_diff_with_ownership,
    safe_diff_unavailable,
    safe_display_text,
    validate_target_path,
)
from .paths import AppPaths, normalize_target_path, target_id
from .services import FileVersion, Issue, confirmed_managed_variants
from .settings import Settings
from .state import (
    FileLock,
    LastTargetStore,
    StateStore,
    validate_state_bytes,
)
from .transaction import FileSnapshot, sha256_bytes, take_snapshot

MARKER_SCHEMA = 1
_KNOWN_BACKUP_REASONS = frozenset({"manual", "pre-update", "pre-restore"})


def atomic_write_bytes(*args: Any, **kwargs: Any) -> None:
    """Call through the transaction module so test fault injection can patch either place."""
    transaction.atomic_write_bytes(*args, **kwargs)


class RecoveryRequiredError(ToolError):
    """A previous pair transition is incomplete and requires explicit recovery."""


@dataclass(frozen=True)
class CommitResult:
    """Structured result of committing a prepared configuration/state pair."""

    status: str = (
        "no_changes"  # applied|no_changes|partial|stale|cancelled|failed|recovery_required
    )
    applied: bool = False
    exit_code: int = 0
    backup_name: str | None = None
    issues: tuple[Issue, ...] = ()
    counts: Any = None
    config_written: bool = False
    state_written: bool = False
    _error: BaseException | None = field(default=None, repr=False, compare=False)

    @property
    def error(self) -> BaseException | None:
        return self._error


@dataclass(frozen=True)
class CopyRow:
    """Safe description of one backup copy in the target's backup directory."""

    info: BackupInfo | None
    integrity: str  # unchecked | ok | invalid
    state_present: bool | None
    issues: tuple[Issue, ...] = ()


@dataclass(frozen=True)
class CopyResult:
    """Result of manually creating a backup copy."""

    status: str  # created | deduplicated | would_create | no_change
    info: BackupInfo | None = None
    issues: tuple[Issue, ...] = ()


@dataclass(frozen=True, repr=False)
class PreparedRestore:
    """Verified restore candidate bound to its selected copy and local file versions."""

    prepared_id: str
    target: Path
    name: str
    manifest_sha256: str
    backup_sha256: str
    state_sha256: str | None
    state_present: bool | None
    target_version: FileVersion
    settings_version: FileVersion
    state_version: FileVersion
    redacted_diff: str
    issues: tuple[Issue, ...]
    no_change: bool
    _backup_bytes: bytes = field(repr=False, compare=False)
    _state_bytes: bytes | None = field(repr=False, compare=False)
    _settings: Settings = field(repr=False, compare=False)
    _paths: AppPaths = field(repr=False, compare=False)
    _target_snapshot: FileSnapshot = field(repr=False, compare=False)
    _state_snapshot: FileSnapshot = field(repr=False, compare=False)
    warning: str = "Restoring this backup replaces the entire OpenCode configuration file."

    @property
    def safe_diff(self) -> str:
        return self.redacted_diff

    @property
    def state_action(self) -> str:
        if self.state_present is True:
            return "restore"
        if self.state_present is False:
            return "delete"
        return "leave" if self.no_change else "reset"

    def __repr__(self) -> str:
        return (
            f"PreparedRestore(prepared_id={self.prepared_id!r}, "
            f"target={safe_display_text(self.target)!r}, name={safe_display_text(self.name)!r}, "
            f"state_present={self.state_present!r}, no_change={self.no_change!r})"
        )


@dataclass(frozen=True)
class RecoveryCheck:
    """Result of checking/clearing a pending pair-transition marker."""

    status: str  # none|cleared_old|cleared_new|recovery_required
    marker_path: Path
    backup_name: str | None = None
    issues: tuple[Issue, ...] = ()
    message: str | None = None


@dataclass(frozen=True)
class _MarkerVersion:
    exists: bool
    sha256: str | None


@dataclass(frozen=True)
class _Marker:
    target_id: str
    operation: str
    backup_name: str | None
    config_before: _MarkerVersion
    config_after: _MarkerVersion
    state_before: _MarkerVersion
    state_after: _MarkerVersion


def recovery_marker_path(paths: AppPaths, target: Path | str) -> Path:
    """Deterministic private marker path next to the target ownership state."""
    state_path = paths.state_file_for_target(target)
    return state_path.with_name(state_path.stem + ".recovery.json")


# Short alias for callers/tests.
marker_path = recovery_marker_path


def _issue(code: str, severity: str, message: str, *, field: str = "recovery") -> Issue:
    return Issue(
        code=safe_display_text(code),
        severity=safe_display_text(severity),
        message=safe_display_text(message),
        field=safe_display_text(field),
    )


def _version_from_snapshot(snapshot: FileSnapshot) -> _MarkerVersion:
    return _MarkerVersion(
        exists=snapshot.exists,
        sha256=snapshot.sha256 if snapshot.exists else None,
    )


def _version_from_bytes(data: bytes | None) -> _MarkerVersion:
    if data is None:
        return _MarkerVersion(exists=False, sha256=None)
    return _MarkerVersion(exists=True, sha256=sha256_bytes(data))


def _version_to_json(version: _MarkerVersion) -> dict[str, Any]:
    return {"exists": version.exists, "sha256": version.sha256}


def _parse_version(raw: Any) -> _MarkerVersion | None:
    if not isinstance(raw, dict):
        return None
    exists = raw.get("exists")
    if not isinstance(exists, bool):
        return None
    digest = raw.get("sha256")
    if exists:
        if not isinstance(digest, str) or len(digest) != 64:
            return None
        try:
            int(digest, 16)
        except ValueError:
            return None
        return _MarkerVersion(True, digest.lower())
    if digest is not None and not isinstance(digest, str):
        return None
    return _MarkerVersion(False, None)


def _parse_marker(raw: Any, *, expected_target_id: str) -> _Marker | None:
    if not isinstance(raw, dict):
        return None
    schema = raw.get("schema")
    if type(schema) is not int or schema != MARKER_SCHEMA:
        return None
    if raw.get("target_id") != expected_target_id:
        return None
    operation = raw.get("operation")
    if not isinstance(operation, str) or not operation.strip():
        return None
    backup_name = raw.get("backup_name")
    if backup_name is not None and not isinstance(backup_name, str):
        return None
    versions: dict[str, _MarkerVersion] = {}
    for key in ("config_before", "config_after", "state_before", "state_after"):
        parsed = _parse_version(raw.get(key))
        if parsed is None:
            return None
        versions[key] = parsed
    return _Marker(
        target_id=expected_target_id,
        operation=operation,
        backup_name=backup_name,
        config_before=versions["config_before"],
        config_after=versions["config_after"],
        state_before=versions["state_before"],
        state_after=versions["state_after"],
    )


def _snapshot_matches_version(snapshot: FileSnapshot, version: _MarkerVersion) -> bool:
    if version.exists != snapshot.exists:
        return False
    if not version.exists:
        return True
    return snapshot.sha256 == version.sha256


def _snapshot_matches(snapshot: FileSnapshot, expected: FileSnapshot) -> bool:
    if snapshot.exists != expected.exists:
        return False
    if not snapshot.exists:
        return True
    return snapshot.sha256 == expected.sha256


def _matches_bytes(snapshot: FileSnapshot, data: bytes | None) -> bool:
    if data is None:
        return not snapshot.exists
    return snapshot.exists and snapshot.size == len(data) and snapshot.sha256 == sha256_bytes(data)


def _write_marker(paths: AppPaths, target: Path, marker: _Marker) -> Path:
    path = recovery_marker_path(paths, target)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise StateError(f"Cannot create recovery marker directory {path.parent}: {exc}") from None
    payload = {
        "schema": MARKER_SCHEMA,
        "target_id": marker.target_id,
        "operation": marker.operation,
        "backup_name": marker.backup_name,
        "config_before": _version_to_json(marker.config_before),
        "config_after": _version_to_json(marker.config_after),
        "state_before": _version_to_json(marker.state_before),
        "state_after": _version_to_json(marker.state_after),
        "created_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
    }
    encoded = (json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode(
        "utf-8"
    )
    tmp_path: str | None = None
    try:
        fd, tmp_path = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            if os.name != "nt":
                try:
                    os.chmod(tmp_path, 0o600)
                except OSError:
                    pass
            os.replace(tmp_path, path)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
    except OSError as exc:
        raise StateError(f"Cannot write recovery marker {path}: {exc}") from None
    return path


def _remove_marker(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise StateError(f"Cannot remove recovery marker {path}: {exc}") from None


def _recovery_required_check(
    marker_path_value: Path,
    message: str,
    *,
    backup_name: str | None = None,
) -> RecoveryCheck:
    return RecoveryCheck(
        status="recovery_required",
        marker_path=marker_path_value,
        backup_name=safe_display_text(backup_name) if backup_name is not None else None,
        issues=(_issue("recovery_required", "error", message),),
        message=safe_display_text(message),
    )


def _restore_guidance(*, restorable_available: bool, state_blocked: bool = False) -> str:
    if state_blocked:
        return (
            "Restoring a verified backup is currently blocked because the current ownership state "
            "is not trusted and cannot be safely changed; recovery remains blocked and requires "
            "manual inspection of the configuration, ownership state and recovery marker. Run "
            "'opencode-provider-sync restore --list' with the same --config and --settings "
            "arguments to check listed backups."
        )
    if restorable_available:
        return (
            "Run 'opencode-provider-sync restore --list' with the same --config and --settings "
            "arguments to view backups, choose a verified backup name, and restore it explicitly "
            "with 'opencode-provider-sync restore <backup-name> --yes' using the same --config "
            "target and, when one was used, the same --settings file; '--latest' selects only the "
            "newest backup."
        )
    return (
        "No restorable verified backup is available for this target; recovery remains blocked and "
        "requires manual inspection of the configuration, ownership state and recovery marker. "
        "Run 'opencode-provider-sync restore --list' with the same --config and --settings "
        "arguments to check listed backups."
    )


def _effective_settings_path(
    settings_path: Path | None, settings_version: FileVersion | None
) -> Path | None:
    if settings_path is not None:
        return settings_path
    if settings_version is not None and not settings_version.normalized_path.startswith("<"):
        return Path(settings_version.normalized_path)
    return None


def _state_problem(state_snapshot: FileSnapshot, target_path: Path) -> str | None:
    if not state_snapshot.exists:
        return None
    return validate_state_bytes(state_snapshot.data, target=target_path)


def _restorable_backup_names(
    paths: AppPaths, target_path: Path, settings: Settings | None
) -> list[str]:
    try:
        if settings is not None:
            manager = _backup_manager(settings, paths, target_path)
        else:
            manager = BackupManager(
                paths.backups_dir_for_target(target_path), target_path=str(target_path)
            )
        return [
            info.name for info in manager.list_backups() if manager.restore_problem(info) is None
        ]
    except Exception:
        return []


def check_recovery(
    paths: AppPaths,
    target: Path | str,
    *,
    cleanup: bool = True,
    settings: Settings | None = None,
) -> RecoveryCheck:
    """Diagnose a pending pair-transition marker; clear only consistent old/new pairs."""
    target_path = Path(target)
    marker_file = recovery_marker_path(paths, target_path)
    if not marker_file.exists():
        return RecoveryCheck(status="none", marker_path=marker_file)
    try:
        raw = json.loads(marker_file.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return _recovery_required_check(
            marker_file,
            f"Recovery marker {marker_file.name} is unreadable ({exc}); refusing to update",
        )
    expected_id = target_id(target_path)
    marker = _parse_marker(raw, expected_target_id=expected_id)
    if marker is None:
        return _recovery_required_check(
            marker_file,
            f"Recovery marker {marker_file.name} is invalid or belongs to another target; "
            "refusing to update",
        )
    state_path = paths.state_file_for_target(target_path)
    try:
        current_target = take_snapshot(target_path)
        current_state = take_snapshot(state_path)
    except Exception as exc:
        return _recovery_required_check(
            marker_file,
            f"Cannot verify files referenced by recovery marker {marker_file.name}: {exc}",
            backup_name=marker.backup_name,
        )
    old_pair = _snapshot_matches_version(
        current_target, marker.config_before
    ) and _snapshot_matches_version(current_state, marker.state_before)
    new_pair = _snapshot_matches_version(
        current_target, marker.config_after
    ) and _snapshot_matches_version(current_state, marker.state_after)
    if new_pair or old_pair:
        status = "cleared_new" if new_pair else "cleared_old"
        if cleanup:
            try:
                _remove_marker(marker_file)
            except StateError as exc:
                return _recovery_required_check(
                    marker_file,
                    str(exc),
                    backup_name=marker.backup_name,
                )
        return RecoveryCheck(
            status=status,
            marker_path=marker_file,
            backup_name=marker.backup_name,
        )
    state_blocked = _state_problem(current_state, target_path) is not None
    restorable_names = (
        [] if state_blocked else _restorable_backup_names(paths, target_path, settings)
    )
    verified_backup = marker.backup_name if marker.backup_name in restorable_names else None
    backup_note = (
        f" Verified backup: {safe_display_text(verified_backup)}." if verified_backup else ""
    )
    guidance = _restore_guidance(
        restorable_available=bool(restorable_names), state_blocked=state_blocked
    )
    message = (
        f"Recovery required: configuration/state pair for {target_path} does not match "
        f"the old or new state recorded in {marker_file.name}; refusing to update.{backup_note} "
        f"{guidance} Normal updates remain blocked until the pair is consistent."
    )
    return _recovery_required_check(marker_file, message, backup_name=marker.backup_name)


def _backup_manager(settings: Settings, paths: AppPaths, target: Path) -> BackupManager:
    backup_dir = settings.resolved_backup_dir(paths.backups_dir_for_target(target))
    return BackupManager(backup_dir, keep=settings.backups.keep, target_path=str(target))


def _backup_dir_lock(paths: AppPaths, directory: Path, timeout: float) -> FileLock:
    return FileLock(paths.lock_file_for_target(directory), timeout=timeout)


def _strict_parse_backup(target: Path, backup_bytes: bytes) -> ConfigDocument:
    return parse_restorable_config(target, backup_bytes)


def _version_payload(version: FileVersion) -> dict[str, Any]:
    return {
        "path": version.normalized_path,
        "exists": version.exists,
        "sha256": version.sha256,
    }


def list_copies(target: Path, settings: Settings, paths: AppPaths) -> tuple[CopyRow, ...]:
    """List backups for one target with integrity and state presence information.

    Foreign manifests in a shared backup directory are never shown. Manifests that
    cannot be parsed or have no trustworthy target produce only a depersonalized
    warning row (``info=None``).
    """
    target_path = Path(target).expanduser().absolute()
    manager = _backup_manager(settings, paths, target_path)
    directory = manager.directory
    if not directory.is_dir():
        return ()
    rows: list[CopyRow] = []
    seen_names: set[str] = set()
    for raw_info in manager.list_backups():
        seen_names.add(raw_info.name)
        issues: list[Issue] = []
        integrity = "ok"
        problem = manager.restore_problem(raw_info)
        if problem is not None:
            code, _detail = problem
            integrity = "invalid"
            if code == "backup_state_invalid":
                message = f"Backup {raw_info.name} has invalid ownership state metadata."
            elif code == "backup_not_restorable":
                message = (
                    f"Backup {raw_info.name} is not a valid OpenCode configuration for restore."
                )
            else:
                message = f"Backup {raw_info.name} failed integrity verification."
            issues.append(_issue(code, "warning", message, field="backup"))
        state_present = raw_info.state_present if isinstance(raw_info.state_present, bool) else None
        reason = raw_info.reason
        if integrity != "ok":
            safe_reason = "unverified"
        elif isinstance(reason, str) and reason in _KNOWN_BACKUP_REASONS:
            safe_reason = reason
        else:
            safe_reason = "unknown"
        digest = raw_info.sha256
        safe_digest = digest if re.fullmatch(r"[0-9a-fA-F]{64}", digest) else "invalid"
        try:
            datetime.fromisoformat(raw_info.created_at)
            safe_created = safe_display_text(raw_info.created_at)
        except (TypeError, ValueError, OverflowError):
            safe_created = "invalid"
        info = replace(
            raw_info,
            reason=safe_reason,
            created_at=safe_created,
            sha256=safe_digest,
        )
        rows.append(
            CopyRow(
                info=info,
                integrity=integrity,
                state_present=state_present,
                issues=tuple(issues),
            )
        )

    suffix = ".meta.json"
    for meta_path in sorted(directory.glob("*" + suffix)):
        backup_name = meta_path.name[: -len(suffix)]
        if backup_name in seen_names:
            continue
        try:
            raw = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            rows.append(
                CopyRow(
                    info=None,
                    integrity="invalid",
                    state_present=None,
                    issues=(
                        _issue(
                            "backup_manifest_unreadable",
                            "warning",
                            "An unreadable backup manifest was ignored.",
                            field="backup",
                        ),
                    ),
                )
            )
            continue
        if not isinstance(raw, dict):
            rows.append(
                CopyRow(
                    info=None,
                    integrity="invalid",
                    state_present=None,
                    issues=(
                        _issue(
                            "backup_manifest_unreadable",
                            "warning",
                            "An unreadable backup manifest was ignored.",
                            field="backup",
                        ),
                    ),
                )
            )
            continue
        raw_target = raw.get("target")
        if not isinstance(raw_target, str) or not raw_target.strip():
            rows.append(
                CopyRow(
                    info=None,
                    integrity="invalid",
                    state_present=None,
                    issues=(
                        _issue(
                            "backup_manifest_unreadable",
                            "warning",
                            "An unreadable backup manifest was ignored.",
                            field="backup",
                        ),
                    ),
                )
            )
            continue
        try:
            belongs_to_target = normalize_target_path(raw_target) == normalize_target_path(
                target_path
            )
        except Exception:
            rows.append(
                CopyRow(
                    info=None,
                    integrity="invalid",
                    state_present=None,
                    issues=(
                        _issue(
                            "backup_manifest_unreadable",
                            "warning",
                            "An unreadable backup manifest was ignored.",
                            field="backup",
                        ),
                    ),
                )
            )
            continue
        if not belongs_to_target:
            continue
        if raw.get("schema") != BACKUP_SCHEMA:
            rows.append(
                CopyRow(
                    info=None,
                    integrity="invalid",
                    state_present=None,
                    issues=(
                        _issue(
                            "backup_manifest_invalid",
                            "warning",
                            f"Invalid backup manifest for {backup_name} was ignored.",
                            field="backup",
                        ),
                    ),
                )
            )
            continue
        rows.append(
            CopyRow(
                info=None,
                integrity="invalid",
                state_present=None,
                issues=(
                    _issue(
                        "backup_manifest_invalid",
                        "warning",
                        f"Invalid backup manifest for {backup_name} was ignored.",
                        field="backup",
                    ),
                ),
            )
        )
    return tuple(rows)


def _backup_matches_pair(
    manager: BackupManager,
    info: BackupInfo,
    data: bytes,
    state_data: bytes | None,
) -> bool:
    try:
        if manager.verify(info) != data:
            return False
        verified_state = manager.verify_state(info)
    except BackupError:
        return False
    return info.state_present == (state_data is not None) and verified_state == state_data


def _check_no_pending_recovery_for_backup(
    paths: AppPaths, target_path: Path, settings: Settings | None = None
) -> bool:
    marker_exists = recovery_marker_path(paths, target_path).exists()
    if not marker_exists:
        return False
    check = check_recovery(paths, target_path, cleanup=False, settings=settings)
    if check.status == "recovery_required":
        try:
            state_snapshot = take_snapshot(paths.state_file_for_target(target_path))
        except Exception:
            state_blocked = False
        else:
            state_blocked = _state_problem(state_snapshot, target_path) is not None
        restorable = (
            False if state_blocked else bool(_restorable_backup_names(paths, target_path, settings))
        )
        guidance = _restore_guidance(restorable_available=restorable, state_blocked=state_blocked)
        raise BackupError(
            f"Recovery is required before creating a backup for {target_path}; refusing to "
            f"create a backup. {guidance}"
        )
    return True


def _read_working_pair(target_path: Path, state_path: Path) -> tuple[FileSnapshot, FileSnapshot]:
    try:
        target_snapshot = take_snapshot(target_path)
    except Exception as exc:
        raise BackupError(f"Cannot read configuration {target_path}: {exc}") from None
    if not target_snapshot.exists or not target_path.is_file():
        raise BackupError(f"Configuration not found: {target_path}")
    try:
        state_snapshot = take_snapshot(state_path)
    except Exception as exc:
        raise StateError(f"Cannot read ownership state {state_path}: {exc}") from None
    return target_snapshot, state_snapshot


def create_copy(
    target: Path, settings: Settings, paths: AppPaths, *, dry_run: bool = False
) -> CopyResult:
    """Create a manual backup copy for the target, optionally as a dry run."""
    target_path = Path(target).expanduser().absolute()
    validate_target_path(target_path, paths, settings=settings)
    manager = _backup_manager(settings, paths, target_path)
    state_path = StateStore(paths, target_path).path
    if dry_run:
        _check_no_pending_recovery_for_backup(paths, target_path, settings)
        target_snapshot, state_snapshot = _read_working_pair(target_path, state_path)
        verified_target, verified_state = _read_working_pair(target_path, state_path)
        if not _snapshot_matches(verified_target, target_snapshot) or not _snapshot_matches(
            verified_state, state_snapshot
        ):
            raise BackupError(
                f"Configuration or ownership state for {target_path} changed while preparing "
                "the backup; nothing was written"
            )
        data = target_snapshot.data
        state_data = state_snapshot.data if state_snapshot.exists else None
        existing = manager.list_backups()
        if existing and _backup_matches_pair(manager, existing[0], data, state_data):
            return CopyResult(status="no_change", info=existing[0])
        return CopyResult(status="would_create", info=None)

    with FileLock(
        paths.lock_file_for_target(target_path),
        timeout=settings.lock_timeout_seconds,
    ):
        unfinished_recovery = _check_no_pending_recovery_for_backup(paths, target_path, settings)
        check = (
            check_recovery(paths, target_path, cleanup=False, settings=settings)
            if unfinished_recovery
            else None
        )
        target_snapshot, state_snapshot = _read_working_pair(target_path, state_path)
        verified_target, verified_state = _read_working_pair(target_path, state_path)
        if not _snapshot_matches(verified_target, target_snapshot) or not _snapshot_matches(
            verified_state, state_snapshot
        ):
            raise BackupError(
                f"Configuration or ownership state for {target_path} changed while creating "
                "the backup; nothing was written"
            )
        state_data = state_snapshot.data if state_snapshot.exists else None
        with _backup_dir_lock(paths, manager.directory, settings.lock_timeout_seconds):
            info, created = manager.create(
                target_snapshot.data,
                target_path=str(target_path),
                reason="manual",
                state_data=state_data,
                refresh_duplicate_state=False,
                prune=False,
            )
        latest_target, latest_state = _read_working_pair(target_path, state_path)
        if not _snapshot_matches(latest_target, target_snapshot) or not _snapshot_matches(
            latest_state, state_snapshot
        ):
            raise BackupError(
                f"Configuration or ownership state for {target_path} changed while creating "
                "the backup; automatic cleanup was skipped"
            )
        if created and not unfinished_recovery:
            protected = {info.name}
            if check is not None and check.backup_name:
                protected.add(check.backup_name)
            with _backup_dir_lock(paths, manager.directory, settings.lock_timeout_seconds):
                manager.prune(protected=protected)
        result_issues: tuple[Issue, ...] = ()
        if manager.restore_problem(info) is not None:
            result_issues = (
                _issue(
                    "backup_not_restorable",
                    "warning",
                    f"Backup {info.name} was saved for emergency recovery only; it is not a "
                    "valid OpenCode configuration for restore and does not count as a "
                    "restorable copy for retention.",
                    field="backup",
                ),
            )
        return CopyResult(
            status="created" if created else "deduplicated",
            info=info,
            issues=result_issues,
        )


def prepare_restore(
    target: Path,
    name: str,
    settings: Settings,
    paths: AppPaths,
    *,
    settings_version: FileVersion,
) -> PreparedRestore:
    """Verify a selected backup and prepare a bound restore candidate without writing."""
    target_path = Path(target).expanduser().absolute()
    settings_path = _effective_settings_path(None, settings_version)
    validate_target_path(
        target_path,
        paths,
        settings=settings,
        settings_path=settings_path,
    )
    manager = _backup_manager(settings, paths, target_path)
    info = manager.resolve(name)
    try:
        manifest_bytes = info.meta_path.read_bytes()
    except OSError as exc:
        raise BackupError(f"Cannot read backup manifest for {info.name}: {exc}") from None
    manifest_sha = sha256_bytes(manifest_bytes)
    backup_bytes, verified_state, backup_doc = manager.verify_restorable(info)
    backup_sha = sha256_bytes(backup_bytes)
    state_present = info.state_present if isinstance(info.state_present, bool) else None
    issues: list[Issue] = []
    state_bytes: bytes | None = None
    state_sha: str | None = None
    if state_present is True:
        assert verified_state is not None
        state_bytes = verified_state
        state_sha = sha256_bytes(verified_state)
    elif state_present is None and verified_state is not None:
        state_sha = sha256_bytes(verified_state)
    backup_text = backup_doc.text

    try:
        current_settings_version = FileVersion.from_path(Path(settings_version.normalized_path))
    except Exception as exc:
        raise PlanChanged(f"Settings file changed or became unreadable: {exc}") from None
    if current_settings_version != settings_version:
        raise PlanChanged("Settings file changed before restore preparation")

    try:
        target_snapshot = take_snapshot(target_path)
    except Exception as exc:
        raise BackupError(f"Cannot read configuration {target_path}: {exc}") from None
    target_version = FileVersion.from_snapshot(target_path, target_snapshot)
    state_store = StateStore(paths, target_path)
    try:
        state_snapshot = take_snapshot(state_store.path)
    except Exception as exc:
        raise StateError(f"Cannot read ownership state {state_store.path}: {exc}") from None
    state_version = FileVersion.from_snapshot(state_store.path, state_snapshot)

    current_text = ""
    current_decode_failed = False
    current_doc: ConfigDocument | None = None
    if target_snapshot.exists:
        try:
            encoding = detect_codec(target_snapshot.data)
            current_text = target_snapshot.data.decode(encoding)
            current_doc = ConfigDocument.from_text(
                target_path,
                current_text,
                exists=True,
                encoding=encoding,
                strict=False,
            )
        except (UnicodeDecodeError, ConfigError):
            current_text = ""
            current_decode_failed = True
            current_doc = None
            issues.append(
                _issue(
                    "current_config_unreadable",
                    "warning",
                    "Current configuration cannot be decoded or parsed; the restore diff is "
                    "unavailable and the file will be replaced.",
                    field="target",
                )
            )

    recovery_check = check_recovery(paths, target_path, cleanup=False, settings=settings)
    if recovery_check.status == "recovery_required":
        issues.append(
            _issue(
                "recovery_pending",
                "warning",
                "A previous configuration/state transition requires recovery; this confirmed "
                "restore will complete it.",
            )
        )
    elif recovery_check.status in ("cleared_old", "cleared_new"):
        issues.append(
            _issue(
                "recovery_marker_present",
                "warning",
                "A recovery marker is present; it will be cleared only after a successful restore.",
            )
        )

    config_same = target_snapshot.exists and target_snapshot.data == backup_bytes
    current_state_bytes = state_snapshot.data if state_snapshot.exists else None
    if (
        recovery_check.status != "none"
        and _state_problem(state_snapshot, target_path) is not None
        and not (state_present is None and config_same)
    ):
        raise StateError(
            "Current ownership state cannot be safely overwritten; refusing to restore. "
            f"{_restore_guidance(restorable_available=False, state_blocked=True)}"
        )
    if state_present is True:
        state_same = (
            state_bytes is not None and state_snapshot.exists and current_state_bytes == state_bytes
        )
    elif state_present is False:
        state_same = not state_snapshot.exists
    else:
        state_same = True

    if state_present is None:
        if config_same:
            issues.append(
                _issue(
                    "legacy_state_unknown",
                    "warning",
                    "Backup manifest has no ownership-state marker; ownership is not proven and "
                    "the current ownership state will be left unchanged for this no-op restore.",
                    field="backup",
                )
            )
        else:
            if state_snapshot.exists:
                problem = validate_state_bytes(state_snapshot.data, target=target_path)
                if problem is not None:
                    raise StateError(
                        f"Current ownership state cannot be safely reset ({problem}); "
                        "refusing to restore"
                    )
            issues.append(
                _issue(
                    "legacy_state_reset",
                    "warning",
                    "Backup manifest has no ownership-state marker; ownership is not proven. "
                    "Restoring this document will reset ownership by removing the current "
                    "ownership state; the ownership will be reset and the original "
                    "configuration and ownership state are preserved in a pre-restore "
                    "safety backup.",
                    field="state",
                )
            )
    elif state_present is True and config_same and not state_same:
        issues.append(
            _issue(
                "state_divergence",
                "warning",
                "Configuration already matches the backup, but its ownership state differs; "
                "restoring will replace ownership state before success is reported.",
                field="state",
            )
        )
    elif state_present is False and config_same and not state_same:
        issues.append(
            _issue(
                "state_divergence",
                "warning",
                "Configuration already matches the backup, but the current ownership state "
                "differs from the backup; restoring will remove ownership state.",
                field="state",
            )
        )

    no_change = config_same and state_same
    if no_change:
        redacted_diff = ""
    elif current_decode_failed:
        redacted_diff = safe_diff_unavailable(target_path)
    else:
        current_state, _ = state_store.load_bytes(
            state_snapshot.data if state_snapshot.exists else None,
            exists=state_snapshot.exists,
        )
        if state_present is True and state_bytes is not None:
            backup_state, _ = state_store.load_bytes(state_bytes, exists=True)
        else:
            backup_state, _ = state_store.load_bytes(None, exists=False)
        old_managed = (
            confirmed_managed_variants(current_doc, current_state)
            if current_doc is not None
            else {}
        )
        new_managed = (
            confirmed_managed_variants(backup_doc, backup_state)
            if state_present is True and state_bytes is not None
            else {}
        )
        redacted_diff = make_redacted_diff_with_ownership(
            current_text,
            backup_text,
            target_path,
            old_managed=old_managed,
            new_managed=new_managed,
        )

    warning = "Restoring this backup replaces the entire OpenCode configuration file."
    issues.insert(
        0,
        _issue(
            "replaces_configuration",
            "warning",
            warning,
            field="target",
        ),
    )

    identity_payload = {
        "target": normalize_target_path(target_path),
        "name": info.name,
        "manifest_sha256": manifest_sha,
        "backup_sha256": backup_sha,
        "state_sha256": state_sha,
        "state_present": state_present,
        "target_version": _version_payload(target_version),
        "settings_version": _version_payload(settings_version),
        "state_version": _version_payload(state_version),
    }
    prepared_id = sha256_bytes(
        json.dumps(
            identity_payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    )
    return PreparedRestore(
        prepared_id=prepared_id,
        target=target_path,
        name=info.name,
        manifest_sha256=manifest_sha,
        backup_sha256=backup_sha,
        state_sha256=state_sha,
        state_present=state_present,
        target_version=target_version,
        settings_version=settings_version,
        state_version=state_version,
        redacted_diff=redacted_diff,
        issues=tuple(issues),
        no_change=no_change,
        warning=warning,
        _backup_bytes=backup_bytes,
        _state_bytes=state_bytes,
        _settings=settings,
        _paths=paths,
        _target_snapshot=target_snapshot,
        _state_snapshot=state_snapshot,
    )


def _restore_stale(message: str) -> CommitResult:
    safe_message = safe_display_text(message)
    error = PlanChanged(safe_message)
    return CommitResult(
        status="stale",
        exit_code=1,
        issues=(_issue("plan_changed", "error", safe_message),),
        _error=error,
    )


def apply_restore(prepared: PreparedRestore, *, confirmed_id: str) -> CommitResult:
    """Apply a confirmed PreparedRestore under the target lock after re-verifying inputs."""
    if confirmed_id != prepared.prepared_id:
        return _restore_stale("Restore confirmation does not match the prepared restore")
    target_path = Path(prepared.target)
    settings = prepared._settings
    paths = prepared._paths
    settings_path = _effective_settings_path(None, prepared.settings_version)
    validate_target_path(
        target_path,
        paths,
        settings=settings,
        settings_path=settings_path,
    )
    manager = _backup_manager(settings, paths, target_path)
    try:
        lock = FileLock(
            paths.lock_file_for_target(target_path),
            timeout=settings.lock_timeout_seconds,
        )
        with lock:
            try:
                current_settings = FileVersion.from_path(
                    Path(prepared.settings_version.normalized_path)
                )
            except Exception as exc:
                return _restore_stale(f"Settings file changed or became unreadable: {exc}")
            if current_settings != prepared.settings_version:
                return _restore_stale(
                    "Settings file changed after restore preview; prepare a new restore"
                )
            try:
                current_target = take_snapshot(target_path)
            except Exception as exc:
                return _restore_stale(
                    f"Configuration {target_path} changed or became unreadable: {exc}"
                )
            if FileVersion.from_snapshot(target_path, current_target) != prepared.target_version:
                return _restore_stale(
                    "Configuration changed after restore preview; prepare a new restore"
                )
            state_store = StateStore(paths, target_path)
            try:
                current_state = take_snapshot(state_store.path)
            except Exception as exc:
                return _restore_stale(
                    f"Ownership state {state_store.path} changed or became unreadable: {exc}"
                )
            if FileVersion.from_snapshot(state_store.path, current_state) != prepared.state_version:
                return _restore_stale(
                    "Ownership state changed after restore preview; prepare a new restore"
                )
            try:
                info = manager.resolve(prepared.name)
            except BackupError as exc:
                return _restore_stale(
                    f"Selected backup {prepared.name} is no longer available: {exc}"
                )
            if info.name != prepared.name:
                return _restore_stale(
                    "Selected backup changed after restore preview; prepare a new restore"
                )
            try:
                manifest_bytes = info.meta_path.read_bytes()
            except OSError as exc:
                return _restore_stale(f"Cannot read backup manifest for {prepared.name}: {exc}")
            if sha256_bytes(manifest_bytes) != prepared.manifest_sha256:
                return _restore_stale(
                    "Backup manifest changed after restore preview; prepare a new restore"
                )
            try:
                backup_bytes, verified_state, _backup_doc = manager.verify_restorable(info)
            except BackupError as exc:
                return _restore_stale(
                    f"Selected backup changed or became corrupt after preview: {exc}"
                )
            if sha256_bytes(backup_bytes) != prepared.backup_sha256:
                return _restore_stale(
                    "Selected backup changed after restore preview; prepare a new restore"
                )
            state_present = info.state_present if isinstance(info.state_present, bool) else None
            if state_present != prepared.state_present:
                return _restore_stale(
                    "Selected backup state metadata changed after restore preview; "
                    "prepare a new restore"
                )
            verified_state_sha = (
                sha256_bytes(verified_state) if verified_state is not None else None
            )
            if verified_state_sha != prepared.state_sha256:
                return _restore_stale(
                    "Selected backup ownership state changed after restore preview; "
                    "prepare a new restore"
                )
            if prepared.no_change:
                return CommitResult(
                    status="no_changes",
                    applied=False,
                    exit_code=0,
                    issues=prepared.issues,
                )
            if state_present is True:
                state_after: bytes | None = verified_state
            elif state_present is False:
                state_after = None
            else:
                # Legacy restore of a different document resets ownership state.
                state_after = None
            result = commit_pair(
                target_path,
                current_target,
                backup_bytes,
                current_state,
                state_after,
                paths=paths,
                manager=manager,
                reason="pre-restore",
                allow_existing_recovery=True,
                defer_prune=True,
                backup_state_only=True,
                lock_timeout=settings.lock_timeout_seconds,
                settings_path=settings_path,
                settings_version=prepared.settings_version,
            )
            if result.status == "applied" and result.backup_name is not None:
                backup_name_for_prune = result.backup_name
                marker_file = recovery_marker_path(paths, target_path)
                if marker_file.exists():
                    result = replace(
                        result,
                        issues=tuple(result.issues)
                        + (
                            _issue(
                                "prune_skipped",
                                "warning",
                                "Backup cleanup was skipped while a recovery marker remains.",
                                field="backup",
                            ),
                        ),
                    )
                else:
                    try:
                        with _backup_dir_lock(
                            paths, manager.directory, settings.lock_timeout_seconds
                        ):
                            manager.prune(protected={backup_name_for_prune})
                    except Exception as exc:
                        result = replace(
                            result,
                            issues=tuple(result.issues)
                            + (
                                _issue(
                                    "prune_failed",
                                    "warning",
                                    f"Backup maintenance failed after successful restore: {exc}",
                                    field="backup",
                                ),
                            ),
                        )
            return replace(
                result,
                issues=tuple(prepared.issues) + tuple(result.issues),
            )
    except LockError as exc:
        return CommitResult(
            status="failed",
            exit_code=1,
            issues=(_issue("lock_error", "error", str(exc)),),
            _error=exc,
        )


def _ensure_version(path: Path, expected: FileVersion, what: str) -> None:
    try:
        current = FileVersion.from_path(path)
    except Exception as exc:
        raise PlanChanged(f"{what} {path} changed or became unreadable: {exc}") from None
    if current != expected:
        raise PlanChanged(
            f"{what} {path} was modified by another process during the update; "
            "aborting without writing"
        )


def _ensure_snapshot(path: Path, expected: FileSnapshot, what: str) -> FileSnapshot:
    try:
        current = take_snapshot(path)
    except Exception as exc:
        raise PlanChanged(f"{what} {path} changed or became unreadable: {exc}") from None
    if not _snapshot_matches(current, expected):
        raise PlanChanged(
            f"{what} {path} was modified by another process during the update; "
            "aborting without writing"
        )
    return current


def _ensure_target_matches(
    path: Path, expected_snapshot: FileSnapshot | None, expected_bytes: bytes | None, what: str
) -> None:
    try:
        current = take_snapshot(path)
    except Exception as exc:
        raise PlanChanged(f"{what} {path} changed or became unreadable: {exc}") from None
    if expected_snapshot is not None:
        matches = _snapshot_matches(current, expected_snapshot)
    else:
        matches = _matches_bytes(current, expected_bytes)
    if not matches:
        raise PlanChanged(
            f"{what} {path} was modified by another process during the update; "
            "aborting without writing"
        )


def _remove_state_checked(
    state_path: Path,
    expected_state: FileSnapshot,
    target_path: Path,
    *,
    expected_target_snapshot: FileSnapshot | None,
    expected_target_bytes: bytes | None,
) -> None:
    _ensure_snapshot(state_path, expected_state, "Ownership state")
    if expected_target_snapshot is not None or expected_target_bytes is not None:
        _ensure_target_matches(
            target_path,
            expected_target_snapshot,
            expected_target_bytes,
            "Configuration",
        )
    try:
        state_path.unlink()
    except FileNotFoundError:
        if expected_state.exists:
            raise StateError(f"Ownership state {state_path} disappeared before deletion") from None
    except OSError as exc:
        raise StateError(f"Cannot remove ownership state {state_path}: {exc}") from None
    if os.name != "nt":
        try:
            dir_fd = os.open(state_path.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass


def _clear_marker_best_effort(path: Path) -> list[Issue]:
    if not path.exists():
        return []
    try:
        _remove_marker(path)
    except StateError as exc:
        return [_issue("marker_cleanup", "warning", str(exc))]
    return []


def _update_last_target(paths: AppPaths, target: Path) -> list[Issue]:
    last_store = LastTargetStore(paths)
    try:
        saved = last_store.load()
        if saved is not None and normalize_target_path(saved) == normalize_target_path(target):
            return []
        last_store.save(target)
    except Exception:
        return [
            _issue(
                "last_target_failed",
                "warning",
                "Could not remember the last target; future runs may need to select the "
                "configuration explicitly.",
                field="state",
            )
        ]
    return []


def _backup_verified(
    manager: BackupManager,
    before: FileSnapshot,
    state_before: FileSnapshot,
    *,
    target: Path,
    reason: str,
) -> BackupInfo:
    state_data = state_before.data if state_before.exists else None
    info, _created = manager.create(
        before.data,
        target_path=str(target),
        reason=reason,
        state_data=state_data,
        refresh_duplicate_state=False,
        prune=False,
    )
    verified = manager.verify(info)
    if verified != before.data:
        raise BackupError(
            f"Backup {info.name} verification returned unexpected configuration bytes"
        )
    verified_state = manager.verify_state(info)
    if verified_state != state_data:
        raise BackupError(f"Backup {info.name} verification returned unexpected ownership state")
    # Re-read the manifest once more so a concurrent target/schema/state change is caught
    # before the working pair is touched.
    if manager.verify(info) != before.data:
        raise BackupError(
            f"Backup {info.name} verification returned unexpected configuration bytes"
        )
    if manager.verify_state(info) != state_data:
        raise BackupError(f"Backup {info.name} verification returned unexpected ownership state")
    return info


def _prune_after_success(
    paths: AppPaths,
    manager: BackupManager,
    lock_timeout: float,
    protected: set[str],
) -> list[Issue]:
    try:
        with _backup_dir_lock(paths, manager.directory, lock_timeout):
            manager.prune(protected=protected)
    except Exception as exc:
        return [
            _issue(
                "prune_failed",
                "warning",
                f"Backup maintenance failed after successful operation: {exc}",
                field="backup",
            )
        ]
    return []


def commit_pair(
    target: Path,
    before: FileSnapshot,
    after: bytes,
    state_before: FileSnapshot,
    state_after: bytes | None,
    *,
    paths: AppPaths,
    manager: BackupManager,
    reason: str,
    allow_existing_recovery: bool = False,
    defer_prune: bool = False,
    backup_state_only: bool = False,
    lock_timeout: float = 10.0,
    settings_path: Path | None = None,
    settings_version: FileVersion | None = None,
    settings: Settings | None = None,
) -> CommitResult:
    """Commit config and ownership state as one protected pair under an existing lock.

    ``state_after=None`` means the ownership state must be explicitly absent after the
    commit. Returns a structured ``CommitResult``; low-level errors are attached as a
    private error so CLI adapters can preserve their historical exception behavior.
    An explicit confirmed restore may pass ``allow_existing_recovery=True`` to proceed
    from a pending recovery marker; the old marker is preserved until the new pair is
    verified.
    """
    target_path = Path(target)
    settings_path = _effective_settings_path(settings_path, settings_version)
    validate_target_path(
        target_path,
        paths,
        settings=settings,
        settings_path=settings_path,
    )
    state_store = StateStore(paths, target_path)
    state_path = state_store.path
    marker_file = recovery_marker_path(paths, target_path)
    marker_existed = marker_file.exists()
    preserve_marker = marker_existed and allow_existing_recovery

    if not preserve_marker:
        check = check_recovery(paths, target_path, cleanup=True, settings=settings)
        if check.status == "recovery_required":
            message = check.message or "Recovery is required before updating this target"
            return CommitResult(
                status="recovery_required",
                exit_code=1,
                backup_name=check.backup_name,
                issues=check.issues,
                _error=RecoveryRequiredError(message),
            )

    try:
        current_target = take_snapshot(target_path)
        current_state = take_snapshot(state_path)
    except Exception as exc:
        input_error = TransactionError(f"Cannot verify update inputs: {exc}")
        return CommitResult(
            status="failed",
            exit_code=1,
            issues=(_issue("input_error", "error", str(input_error)),),
            _error=input_error,
        )
    if not _snapshot_matches(current_target, before) or not _snapshot_matches(
        current_state, state_before
    ):
        stale_error = PlanChanged(
            f"Configuration or ownership state for {target_path} was modified by another "
            "process during the update; aborting without writing"
        )
        return CommitResult(
            status="stale",
            exit_code=1,
            issues=(_issue("plan_changed", "error", str(stale_error)),),
            _error=stale_error,
        )
    if settings_path is not None and settings_version is not None:
        try:
            _ensure_version(Path(settings_path), settings_version, "Settings file")
        except PlanChanged as exc:
            return CommitResult(
                status="stale",
                exit_code=1,
                issues=(_issue("plan_changed", "error", str(exc)),),
                _error=exc,
            )

    config_changed = (not before.exists and bool(after)) or (before.exists and before.data != after)
    if state_after is None:
        state_changed = state_before.exists
    else:
        state_changed = (not state_before.exists) or state_before.data != state_after

    if not config_changed and not state_changed:
        return CommitResult(status="no_changes", applied=False, exit_code=0)

    if state_changed and state_before.exists:
        state_problem = validate_state_bytes(state_before.data, target=target_path)
        if state_problem is not None:
            state_problem_error = StateError(
                f"Ownership state {state_path} cannot be safely overwritten ({state_problem}); "
                "refusing to update"
            )
            return CommitResult(
                status="failed",
                exit_code=1,
                issues=(_issue("state_untrusted", "error", str(state_problem_error)),),
                _error=state_problem_error,
            )

    backup_name: str | None = None
    backup_info: BackupInfo | None = None
    if before.exists and (config_changed or (backup_state_only and state_changed)):
        try:
            with _backup_dir_lock(paths, manager.directory, lock_timeout):
                backup_info = _backup_verified(
                    manager,
                    before,
                    state_before,
                    target=target_path,
                    reason=reason,
                )
                backup_name = backup_info.name
        except ToolError as exc:
            return CommitResult(
                status="failed",
                exit_code=1,
                issues=(_issue("backup_error", "error", str(exc)),),
                _error=exc,
            )

    # Re-check all inputs after the backup and immediately before the first write.
    try:
        latest_target = take_snapshot(target_path)
        latest_state = take_snapshot(state_path)
    except Exception as exc:
        input_error = TransactionError(f"Cannot verify update inputs after backup: {exc}")
        return CommitResult(
            status="failed",
            exit_code=1,
            backup_name=backup_name,
            issues=(_issue("input_error", "error", str(input_error)),),
            _error=input_error,
        )
    post_backup_error: PlanChanged | None = None
    if not _snapshot_matches(latest_target, before) or not _snapshot_matches(
        latest_state, state_before
    ):
        post_backup_error = PlanChanged(
            f"Configuration or ownership state for {target_path} was modified by another "
            "process during backup; aborting without writing"
        )
    elif settings_path is not None and settings_version is not None:
        try:
            _ensure_version(Path(settings_path), settings_version, "Settings file")
        except PlanChanged as exc:
            post_backup_error = exc
    if post_backup_error is not None:
        return CommitResult(
            status="stale",
            exit_code=1,
            backup_name=backup_name,
            issues=(_issue("plan_changed", "error", str(post_backup_error)),),
            _error=post_backup_error,
        )
    if backup_info is not None:
        state_data = state_before.data if state_before.exists else None
        try:
            verified_backup = manager.verify(backup_info)
            verified_backup_state = manager.verify_state(backup_info)
        except ToolError as exc:
            return CommitResult(
                status="failed",
                exit_code=1,
                backup_name=backup_name,
                issues=(_issue("backup_error", "error", str(exc)),),
                _error=exc,
            )
        if verified_backup != before.data or verified_backup_state != state_data:
            backup_error = BackupError(
                f"Backup {backup_info.name} changed or no longer matches the working pair"
            )
            return CommitResult(
                status="failed",
                exit_code=1,
                backup_name=backup_name,
                issues=(_issue("backup_error", "error", str(backup_error)),),
                _error=backup_error,
            )

    marker_needed = config_changed and state_changed and not preserve_marker
    marker = _Marker(
        target_id=target_id(target_path),
        operation=reason,
        backup_name=backup_name,
        config_before=_version_from_snapshot(before),
        config_after=_version_from_bytes(after),
        state_before=_version_from_snapshot(state_before),
        state_after=_version_from_bytes(state_after),
    )
    if marker_needed:
        try:
            _write_marker(paths, target_path, marker)
        except StateError as exc:
            return CommitResult(
                status="failed",
                exit_code=1,
                backup_name=backup_name,
                issues=(_issue("marker_error", "error", str(exc)),),
                _error=exc,
            )

    def ensure_settings_unchanged() -> None:
        if settings_path is not None and settings_version is not None:
            _ensure_version(Path(settings_path), settings_version, "Settings file")

    def guard_state_before_config_replace() -> None:
        _ensure_snapshot(state_path, state_before, "Ownership state")
        ensure_settings_unchanged()

    config_replace_state = "not_started"

    def mark_config_replace_attempt() -> None:
        nonlocal config_replace_state
        if config_replace_state == "not_started":
            config_replace_state = "unknown"
        guard_state_before_config_replace()

    def mark_config_replaced() -> None:
        nonlocal config_replace_state
        config_replace_state = "confirmed"

    config_error: Exception | None = None
    if config_changed:
        try:
            atomic_write_bytes(
                target_path,
                after,
                expected=before,
                before_replace=mark_config_replace_attempt,
                on_replaced=mark_config_replaced,
            )
            if config_replace_state == "not_started":
                config_replace_state = "confirmed"
        except Exception as exc:
            config_error = exc

    state_error: Exception | None = None
    if config_error is None and state_changed:
        try:
            if state_after is None:
                _remove_state_checked(
                    state_path,
                    state_before,
                    target_path,
                    expected_target_snapshot=None if config_changed else before,
                    expected_target_bytes=after if config_changed else None,
                )
            else:
                if config_changed:

                    def guard_config_after_replace() -> None:
                        _ensure_target_matches(target_path, None, after, "Configuration")

                    guard = guard_config_after_replace
                else:

                    def guard_config_unchanged() -> None:
                        _ensure_target_matches(target_path, before, None, "Configuration")
                        ensure_settings_unchanged()

                    guard = guard_config_unchanged
                state_store.write_prepared_bytes(
                    state_after,
                    expected=state_before,
                    before_replace=guard,
                )
        except Exception as exc:
            state_error = exc

    try:
        final_target = take_snapshot(target_path)
        final_state = take_snapshot(state_path)
    except Exception as exc:
        message = (
            f"Cannot verify configuration/state pair after writing ({exc}); recovery is required."
        )
        return CommitResult(
            status="recovery_required",
            exit_code=1,
            backup_name=backup_name,
            issues=(_issue("recovery_required", "error", message),),
            _error=StateError(message),
        )

    target_new = _matches_bytes(
        final_target,
        after if config_changed else (before.data if before.exists else None),
    )
    state_new = _matches_bytes(
        final_state,
        state_after if state_changed else (state_before.data if state_before.exists else None),
    )
    target_old = _snapshot_matches(final_target, before)
    state_old = _snapshot_matches(final_state, state_before)

    if target_new and state_new:
        warnings = (
            list(_clear_marker_best_effort(marker_file))
            if (marker_needed or preserve_marker)
            else []
        )
        warnings.extend(_update_last_target(paths, target_path))
        if not defer_prune and backup_name is not None:
            if marker_file.exists():
                warnings.append(
                    _issue(
                        "prune_skipped",
                        "warning",
                        "Backup cleanup was skipped while a recovery marker remains.",
                        field="backup",
                    )
                )
            else:
                warnings.extend(_prune_after_success(paths, manager, lock_timeout, {backup_name}))
        return CommitResult(
            status="applied",
            applied=True,
            exit_code=0,
            backup_name=backup_name,
            issues=tuple(warnings),
            config_written=config_changed,
            state_written=state_changed,
        )

    if target_old and state_old:
        if config_replace_state == "unknown":
            message = (
                "Configuration replacement outcome is unknown and the files match the old pair; "
                "preserving the marker for explicit recovery."
            )
            return CommitResult(
                status="recovery_required",
                exit_code=1,
                backup_name=backup_name,
                issues=(_issue("recovery_required", "error", message),),
                _error=TransactionError(message),
            )
        warnings = _clear_marker_best_effort(marker_file) if marker_needed else []
        failed_error: Exception = (
            config_error
            or state_error
            or TransactionError(
                f"Update for {target_path} did not change the configuration or ownership state"
            )
        )
        return CommitResult(
            status="failed",
            exit_code=1,
            backup_name=backup_name,
            issues=tuple(warnings) + (_issue("commit_failed", "error", str(failed_error)),),
            _error=failed_error,
        )

    own_config_replaced = config_changed and config_replace_state == "confirmed"
    if own_config_replaced and state_changed and target_new and state_old:
        # Configuration was replaced by this commit, ownership state was not. Roll back only
        # while the configuration still matches our replacement and the state is unchanged.
        rollback_error: Exception | None = None

        def guard_rollback_pair() -> None:
            _ensure_target_matches(target_path, None, after, "Configuration")
            _ensure_snapshot(state_path, state_before, "Ownership state")
            ensure_settings_unchanged()

        try:
            guard_rollback_pair()
            if before.exists:
                expected_target = take_snapshot(target_path)
                atomic_write_bytes(
                    target_path,
                    before.data,
                    expected=expected_target,
                    before_replace=guard_rollback_pair,
                )
            else:
                # A created target has no verified pre-update backup copy, so it must be
                # preserved together with the recovery marker instead of being deleted.
                raise TransactionError(
                    "created configuration has no verified backup copy; rollback skipped"
                )
            verify_target = take_snapshot(target_path)
            verify_state = take_snapshot(state_path)
            if not (
                _snapshot_matches(verify_target, before)
                and _snapshot_matches(verify_state, state_before)
            ):
                raise TransactionError("rollback verification failed")
        except Exception as exc:
            rollback_error = exc
        if rollback_error is None:
            warnings = _clear_marker_best_effort(marker_file) if marker_needed else []
            rolled_back_error: Exception = (
                state_error
                or config_error
                or TransactionError(
                    "ownership state could not be written; configuration was rolled back"
                )
            )
            return CommitResult(
                status="failed",
                exit_code=1,
                backup_name=backup_name,
                issues=tuple(warnings)
                + (_issue("commit_failed", "error", str(rolled_back_error)),),
                _error=rolled_back_error,
            )
        backup_note = (
            " The original configuration bytes are preserved in the pre-update backup."
            if before.exists
            else ""
        )
        message = (
            "State could not be saved and automatic rollback of the configuration failed "
            f"({rollback_error}). External changes were left untouched.{backup_note}"
        )
        return CommitResult(
            status="recovery_required",
            exit_code=1,
            backup_name=backup_name,
            issues=(_issue("recovery_required", "error", message),),
            _error=StateError(message),
        )

    # Mixed or unknown pair: preserve all files and keep the marker for explicit recovery.
    backup_note = f" Verified backup: {backup_name}." if backup_name else ""
    detail = state_error or config_error
    detail_text = f" ({detail})" if detail is not None else ""
    message = (
        "Configuration/ownership state pair is inconsistent after writing"
        f"{detail_text}; automatic rollback was skipped to preserve external changes."
        f"{backup_note} Recovery is required."
    )
    recovery_error: Exception = (
        StateError(message)
        if (state_changed or state_error is not None)
        else TransactionError(message)
    )
    return CommitResult(
        status="recovery_required",
        exit_code=1,
        backup_name=backup_name,
        issues=(_issue("recovery_required", "error", message),),
        _error=recovery_error,
    )
