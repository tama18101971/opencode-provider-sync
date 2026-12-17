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
from .config import ConfigDocument, detect_codec
from .errors import BackupError, ConfigError
from .paths import normalize_target_path
from .transaction import sha256_bytes

BACKUP_SCHEMA = 1
_SAFE_STEM_RE = re.compile(r"[^A-Za-z0-9._-]+")
_META_SUFFIX = ".meta.json"


def parse_restorable_config(target: Path, data: bytes) -> ConfigDocument:
    """Parse backup bytes with the strict OpenCode rules required for restore."""
    encoding = detect_codec(data)
    try:
        text = data.decode(encoding)
    except UnicodeDecodeError:
        raise BackupError("Backup cannot be decoded") from None
    try:
        return ConfigDocument.from_text(target, text, exists=True, encoding=encoding, strict=True)
    except ConfigError:
        raise BackupError("Backup is not a valid OpenCode configuration") from None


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
            if (
                not isinstance(data, dict)
                or type(data.get("schema")) is not int
                or data.get("schema") != BACKUP_SCHEMA
            ):
                continue
            created_at = data.get("created_at")
            size = data.get("size")
            digest = data.get("sha256")
            reason = data.get("reason")
            target = data.get("target")
            state_sha = data.get("state_sha256")
            if "state_present" in data:
                state_present_raw = data["state_present"]
                if type(state_present_raw) is not bool:
                    continue
                state_present: bool | None = state_present_raw
            else:
                state_present = None
            if state_sha is not None and not isinstance(state_sha, str):
                continue
            if "state_b64" in data and not isinstance(data.get("state_b64"), str):
                continue
            if not (
                isinstance(created_at, str)
                and isinstance(size, int)
                and not isinstance(size, bool)
                and isinstance(digest, str)
                and isinstance(reason, str)
                and isinstance(target, str)
                and target.strip()
            ):
                continue
            # A custom backups.dir may be shared by several configuration targets.
            # Never list, resolve, restore or prune another target's backups.
            try:
                normalized_target = normalize_target_path(target)
            except Exception:
                continue
            if self.target_path is not None and normalized_target != self.target_path:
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
        refresh_duplicate_state: bool = False,
        prune: bool = True,
    ) -> tuple[BackupInfo, bool]:
        """Create a verified backup. Returns ``(info, created)``; skips identical pair.

        ``state_data`` (ownership state bytes, if any) is stored in the manifest so
        restoring a backup can restore matching ownership information. A backup with
        the same configuration bytes but different state is a separate copy; the
        historical in-place manifest refresh is available only for explicit
        ``refresh_duplicate_state=True`` calls. A new copy is verified before success
        and before ``prune`` is allowed to remove older copies.
        """
        digest = sha256_bytes(data)
        state_digest = sha256_bytes(state_data) if state_data is not None else None
        state_present = state_data is not None
        existing = self.list_backups()
        if existing:
            latest = existing[0]
            if latest.sha256 == digest and latest.size == len(data) and latest.path.is_file():
                same_content = False
                verified_state: bytes | None = None
                try:
                    same_content = self.verify(latest) == data
                    verified_state = self.verify_state(latest)
                except BackupError:
                    same_content = False
                if same_content:
                    same_state = (
                        latest.state_sha256 == state_digest
                        and latest.state_present == state_present
                        and verified_state == state_data
                    )
                    if same_state:
                        return latest, False
                    if refresh_duplicate_state:
                        # Explicit legacy refresh only after the existing copy verified.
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
                        if self.verify(latest) != data:
                            raise BackupError(
                                f"Backup {latest.name} verification returned unexpected "
                                "configuration bytes"
                            )
                        if self.verify_state(latest) != state_data:
                            raise BackupError(
                                f"Backup {latest.name} verification returned unexpected "
                                "ownership state"
                            )
                        return latest, False
                    # Otherwise create a separate copy without touching the existing one.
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
        try:
            if self.verify(info) != data:
                raise BackupError(
                    f"Backup {info.name} verification returned unexpected configuration bytes"
                )
            if self.verify_state(info) != state_data:
                raise BackupError(
                    f"Backup {info.name} verification returned unexpected ownership state"
                )
        except BackupError:
            raise
        if prune:
            self.prune(protected={info.name})
        return info, True

    def _check_restorable_snapshot(
        self, info: BackupInfo
    ) -> tuple[bytes | None, bytes | None, ConfigDocument | None, str | None, str | None]:
        try:
            data = self.verify(info)
        except BackupError as exc:
            return None, None, None, "backup_corrupt", str(exc)
        try:
            state_bytes = self.verify_state(info)
        except BackupError as exc:
            return None, None, None, "backup_state_invalid", str(exc)
        state_present = info.state_present if isinstance(info.state_present, bool) else None
        if state_present is False and state_bytes is not None:
            return (
                None,
                None,
                None,
                "backup_state_invalid",
                "Ownership state stored in the backup is inconsistent; refusing to restore",
            )
        if state_present is True and state_bytes is None:
            return (
                None,
                None,
                None,
                "backup_state_invalid",
                "Ownership state stored in the backup is missing; refusing to restore",
            )
        if state_bytes is not None:
            from .state import validate_backup_state_bytes

            problem = validate_backup_state_bytes(state_bytes, target=info.target)
            if problem is not None:
                return (
                    None,
                    None,
                    None,
                    "backup_state_invalid",
                    f"Ownership state stored in the backup is invalid ({problem}); "
                    "refusing to restore",
                )
        try:
            document = parse_restorable_config(Path(info.target), data)
        except BackupError as exc:
            return None, None, None, "backup_not_restorable", str(exc)
        return data, state_bytes, document, None, None

    def restore_problem(self, info: BackupInfo) -> tuple[str, str] | None:
        """Return ``(issue_code, message)`` when a snapshot cannot be restored."""
        _data, _state, _doc, code, message = self._check_restorable_snapshot(info)
        if code is None:
            return None
        assert message is not None
        return code, message

    def verify_restorable(self, info: BackupInfo) -> tuple[bytes, bytes | None, ConfigDocument]:
        """Verify manifest, target, state metadata and strict JSONC for restore/retention."""
        data, state_bytes, document, code, message = self._check_restorable_snapshot(info)
        if code is not None:
            raise BackupError(message or "Backup is not a valid OpenCode configuration")
        assert data is not None and document is not None
        return data, state_bytes, document

    def _is_verified_own_copy(self, info: BackupInfo) -> bool:
        if Path(info.name).name != info.name:
            return False
        if info.path.parent != self.directory or info.meta_path.parent != self.directory:
            return False
        try:
            target_norm = normalize_target_path(info.target)
        except Exception:
            return False
        if self.target_path is not None and target_norm != self.target_path:
            return False
        target = Path(info.target)
        stem = _SAFE_STEM_RE.sub("-", target.stem).strip("-") or "opencode"
        extension = target.suffix if target.suffix in (".json", ".jsonc") else ".json"
        name_pattern = (
            rf"^{re.escape(stem)}-\d{{8}}-\d{{6}}-\d{{6}}(?:-\d+)?{re.escape(extension)}$"
        )
        if re.fullmatch(name_pattern, info.name) is None:
            return False
        try:
            self.verify_restorable(info)
        except BackupError:
            return False
        return True

    def prune(self, *, protected: Collection[str] = ()) -> list[BackupInfo]:
        """Keep the newest restorable verified own copies; never touch other files."""
        infos = self.list_backups()
        protected_names = set(protected)
        removed: list[BackupInfo] = []
        kept = 0
        for info in infos:
            if not self._is_verified_own_copy(info):
                continue
            if info.name in protected_names:
                kept += 1
                continue
            if kept < self.keep:
                kept += 1
                continue
            # Re-verify immediately before removing an own, verified copy.
            if not self._is_verified_own_copy(info):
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

    def _validated_manifest(
        self, info: BackupInfo
    ) -> tuple[dict[str, Any], bool | None, str | None, str | None]:
        try:
            raw = info.meta_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise BackupError(f"Cannot read backup manifest for {info.name}: {exc}") from None
        try:
            meta = json.loads(raw)
        except ValueError as exc:
            raise BackupError(f"Cannot read backup manifest for {info.name}: {exc}") from None
        if not isinstance(meta, dict):
            raise BackupError(f"Backup manifest for {info.name} is invalid")
        if type(meta.get("schema")) is not int or meta.get("schema") != BACKUP_SCHEMA:
            raise BackupError(f"Backup manifest for {info.name} is invalid")
        target = meta.get("target")
        if not isinstance(target, str) or not target.strip():
            raise BackupError(f"Backup manifest for {info.name} is invalid")
        try:
            normalized_target = normalize_target_path(target)
            info_target = normalize_target_path(info.target)
        except Exception:
            raise BackupError(f"Backup manifest for {info.name} is invalid") from None
        if self.target_path is not None and normalized_target != self.target_path:
            raise BackupError(f"Backup {info.name} belongs to another target")
        if normalized_target != info_target:
            raise BackupError(f"Backup manifest changed for {info.name}; refusing to use it")
        created_at = meta.get("created_at")
        size = meta.get("size")
        digest = meta.get("sha256")
        reason = meta.get("reason")
        if not (
            isinstance(created_at, str)
            and type(size) is int
            and size >= 0
            and isinstance(digest, str)
            and re.fullmatch(r"[0-9a-fA-F]{64}", digest) is not None
            and isinstance(reason, str)
        ):
            raise BackupError(f"Backup manifest for {info.name} is invalid")
        if "state_present" in meta:
            state_present_raw = meta["state_present"]
            if type(state_present_raw) is not bool:
                raise BackupError(f"Backup manifest for {info.name} is invalid")
            state_present: bool | None = state_present_raw
        else:
            state_present = None
        state_sha = meta.get("state_sha256")
        state_b64 = meta.get("state_b64")
        if state_sha is not None and not isinstance(state_sha, str):
            raise BackupError(f"Backup manifest for {info.name} is invalid")
        if state_b64 is not None and not isinstance(state_b64, str):
            raise BackupError(f"Backup manifest for {info.name} is invalid")
        if state_present is True and state_b64 is None and state_sha is None:
            raise BackupError(f"Backup state metadata for {info.name} is missing")
        if (
            created_at != info.created_at
            or size != info.size
            or digest != info.sha256
            or reason != info.reason
            or state_present != info.state_present
            or state_sha != info.state_sha256
        ):
            raise BackupError(f"Backup manifest changed for {info.name}; refusing to restore")
        return meta, state_present, state_sha, state_b64

    @staticmethod
    def _decode_state_metadata(
        name: str,
        *,
        state_present: bool | None,
        expected: str | None,
        encoded: str | None,
    ) -> bytes | None:
        if state_present is False:
            if encoded is not None or expected is not None:
                raise BackupError(f"Backup state metadata for {name} is inconsistent")
            return None
        if state_present is True:
            if encoded is None and expected is None:
                raise BackupError(f"Backup state metadata for {name} is missing")
            if encoded is None or expected is None:
                raise BackupError(f"Backup state metadata for {name} is invalid")
        elif encoded is None and expected is None:
            # Older manifest without state metadata: unknown, leave state untouched.
            return None
        elif encoded is None or expected is None:
            raise BackupError(f"Backup state metadata for {name} is invalid")
        assert encoded is not None and expected is not None
        try:
            raw = base64.b64decode(encoded.encode("ascii"), validate=True)
        except (binascii.Error, ValueError, UnicodeEncodeError):
            raise BackupError(f"Backup state metadata for {name} is corrupt") from None
        if sha256_bytes(raw) != expected:
            raise BackupError(f"Backup state metadata for {name} failed integrity check")
        return raw

    def verify(self, info: BackupInfo) -> bytes:
        """Validate manifest, target, schema, state metadata and SHA-256 of a backup."""
        _meta, state_present, state_sha, state_b64 = self._validated_manifest(info)
        self._decode_state_metadata(
            info.name,
            state_present=state_present,
            expected=state_sha,
            encoded=state_b64,
        )
        try:
            data = info.path.read_bytes()
        except OSError as exc:
            raise BackupError(f"Cannot read backup {info.name}: {exc}") from None
        if len(data) != info.size or sha256_bytes(data) != info.sha256:
            raise BackupError(f"Backup {info.name} failed integrity check (SHA-256/size mismatch)")
        return data

    def verify_state(self, info: BackupInfo) -> bytes | None:
        """Return the ownership state bytes stored in a backup manifest, if present and valid."""
        _meta, state_present, state_sha, state_b64 = self._validated_manifest(info)
        return self._decode_state_metadata(
            info.name,
            state_present=state_present,
            expected=state_sha,
            encoded=state_b64,
        )
