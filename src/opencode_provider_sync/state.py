"""Ownership state, last-target memory and cross-platform file locking.

State lives outside the OpenCode configuration so no unsupported fields are
written into ``opencode.json(c)``. Without a matching snapshot in the state file
an existing variant is always considered user-owned and is never overwritten.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import __version__, transaction
from .errors import LockError, StateError, TransactionError
from .paths import AppPaths, normalize_target_path, target_id
from .transaction import FileSnapshot
from .variants import (
    AUTO_VARIANT_ID,
    EFFORT_LABELS,
    VARIANT_PREFIX,
    effort_label,
    sanitize_label,
)

STATE_SCHEMA = 1
_STATE_MAX_BYTES = 10 * 1024 * 1024


def atomic_write_bytes(*args: Any, **kwargs: Any) -> None:
    """Call through the transaction module so test fault injection can patch either place."""
    transaction.atomic_write_bytes(*args, **kwargs)


def _encode_state_json(payload: Any) -> bytes:
    return (json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode(
        "utf-8"
    )


def _reject_duplicate_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key {key!r}")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"invalid JSON constant {value}")


def _parse_state_json(data: bytes) -> Any:
    if len(data) > _STATE_MAX_BYTES:
        raise ValueError("state file is too large")
    return json.loads(
        data.decode("utf-8"),
        object_pairs_hook=_reject_duplicate_pairs,
        parse_constant=_reject_json_constant,
    )


_AUTO_LABEL = AUTO_VARIANT_ID[len(VARIANT_PREFIX) :]


def _valid_reasoning_settings(settings: Any) -> bool:
    if not isinstance(settings, dict) or set(settings) != {"reasoning"}:
        return False
    reasoning = settings["reasoning"]
    if not isinstance(reasoning, dict) or set(reasoning) != {"effort"}:
        return False
    effort = reasoning["effort"]
    return isinstance(effort, str) and effort in EFFORT_LABELS


def _pinned_label_is_valid(label: str, *, provider_name: str, tag: str) -> bool:
    if not label or len(label) > 80:
        return False
    base_name = sanitize_label(provider_name, fallback=tag, max_length=60)
    if label == base_name:
        # The Auto id is always reserved; a pinned provider with this base label
        # would have received a tag suffix from the generator.
        return base_name != _AUTO_LABEL

    def old_candidate(suffix: int | None) -> str:
        suffix_text = "" if suffix is None else f" {suffix}"
        return sanitize_label(f"{base_name} ({tag}){suffix_text}", fallback=tag, max_length=80)

    def new_candidate(suffix: int | None) -> str:
        suffix_text = "" if suffix is None else f" {suffix}"
        available = max(1, 80 - len(suffix_text))
        prefix = sanitize_label(f"{base_name} ({tag})", fallback=tag, max_length=available)
        return f"{prefix}{suffix_text}"

    if label == old_candidate(None) or label == new_candidate(None):
        return True
    suffix_match = re.search(r" ([1-9][0-9]*)$", label)
    if suffix_match is None:
        return False
    suffix = int(suffix_match.group(1))
    if suffix < 2:
        return False
    return label == old_candidate(suffix) or label == new_candidate(suffix)


def _valid_provider_pin_body(provider: Any, *, tag: str, effort: str | None) -> bool:
    if not isinstance(provider, dict) or "sort" in provider:
        return False
    if not set(provider) <= {"only", "allow_fallbacks", "require_parameters"}:
        return False
    only = provider.get("only")
    if (
        not isinstance(only, list)
        or len(only) != 1
        or not isinstance(only[0], str)
        or only[0] != tag
    ):
        return False
    allow_fallbacks = provider.get("allow_fallbacks")
    if type(allow_fallbacks) is not bool:
        return False
    if effort is None:
        return "require_parameters" not in provider
    if allow_fallbacks:
        return provider.get("require_parameters") is True
    return "require_parameters" not in provider


def _valid_variant_spec(
    spec: Any,
    *,
    variant_id: str,
    tag: str | None,
    provider_name: str | None,
) -> bool:
    if not isinstance(spec, dict) or not set(spec) <= {"id", "body", "settings"}:
        return False
    if spec.get("id") != variant_id or "body" not in spec:
        return False
    if not variant_id.startswith(VARIANT_PREFIX):
        return False
    if "settings" in spec and not _valid_reasoning_settings(spec["settings"]):
        return False
    body = spec.get("body")
    if not isinstance(body, dict) or set(body) != {"provider"}:
        return False
    provider = body.get("provider")
    if not isinstance(provider, dict):
        return False
    if tag is None:
        if provider_name is not None:
            return False
        if "only" in provider or provider.get("sort") != "price":
            return False
        if "settings" in spec:
            effort = spec["settings"]["reasoning"]["effort"]
            if variant_id != f"{AUTO_VARIANT_ID} | {effort_label(effort)}":
                return False
            return (
                set(provider) == {"sort", "require_parameters"}
                and provider.get("require_parameters") is True
            )
        return variant_id == AUTO_VARIANT_ID and set(provider) == {"sort"}
    if not isinstance(provider_name, str) or not provider_name.strip():
        return False
    label = variant_id[len(VARIANT_PREFIX) :]
    if "settings" in spec:
        effort = spec["settings"]["reasoning"]["effort"]
        suffix = f" | {effort_label(effort)}"
        if not label.endswith(suffix):
            return False
        label = label[: -len(suffix)]
        if not _pinned_label_is_valid(label, provider_name=provider_name, tag=tag):
            return False
        return _valid_provider_pin_body(provider, tag=tag, effort=effort)
    if not _pinned_label_is_valid(label, provider_name=provider_name, tag=tag):
        return False
    return _valid_provider_pin_body(provider, tag=tag, effort=None)


@dataclass
class VariantRecord:
    tag: str | None
    provider_name: str | None
    spec: dict[str, Any]

    def to_json(self) -> dict[str, Any]:
        return {"tag": self.tag, "provider_name": self.provider_name, "spec": self.spec}

    @classmethod
    def from_json(cls, data: Any, *, variant_id: str | None = None) -> VariantRecord | None:
        if not isinstance(data, dict) or set(data) != {"tag", "provider_name", "spec"}:
            return None
        tag = data.get("tag")
        provider_name = data.get("provider_name")
        spec = data.get("spec")
        if tag is not None and (not isinstance(tag, str) or not tag.strip() or tag != tag.strip()):
            return None
        if provider_name is not None and (
            not isinstance(provider_name, str)
            or not provider_name.strip()
            or provider_name != provider_name.strip()
        ):
            return None
        if not isinstance(spec, dict):
            return None
        spec_id = spec.get("id")
        if not isinstance(spec_id, str) or not spec_id.strip() or spec_id != spec_id.strip():
            return None
        if variant_id is not None and (
            not variant_id.strip() or variant_id != variant_id.strip() or spec_id != variant_id
        ):
            return None
        if not _valid_variant_spec(
            spec,
            variant_id=spec_id,
            tag=tag,
            provider_name=provider_name,
        ):
            return None
        return cls(tag=tag, provider_name=provider_name, spec=spec)


@dataclass
class ModelRecord:
    api_model_id: str
    variants: dict[str, VariantRecord] = field(default_factory=dict)
    created_model_entry: bool = False

    def to_json(self) -> dict[str, Any]:
        return {
            "api_model_id": self.api_model_id,
            "created_model_entry": self.created_model_entry,
            "variants": {vid: rec.to_json() for vid, rec in self.variants.items()},
        }

    @classmethod
    def from_json(cls, data: Any) -> ModelRecord | None:
        if not isinstance(data, dict) or not isinstance(data.get("variants"), dict):
            return None
        raw_api_model_id = data.get("api_model_id")
        if (
            not isinstance(raw_api_model_id, str)
            or not raw_api_model_id.strip()
            or raw_api_model_id != raw_api_model_id.strip()
        ):
            return None
        created = data.get("created_model_entry", False)
        if not isinstance(created, bool):
            return None
        variants: dict[str, VariantRecord] = {}
        for variant_id, raw in data["variants"].items():
            if (
                not isinstance(variant_id, str)
                or not variant_id.strip()
                or variant_id != variant_id.strip()
            ):
                continue
            rec = VariantRecord.from_json(raw, variant_id=variant_id)
            if rec is not None:
                variants[variant_id] = rec
        return cls(
            api_model_id=raw_api_model_id,
            variants=variants,
            created_model_entry=created,
        )


@dataclass
class TargetState:
    target: str
    models: dict[str, ModelRecord] = field(default_factory=dict)
    updated_at: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "schema": STATE_SCHEMA,
            "target": self.target,
            "tool_version": __version__,
            "updated_at": self.updated_at,
            "models": {key: rec.to_json() for key, rec in self.models.items()},
        }

    def copy(self) -> TargetState:
        copied_models: dict[str, ModelRecord] = {}
        for key, record in self.models.items():
            copied = ModelRecord.from_json(record.to_json())
            if copied is not None:
                copied_models[key] = copied
        return TargetState(target=self.target, models=copied_models, updated_at=self.updated_at)


def _state_structure_problem(payload: Any, *, target: str | os.PathLike[str]) -> str | None:
    if not isinstance(payload, dict):
        return "not a JSON object"
    if type(payload.get("schema")) is not int or payload.get("schema") != STATE_SCHEMA:
        return "unsupported schema"
    stored_target = payload.get("target")
    if not isinstance(stored_target, str) or not stored_target.strip():
        return "missing target"
    if stored_target != stored_target.strip():
        return "invalid target"
    if not os.path.isabs(stored_target):
        return "relative target"
    if normalize_target_path(stored_target) != normalize_target_path(target):
        return "different target"
    if not isinstance(payload.get("models"), dict):
        return "invalid models field"
    return None


def _validate_models_strict(models_raw: dict[str, Any]) -> str | None:
    for model_key, raw in models_raw.items():
        if (
            not isinstance(model_key, str)
            or not model_key.strip()
            or model_key != model_key.strip()
        ):
            return "invalid model key"
        if not isinstance(raw, dict):
            return f"invalid record for {model_key!r}"
        api_model_id = raw.get("api_model_id")
        if (
            not isinstance(api_model_id, str)
            or not api_model_id.strip()
            or api_model_id != api_model_id.strip()
        ):
            return f"invalid api_model_id for {model_key!r}"
        if "created_model_entry" in raw and not isinstance(raw["created_model_entry"], bool):
            return f"invalid created_model_entry for {model_key!r}"
        raw_variants = raw.get("variants")
        if not isinstance(raw_variants, dict):
            return f"invalid variants for {model_key!r}"
        for variant_id, raw_variant in raw_variants.items():
            if (
                not isinstance(variant_id, str)
                or not variant_id.strip()
                or variant_id != variant_id.strip()
            ):
                return f"invalid variant key for {model_key!r}"
            if VariantRecord.from_json(raw_variant, variant_id=variant_id) is None:
                return f"invalid variant {variant_id!r} for {model_key!r}"
    return None


def validate_state_bytes(data: bytes, *, target: str | os.PathLike[str]) -> str | None:
    """Return a reason when existing state bytes cannot be safely overwritten."""
    try:
        payload = _parse_state_json(data)
    except (UnicodeDecodeError, ValueError) as exc:
        return f"unreadable JSON ({exc})"
    problem = _state_structure_problem(payload, target=target)
    if problem is not None:
        return problem
    return _validate_models_strict(payload["models"])


def validate_backup_state_bytes(data: bytes, *, target: str | os.PathLike[str]) -> str | None:
    """Strictly validate ownership state restored from a backup manifest."""
    return validate_state_bytes(data, target=target)


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _atomic_write_json(path: Path, payload: Any, *, private: bool = True) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        encoded = _encode_state_json(payload)
        fd, tmp_path = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            if private and os.name != "nt":
                try:
                    os.chmod(tmp_path, 0o600)
                except OSError:
                    pass
            os.replace(tmp_path, path)
            tmp_path = ""
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
    except OSError as exc:
        raise StateError(f"Cannot write state file {path}: {exc}") from None


@dataclass(frozen=True)
class _PreparedStateWrite:
    data: bytes
    expected: FileSnapshot | None = None
    before_replace: Callable[[], None] | None = None


class StateStore:
    def __init__(self, paths: AppPaths, target: str | os.PathLike[str]) -> None:
        self.paths = paths
        self.target = os.path.abspath(os.path.expanduser(os.fspath(target)))
        self.path = paths.state_file_for_target(self.target)
        self._prepared_write: _PreparedStateWrite | None = None

    def load(self) -> tuple[TargetState, list[str]]:
        warnings: list[str] = []
        if not self.path.exists():
            return TargetState(target=self.target), warnings
        try:
            if self.path.stat().st_size > _STATE_MAX_BYTES:
                raise ValueError("state file is too large")
            data = self.path.read_bytes()
        except (OSError, ValueError) as exc:
            warnings.append(
                f"Ownership state {self.path.name} is unreadable ({exc}); "
                "existing variants are treated as user-owned"
            )
            return TargetState(target=self.target), warnings
        return self.load_bytes(data, exists=True)

    def load_bytes(
        self, data: bytes | None, *, exists: bool = True
    ) -> tuple[TargetState, list[str]]:
        warnings: list[str] = []
        if not exists or data is None:
            return TargetState(target=self.target), warnings
        try:
            payload = _parse_state_json(data)
        except (UnicodeDecodeError, ValueError) as exc:
            warnings.append(
                f"Ownership state {self.path.name} is unreadable ({exc}); "
                "existing variants are treated as user-owned"
            )
            return TargetState(target=self.target), warnings
        problem = _state_structure_problem(payload, target=self.target)
        if problem == "unsupported schema":
            warnings.append(
                f"Ownership state {self.path.name} has an unsupported format; "
                "existing variants are treated as user-owned"
            )
            return TargetState(target=self.target), warnings
        if problem == "not a JSON object":
            warnings.append(
                f"Ownership state {self.path.name} is unreadable (not a JSON object); "
                "existing variants are treated as user-owned"
            )
            return TargetState(target=self.target), warnings
        if problem in ("missing target", "invalid target", "relative target"):
            warnings.append(
                "Ownership state has no valid target path; existing variants are treated as user-owned"
            )
            return TargetState(target=self.target), warnings
        if problem == "different target":
            warnings.append("Ownership state belongs to a different target path; ignoring it")
            return TargetState(target=self.target), warnings
        if problem is not None:
            warnings.append("Ownership state has invalid models field; ignoring it")
            return TargetState(target=self.target), warnings
        models_raw = payload["models"]
        models: dict[str, ModelRecord] = {}
        for model_key, raw in models_raw.items():
            if (
                not isinstance(model_key, str)
                or not model_key.strip()
                or model_key != model_key.strip()
            ):
                warnings.append("Ownership state has an invalid model key; ignoring it")
                continue
            rec = ModelRecord.from_json(raw)
            if rec is None:
                warnings.append(f"Ownership state record for {model_key!r} is invalid; ignoring it")
                continue
            raw_variants = raw.get("variants") if isinstance(raw, dict) else None
            if isinstance(raw_variants, dict) and len(rec.variants) != len(raw_variants):
                warnings.append(
                    f"Ownership state record for {model_key!r} has invalid variant entries; "
                    "ignoring them"
                )
                if raw_variants and not rec.variants:
                    warnings.append(
                        f"Ownership state record for {model_key!r} has no valid variants; "
                        "ignoring it"
                    )
                    continue
            models[model_key] = rec
        return (
            TargetState(
                target=self.target,
                models=models,
                updated_at=payload.get("updated_at")
                if isinstance(payload.get("updated_at"), str)
                else None,
            ),
            warnings,
        )

    def prepare_state_bytes(self, state: TargetState) -> bytes:
        """Assign target/timestamp once and return the exact bytes to commit."""
        state.target = self.target
        state.updated_at = _now_iso()
        return _encode_state_json(state.to_json())

    def _write_bytes(
        self,
        data: bytes,
        *,
        expected: FileSnapshot | None = None,
        before_replace: Callable[[], None] | None = None,
    ) -> None:
        try:
            atomic_write_bytes(
                self.path,
                data,
                expected=expected,
                before_replace=before_replace,
            )
        except (TransactionError, OSError) as exc:
            raise StateError(f"Cannot write state file {self.path}: {exc}") from None

    def write_prepared_bytes(
        self,
        data: bytes,
        *,
        expected: FileSnapshot | None = None,
        before_replace: Callable[[], None] | None = None,
    ) -> None:
        """Write exact prepared state bytes while preserving ``save`` overrides."""
        self._prepared_write = _PreparedStateWrite(
            data=data,
            expected=expected,
            before_replace=before_replace,
        )
        try:
            self.save(TargetState(target=self.target))
        finally:
            self._prepared_write = None

    def save(
        self,
        state: TargetState,
        *,
        expected: FileSnapshot | None = None,
        data: bytes | None = None,
        before_replace: Callable[[], None] | None = None,
    ) -> None:
        pending = self._prepared_write
        if pending is not None and expected is None and data is None and before_replace is None:
            self._prepared_write = None
            self._write_bytes(
                pending.data,
                expected=pending.expected,
                before_replace=pending.before_replace,
            )
            return
        state.target = self.target
        state.updated_at = _now_iso()
        encoded = data if data is not None else _encode_state_json(state.to_json())
        self._write_bytes(encoded, expected=expected, before_replace=before_replace)


class LastTargetStore:
    def __init__(self, paths: AppPaths) -> None:
        self.path = paths.last_target_file

    def load(self) -> str | None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            return None
        if isinstance(data, dict):
            target = data.get("target")
            if isinstance(target, str) and target.strip():
                return target
        return None

    def save(self, target: str | os.PathLike[str]) -> None:
        try:
            _atomic_write_json(
                self.path,
                {"schema": 1, "target": os.path.abspath(os.path.expanduser(os.fspath(target)))},
                private=True,
            )
        except StateError:
            # Remembering the last target is a convenience, not critical.
            return


class FileLock:
    """Advisory inter-process lock file.

    Windows: ``msvcrt.locking`` on one byte; POSIX: ``fcntl.flock``.
    """

    def __init__(
        self,
        path: Path,
        *,
        timeout: float = 10.0,
        poll_interval: float = 0.1,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.path = path
        self.timeout = max(0.0, float(timeout))
        self.poll_interval = max(0.01, float(poll_interval))
        self._sleep = sleep
        self._monotonic = monotonic
        self._handle: Any = None
        self._locked = False

    def acquire(self) -> None:
        if self._locked:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise LockError(f"Cannot create lock directory {self.path.parent}: {exc}") from None
        try:
            handle = open(self.path, "a+b")
        except OSError as exc:
            raise LockError(f"Cannot open lock file {self.path}: {exc}") from None
        deadline = self._monotonic() + self.timeout
        while True:
            try:
                self._try_lock(handle)
                self._handle = handle
                self._locked = True
                return
            except OSError:
                if self._monotonic() >= deadline:
                    try:
                        handle.close()
                    except OSError:
                        pass
                    raise LockError(
                        f"Another opencode-provider-sync instance is already updating this configuration "
                        f"(lock timeout {self.timeout:.1f}s)"
                    ) from None
                self._sleep(self.poll_interval)

    @staticmethod
    def _try_lock(handle: Any) -> None:
        if sys.platform.startswith("win"):
            import msvcrt

            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def release(self) -> None:
        if not self._locked or self._handle is None:
            return
        try:
            if sys.platform.startswith("win"):
                import msvcrt

                self._handle.seek(0)
                try:
                    msvcrt.locking(self._handle.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            else:
                import fcntl

                try:
                    fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
        finally:
            try:
                self._handle.close()
            except OSError:
                pass
            self._handle = None
            self._locked = False

    def __enter__(self) -> FileLock:
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


def state_target_id(target: str | os.PathLike[str]) -> str:
    return target_id(target)
