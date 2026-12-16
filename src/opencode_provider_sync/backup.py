"""Timestamped backups with SHA-256 manifests, retention and integrity checks."""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import tempfile
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from . import __version__
from .errors import BackupError
from .paths import normalize_target_path
from .transaction import sha256_bytes

BACKUP_SCHEMA = 1
_SAFE_STEM_RE = re.compile(r"[^A-Za-z0-9._-]+")
_META_SUFFIX = ".meta.json"


@dataclass(frozen=True)
class BackupInfo:
    name: str
    path: Path
    meta_path: Path
    created_at: str
    size: int
    sha256: str
    reason: str
    target: str
    state_sha256: str | None = None
    state_present: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "path": str(self.path),
            "created_at": self.created_at,
            "size": self.size,
            "sha256": self.sha256,
            "reason": self.reason,
            "target": self.target,
        }


class BackupManager:
    def __init__(
        self,
        directory: Path,
        *,
        keep: int = 10,
        now_fn: Callable[[], datetime] | None = None,
        target_path: str | os.PathLike[str] | None = None,
    ) -> None:
        self.directory = directory
        self.keep = max(1, int(keep))
        self._now = now_fn or (lambda: datetime.now().astimezone())
        self.target_path = normalize_target_path(target_path) if target_path is not None else None

    def _meta_path(self, backup_path: Path) -> Path:
        return backup_path.with_name(backup_path.name + _META_SUFFIX)

    def _ensure_dir(self) -> None:
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            if os.name != "nt":
                try:
                    os.chmod(self.directory, 0o700)
                except OSError:
                    pass
        except OSError as exc:
            raise BackupError(f"Cannot create backup directory {self.directory}: {exc}") from None

    def _atomic_write(self, path: Path, data: bytes) -> None:
        tmp_path: str | None = None
        try:
            fd, tmp_path = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(data)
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
            raise BackupError(f"Cannot write {path}: {exc}") from None

    def list_backups(self) -> list[BackupInfo]:
        if not self.directory.is_dir():
            return []
        infos: list[BackupInfo] = []
        for meta_path in sorted(self.directory.glob("*" + _META_SUFFIX)):
            backup_path = meta_path.with_name(meta_path.name[: -len(_META_SUFFIX)])
            if not backup_path.is_file() or backup_path.name.startswith("."):
                continue
            try:
                data = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError, UnicodeDecodeError):
                continue
            if not isinstance(data, dict) or data.get("schema") != BACKUP_SCHEMA:
                continue
            created_at = data.get("created_at")
            size = data.get("size")
            digest = data.get("sha256")
            reason = data.get("reason")
            target = data.get("target")
            state_sha = data.get("state_sha256")
            state_present_raw = data.get("state_present")
            state_present = state_present_raw if isinstance(state_present_raw, bool) else None
            if not (
                isinstance(created_at, str)
                and isinstance(size, int)
                and not isinstance(size, bool)
                and isinstance(digest, str)
                and isinstance(reason, str)
                and isinstance(target, str)
            ):
                continue
            # A custom backups.dir may be shared by several configuration targets.
            # Never list, resolve, restore or prune another target's backups.
            if self.target_path is not None and normalize_target_path(target) != self.target_path:
                continue
            infos.append(
                BackupInfo(
                    name=backup_path.name,
                    path=backup_path,
                    meta_path=meta_path,
                    created_at=created_at,
                    size=size,
                    sha256=digest,
                    reason=reason,
                    target=target,
                    state_sha256=state_sha if isinstance(state_sha, str) else None,
                    state_present=state_present,
                )
            )
        infos.sort(key=self._sort_key, reverse=True)
        return infos

    @staticmethod
    def _sort_key(info: BackupInfo) -> tuple[float, str]:
        try:
            timestamp = datetime.fromisoformat(info.created_at).timestamp()
        except (TypeError, ValueError, OverflowError):
            timestamp = 0.0
        return (timestamp, info.name)

    def create(
        self,
        data: bytes,
        *,
        target_path: str,
        reason: str,
        state_data: bytes | None = None,
        refresh_duplicate_state: bool = True,
        prune: bool = True,
    ) -> tuple[BackupInfo, bool]:
        """Create a backup. Returns ``(info, created)``; skips identical latest content.

        ``state_data`` (ownership state bytes, if any) is stored in the manifest so
        restoring a backup can restore matching ownership information. When only the
        state snapshot changed for identical configuration bytes, the latest manifest
        is refreshed in place by default (historical behavior); callers that must not
        mutate an existing copy (manual backup) can pass ``refresh_duplicate_state=False``
        to create a separate copy instead. ``prune=False`` defers retention until a
        caller confirms a protected operation succeeded.
        """
        digest = sha256_bytes(data)
        state_digest = sha256_bytes(state_data) if state_data is not None else None
        state_present = state_data is not None
        existing = self.list_backups()
        if existing:
            latest = existing[0]
            if latest.sha256 == digest and latest.size == len(data) and latest.path.is_file():
                try:
                    same_content = latest.path.read_bytes() == data
                except OSError:
                    same_content = False
                if same_content:
                    same_state = (
                        latest.state_sha256 == state_digest
                        and latest.state_present == state_present
                    )
                    if same_state:
                        return latest, False
                    if refresh_duplicate_state:
                        # Refresh the ownership state snapshot in place (legacy dedupe).
                        try:
                            existing_meta = json.loads(latest.meta_path.read_text(encoding="utf-8"))
                        except (OSError, ValueError, UnicodeDecodeError) as exc:
                            raise BackupError(
                                f"Cannot read backup manifest for {latest.name}: {exc}"
                            ) from None
                        if not isinstance(existing_meta, dict):
                            raise BackupError(f"Backup manifest for {latest.name} is invalid")
                        existing_meta["state_present"] = state_present
                        if state_data is None:
                            existing_meta.pop("state_sha256", None)
                            existing_meta.pop("state_b64", None)
                        else:
                            existing_meta["state_sha256"] = state_digest
                            existing_meta["state_b64"] = base64.b64encode(state_data).decode(
                                "ascii"
                            )
                        self._atomic_write(
                            latest.meta_path,
                            (json.dumps(existing_meta, ensure_ascii=False, indent=2) + "\n").encode(
                                "utf-8"
                            ),
                        )
                        latest = BackupInfo(
                            name=latest.name,
                            path=latest.path,
                            meta_path=latest.meta_path,
                            created_at=latest.created_at,
                            size=latest.size,
                            sha256=latest.sha256,
                            reason=latest.reason,
                            target=latest.target,
                            state_sha256=state_digest,
                            state_present=state_present,
                        )
                        return latest, False
                    # Otherwise fall through and create a separate copy without touching
                    # the existing manifest/state snapshot.
        self._ensure_dir()
        now = self._now()
        target = Path(target_path)
        stem = _SAFE_STEM_RE.sub("-", target.stem).strip("-") or "opencode"
        extension = target.suffix if target.suffix in (".json", ".jsonc") else ".json"
        timestamp = now.strftime("%Y%m%d-%H%M%S-%f")
        base_name = f"{stem}-{timestamp}{extension}"
        backup_path = self.directory / base_name
        counter = 2
        while backup_path.exists() or self._meta_path(backup_path).exists():
            backup_path = self.directory / f"{stem}-{timestamp}-{counter}{extension}"
            counter += 1
        meta_path = self._meta_path(backup_path)
        created_at = now.isoformat(timespec="seconds")
        meta: dict[str, Any] = {
            "schema": BACKUP_SCHEMA,
            "target": target_path,
            "created_at": created_at,
            "size": len(data),
            "sha256": digest,
            "reason": reason,
            "tool_version": __version__,
            "state_present": state_present,
        }
        if state_data is not None:
            meta["state_sha256"] = state_digest
            meta["state_b64"] = base64.b64encode(state_data).decode("ascii")
        self._atomic_write(backup_path, data)
        try:
            self._atomic_write(
                meta_path, (json.dumps(meta, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            )
        except BackupError:
            try:
                backup_path.unlink()
            except OSError:
                pass
            raise
        info = BackupInfo(
            name=backup_path.name,
            path=backup_path,
            meta_path=meta_path,
            created_at=created_at,
            size=len(data),
            sha256=digest,
            reason=reason,
            target=target_path,
            state_sha256=state_digest,
            state_present=state_present,
        )
        if prune:
            self.prune(protected={info.name})
        return info, True

    def prune(self, *, protected: Collection[str] = ()) -> list[BackupInfo]:
        """Keep the newest ``keep`` backups; never remove protected names."""
        infos = self.list_backups()
        protected_names = set(protected)
        removed: list[BackupInfo] = []
        kept = 0
        for info in infos:
            if info.name in protected_names:
                kept += 1
                continue
            if kept < self.keep:
                kept += 1
                continue
            try:
                info.path.unlink()
            except OSError:
                continue
            try:
                info.meta_path.unlink()
            except OSError:
                pass
            removed.append(info)
        return removed

    def resolve(self, identifier: str) -> BackupInfo:
        """Resolve a backup by file name or unique file stem (no path traversal)."""
        if (
            not identifier
            or Path(identifier).name != identifier
            or "/" in identifier
            or "\\" in identifier
        ):
            raise BackupError("Backup identifier must be a plain file name")
        matches = [
            info
            for info in self.list_backups()
            if info.name == identifier or info.path.stem == identifier
        ]
        if not matches:
            raise BackupError(f"Backup not found: {identifier}")
        if len(matches) > 1:
            raise BackupError("Ambiguous backup identifier; specify the full backup file name")
        return matches[0]

    def verify(self, info: BackupInfo) -> bytes:
        """Validate manifest and SHA-256 of a backup; return its bytes."""
        try:
            meta = json.loads(info.meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            raise BackupError(f"Cannot read backup manifest for {info.name}: {exc}") from None
        if not isinstance(meta, dict) or meta.get("schema") != BACKUP_SCHEMA:
            raise BackupError(f"Backup manifest for {info.name} is invalid")
        if meta.get("sha256") != info.sha256 or meta.get("size") != info.size:
            raise BackupError(f"Backup manifest changed for {info.name}; refusing to restore")
        try:
            data = info.path.read_bytes()
        except OSError as exc:
            raise BackupError(f"Cannot read backup {info.name}: {exc}") from None
        if len(data) != info.size or sha256_bytes(data) != info.sha256:
            raise BackupError(f"Backup {info.name} failed integrity check (SHA-256/size mismatch)")
        return data

    def verify_state(self, info: BackupInfo) -> bytes | None:
        """Return the ownership state bytes stored in a backup manifest, if present and valid."""
        try:
            meta = json.loads(info.meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            raise BackupError(f"Cannot read backup manifest for {info.name}: {exc}") from None
        if not isinstance(meta, dict):
            raise BackupError(f"Backup manifest for {info.name} is invalid")
        encoded = meta.get("state_b64")
        expected = meta.get("state_sha256")
        present = meta.get("state_present")
        if present is False:
            if encoded is not None or expected is not None:
                raise BackupError(f"Backup state metadata for {info.name} is inconsistent")
            return None
        if encoded is None and expected is None:
            if present is True:
                raise BackupError(f"Backup state metadata for {info.name} is missing")
            # Older manifests without state metadata: unknown, leave state untouched.
            return None
        if not isinstance(encoded, str) or not isinstance(expected, str):
            raise BackupError(f"Backup state metadata for {info.name} is invalid")
        try:
            raw = base64.b64decode(encoded.encode("ascii"), validate=True)
        except (binascii.Error, ValueError, UnicodeEncodeError):
            raise BackupError(f"Backup state metadata for {info.name} is corrupt") from None
        if sha256_bytes(raw) != expected or expected != info.state_sha256:
            raise BackupError(f"Backup state metadata for {info.name} failed integrity check")
        return raw
