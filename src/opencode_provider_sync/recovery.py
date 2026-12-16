"""Protected pair commit protocol and crash-recovery marker for config/state."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import transaction
from .backup import BackupManager
from .errors import (
    BackupError,
    PlanChanged,
    StateError,
    ToolError,
    TransactionError,
)
from .logging_utils import redact_secrets_text
from .paths import AppPaths, target_id
from .services import Issue
from .state import LastTargetStore, StateStore, validate_state_bytes
from .transaction import FileSnapshot, sha256_bytes, take_snapshot

MARKER_SCHEMA = 1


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


def _issue(code: str, severity: str, message: str) -> Issue:
    return Issue(
        code=code,
        severity=severity,
        message=redact_secrets_text(message),
        field="recovery",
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
        backup_name=backup_name,
        issues=(_issue("recovery_required", "error", message),),
        message=redact_secrets_text(message),
    )


def check_recovery(paths: AppPaths, target: Path | str, *, cleanup: bool = True) -> RecoveryCheck:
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
    backup_note = f" Verified backup: {marker.backup_name}." if marker.backup_name else ""
    message = (
        f"Recovery required: configuration/state pair for {target_path} does not match "
        f"the old or new state recorded in {marker_file.name}; refusing to update.{backup_note} "
        "Restore a verified backup or explicitly accept the current file before updating."
    )
    return _recovery_required_check(marker_file, message, backup_name=marker.backup_name)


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


def _update_last_target(paths: AppPaths, target: Path) -> None:
    try:
        last_store = LastTargetStore(paths)
        if last_store.load() != str(target):
            last_store.save(target)
    except Exception:  # pragma: no cover - convenience only
        return


def _backup_verified(
    manager: BackupManager,
    before: FileSnapshot,
    state_before: FileSnapshot,
    *,
    target: Path,
    reason: str,
) -> tuple[str, list[Issue]]:
    state_data = state_before.data if state_before.exists else None
    info, _created = manager.create(
        before.data,
        target_path=str(target),
        reason=reason,
        state_data=state_data,
    )
    verified = manager.verify(info)
    if verified != before.data:
        raise BackupError(
            f"Backup {info.name} verification returned unexpected configuration bytes"
        )
    verified_state = manager.verify_state(info)
    if verified_state != state_data:
        raise BackupError(f"Backup {info.name} verification returned unexpected ownership state")
    return info.name, []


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
) -> CommitResult:
    """Commit config and ownership state as one protected pair under an existing lock.

    ``state_after=None`` means the ownership state must be explicitly absent after the
    commit. Returns a structured ``CommitResult``; low-level errors are attached as a
    private error so CLI adapters can preserve their historical exception behavior.
    """
    target_path = Path(target)
    state_store = StateStore(paths, target_path)
    state_path = state_store.path
    marker_file = recovery_marker_path(paths, target_path)

    check = check_recovery(paths, target_path, cleanup=True)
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
    if config_changed and before.exists:
        try:
            backup_name, _ = _backup_verified(
                manager,
                before,
                state_before,
                target=target_path,
                reason=reason,
            )
        except ToolError as exc:
            return CommitResult(
                status="failed",
                exit_code=1,
                issues=(_issue("backup_error", "error", str(exc)),),
                _error=exc,
            )

    marker_needed = config_changed and state_changed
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

    def guard_state_before_config_replace() -> None:
        if state_changed:
            _ensure_snapshot(state_path, state_before, "Ownership state")

    config_error: Exception | None = None
    if config_changed:
        try:
            atomic_write_bytes(
                target_path,
                after,
                expected=before,
                before_replace=(guard_state_before_config_replace if state_changed else None),
            )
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
        warnings = _clear_marker_best_effort(marker_file) if marker_needed else []
        _update_last_target(paths, target_path)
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

    if config_changed and state_changed and target_new and state_old:
        # Configuration was replaced, ownership state was not. Roll back only when
        # the configuration bytes still exactly match what this commit wrote.
        rollback_error: Exception | None = None
        try:
            if before.exists:
                atomic_write_bytes(
                    target_path,
                    before.data,
                    expected=final_target,
                )
            else:
                current_before_unlink = take_snapshot(target_path)
                if not _matches_bytes(current_before_unlink, after):
                    raise TransactionError(
                        "created configuration was modified externally; rollback skipped"
                    )
                target_path.unlink()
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
            warnings = _clear_marker_best_effort(marker_file)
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
