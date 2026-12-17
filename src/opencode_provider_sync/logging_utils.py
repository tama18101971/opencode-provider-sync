"""Logging setup and secret redaction used for logs and diffs."""

from __future__ import annotations

import difflib
import hashlib
import json
import logging
import os
import re
import sys
import threading
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .errors import JsoncError, SettingsError
from .jsonc import canonical_dumps, extract_comments, node_to_python, parse, pretty_value
from .paths import AppPaths, normalize_target_path
from .settings import Settings

SCHEDULED_LOG_FILENAME = "scheduled-update.log"
DEFAULT_SCHEDULED_LOG_MAX_BYTES = 1024 * 1024
DEFAULT_SCHEDULED_LOG_BACKUP_COUNT = 3
_SCHEDULED_LOG_LOCK = threading.Lock()
_MAX_LOG_MESSAGE_CHARS = 4000

_SECRET_KEY_RE = re.compile(
    r"(?i)(api[_-]?key|apikey|token|secret|password|passwd|authorization|credential|private[_-]?key|cookie|session)"
)
_JSON_PAIR_RE = re.compile(r'("(?:[^"\\]|\\.)*")(\s*:\s*)"((?:[^"\\]|\\.)*)"')
_TOKEN_PATTERNS = (
    re.compile(r"\bsk-or-v1-[A-Za-z0-9_\-]+"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{6,}"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]{6,}"),
)
_PLAIN_SECRET_PAIR_RE = re.compile(
    r"(?i)(\b(?:api[_-]?key|token|secret|password|passwd|authorization|credential)\b"
    r"\s*[:=]\s*)(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s,;{}\[\]]+)"
)
_REFERENCE_RE = re.compile(r"(?i)\{(?:env|file):[^}\r\n]*\}")
_SAFE_DIFF_KEYS = {
    "$schema",
    "id",
    "name",
    "model",
    "modelID",
    "provider",
    "providerID",
    "only",
    "sort",
    "allow_fallbacks",
    "variant",
    "variants",
    "models",
    "providers",
    "body",
    "settings",
    "reason",
    "action",
    "effect",
    "resource",
    "effort",
    "require_parameters",
}

_SAFE_MANAGED_VARIANT_PREFIX = "Provider: "
_SAFE_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max"})
_SAFE_PROVIDER_SORTS = frozenset({"price", "throughput", "latency"})
_SAFE_ENDPOINT_TAG_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,99}/[A-Za-z0-9][A-Za-z0-9._:@+\-]{0,99}$"
)
_SAFE_MODEL_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@+\-/]{0,199}$")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_HIDDEN_SENTINEL = "<safe>"
_HIDDEN_CHANGED_LINE = "# Hidden configuration content changed; details were omitted."


@dataclass(frozen=True)
class SafeJsoncProjection:
    """Displayable JSONC projection and a digest of everything hidden from it.

    The raw document text (which may contain secrets) is never stored in this DTO.
    """

    text: str
    hidden_digest: str


def safe_display_text(value: object, *, max_length: int = 1000) -> str:
    """Return a single-line display value with references, tokens and controls hidden."""
    cleaned = _CONTROL_CHAR_RE.sub(" ", str(value))
    cleaned = redact_secrets_text(cleaned)
    if len(cleaned) > max_length:
        cleaned = cleaned[: max_length - 3] + "..."
    return cleaned


def _safe_display_text(value: str, *, max_length: int = 200) -> str:
    return safe_display_text(value, max_length=max_length)


def _safe_display_path(path: Path) -> str:
    return _safe_display_text(str(path), max_length=500)


def _is_plain_safe_value(value: str) -> bool:
    return safe_display_text(value, max_length=len(value)) == value


def _safe_managed_variant_id(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    if not value.startswith(_SAFE_MANAGED_VARIANT_PREFIX):
        return None
    if len(value) > 200 or _CONTROL_CHAR_RE.search(value):
        return None
    if not _is_plain_safe_value(value):
        return None
    return value


def _safe_model_key(value: Any) -> str | None:
    if not isinstance(value, str) or not _SAFE_MODEL_KEY_RE.match(value):
        return None
    if not _is_plain_safe_value(value):
        return None
    return value


def _safe_endpoint_tag(value: Any) -> str | None:
    if not isinstance(value, str) or not _SAFE_ENDPOINT_TAG_RE.match(value):
        return None
    if not _is_plain_safe_value(value):
        return None
    return value


def _safe_only_tags(value: Any) -> list[str] | None:
    if not isinstance(value, list) or not (0 < len(value) <= 64):
        return None
    tags: list[str] = []
    for item in value:
        tag = _safe_endpoint_tag(item)
        if tag is None:
            return None
        tags.append(tag)
    return tags


def _project_variant(item: Any, managed_ids: Collection[str]) -> dict[str, Any]:
    if not isinstance(item, dict):
        return {}
    raw_id = item.get("id")
    if not isinstance(raw_id, str) or raw_id not in managed_ids:
        # Variants without confirmed R1 ownership are hidden from the projection.
        return {}
    variant_id = _safe_managed_variant_id(raw_id)
    if variant_id is None:
        return {}
    projected: dict[str, Any] = {"id": variant_id}
    settings = item.get("settings")
    if isinstance(settings, dict):
        reasoning = settings.get("reasoning")
        if isinstance(reasoning, dict):
            effort = reasoning.get("effort")
            if isinstance(effort, str) and effort.casefold() in _SAFE_EFFORTS:
                projected["settings"] = {"reasoning": {"effort": effort}}
    body = item.get("body")
    if isinstance(body, dict):
        provider = body.get("provider")
        if isinstance(provider, dict):
            safe_provider: dict[str, Any] = {}
            tags = _safe_only_tags(provider.get("only"))
            if tags is not None:
                safe_provider["only"] = tags
            allow_fallbacks = provider.get("allow_fallbacks")
            if isinstance(allow_fallbacks, bool):
                safe_provider["allow_fallbacks"] = allow_fallbacks
            sort = provider.get("sort")
            if isinstance(sort, str) and sort in _SAFE_PROVIDER_SORTS:
                safe_provider["sort"] = sort
            require_parameters = provider.get("require_parameters")
            if isinstance(require_parameters, bool):
                safe_provider["require_parameters"] = require_parameters
            if safe_provider:
                projected["body"] = {"provider": safe_provider}
    return projected


def _project_document(
    data: dict[str, Any],
    managed: Mapping[str, Collection[str]] | None,
) -> dict[str, Any]:
    providers = data.get("providers")
    if not isinstance(providers, dict):
        return {}
    openrouter = providers.get("openrouter")
    if not isinstance(openrouter, dict):
        return {}
    models = openrouter.get("models")
    if not isinstance(models, dict):
        return {}
    managed_map = managed or {}
    projected_models: dict[str, Any] = {}
    for raw_key, model_cfg in models.items():
        model_key = _safe_model_key(raw_key)
        if model_key is None or not isinstance(model_cfg, dict):
            continue
        variants = model_cfg.get("variants")
        if not isinstance(variants, list):
            continue
        managed_ids = managed_map.get(raw_key, ())
        projected_variants: list[dict[str, Any]] = []
        for item in variants:
            projected = _project_variant(item, managed_ids)
            if projected:
                projected_variants.append(projected)
        if projected_variants:
            projected_models[model_key] = {"variants": projected_variants}
    return {"providers": {"openrouter": {"models": projected_models}}}


def _hidden_settings(settings: dict[str, Any]) -> dict[str, Any]:
    hidden: dict[str, Any] = {}
    for key, value in settings.items():
        if key == "reasoning" and isinstance(value, dict):
            hidden_reasoning: dict[str, Any] = {}
            for reasoning_key, reasoning_value in value.items():
                if (
                    reasoning_key == "effort"
                    and isinstance(reasoning_value, str)
                    and reasoning_value.casefold() in _SAFE_EFFORTS
                ):
                    continue
                hidden_reasoning[reasoning_key] = reasoning_value
            if hidden_reasoning:
                hidden[key] = hidden_reasoning
        else:
            hidden[key] = value
    return hidden


def _hidden_body(body: dict[str, Any]) -> dict[str, Any]:
    hidden: dict[str, Any] = {}
    for key, value in body.items():
        if key == "provider" and isinstance(value, dict):
            hidden_provider: dict[str, Any] = {}
            for provider_key, provider_value in value.items():
                if provider_key == "only" and _safe_only_tags(provider_value) is not None:
                    continue
                if provider_key in ("allow_fallbacks", "require_parameters") and isinstance(
                    provider_value, bool
                ):
                    continue
                if (
                    provider_key == "sort"
                    and isinstance(provider_value, str)
                    and provider_value in _SAFE_PROVIDER_SORTS
                ):
                    continue
                hidden_provider[provider_key] = provider_value
            if hidden_provider:
                hidden[key] = hidden_provider
        else:
            hidden[key] = value
    return hidden


def _hidden_variant(item: Any, managed_ids: Collection[str]) -> Any:
    if not isinstance(item, dict):
        return item
    raw_id = item.get("id")
    if (
        not isinstance(raw_id, str)
        or raw_id not in managed_ids
        or _safe_managed_variant_id(raw_id) is None
    ):
        # Hidden variants are never part of the display projection; keep them whole.
        return item
    hidden: dict[str, Any] = {}
    for key, value in item.items():
        if key == "id" and _safe_managed_variant_id(value) is not None:
            continue
        if key == "settings" and isinstance(value, dict):
            hidden_settings = _hidden_settings(value)
            if hidden_settings:
                hidden[key] = hidden_settings
        elif key == "body" and isinstance(value, dict):
            hidden_body = _hidden_body(value)
            if hidden_body:
                hidden[key] = hidden_body
        else:
            hidden[key] = value
    return hidden


def _hidden_openrouter(
    openrouter: dict[str, Any],
    managed: Mapping[str, Collection[str]] | None,
) -> dict[str, Any]:
    hidden: dict[str, Any] = {}
    managed_map = managed or {}
    for key, value in openrouter.items():
        if key == "models" and isinstance(value, dict):
            hidden_models: list[Any] = []
            for model_key, model_cfg in value.items():
                safe_key = _safe_model_key(model_key)
                display_key = _HIDDEN_SENTINEL if safe_key is not None else model_key
                managed_ids = managed_map.get(model_key, ())
                if isinstance(model_cfg, dict):
                    hidden_cfg: dict[str, Any] = {}
                    for model_key_name, model_value in model_cfg.items():
                        if model_key_name == "variants" and isinstance(model_value, list):
                            hidden_variants = [
                                hidden_item
                                for hidden_item in (
                                    _hidden_variant(item, managed_ids) for item in model_value
                                )
                                if hidden_item
                            ]
                            if hidden_variants:
                                hidden_cfg[model_key_name] = hidden_variants
                        else:
                            hidden_cfg[model_key_name] = model_value
                    if hidden_cfg:
                        hidden_models.append([display_key, hidden_cfg])
                else:
                    hidden_models.append([display_key, model_cfg])
            if hidden_models:
                hidden[key] = hidden_models
        else:
            hidden[key] = value
    return hidden


def _hidden_providers(
    providers: dict[str, Any],
    managed: Mapping[str, Collection[str]] | None,
) -> dict[str, Any]:
    hidden: dict[str, Any] = {}
    for key, value in providers.items():
        if key == "openrouter" and isinstance(value, dict):
            hidden_openrouter = _hidden_openrouter(value, managed)
            if hidden_openrouter:
                hidden[key] = hidden_openrouter
        else:
            hidden[key] = value
    return hidden


def _hidden_view(
    data: dict[str, Any],
    managed: Mapping[str, Collection[str]] | None,
) -> dict[str, Any]:
    hidden: dict[str, Any] = {}
    for key, value in data.items():
        if key == "providers" and isinstance(value, dict):
            hidden_providers = _hidden_providers(value, managed)
            if hidden_providers:
                hidden[key] = hidden_providers
        else:
            hidden[key] = value
    return hidden


def _project_jsonc_text(
    text: str,
    managed: Mapping[str, Collection[str]] | None = None,
) -> SafeJsoncProjection | None:
    try:
        if not text.strip():
            data: Any = {}
            comments: list[str] = []
        else:
            ast = parse(text)
            if ast.kind != "object":
                return None
            data = node_to_python(ast)
            if not isinstance(data, dict):
                return None
            comments = extract_comments(text)
        projection = _project_document(data, managed)
        projection_text = pretty_value(projection, "  ", "\n", "")
        hidden_payload = canonical_dumps(
            {"data": _hidden_view(data, managed), "comments": comments}
        )
        hidden_digest = hashlib.sha256(hidden_payload.encode("utf-8")).hexdigest()
        return SafeJsoncProjection(projection_text, hidden_digest)
    except (JsoncError, TypeError, ValueError):
        return None
    except Exception:
        return None


def safe_diff_unavailable(path: Path) -> str:
    display_path = _safe_display_path(path)
    return (
        f"Safe diff unavailable for {display_path}: configuration is not valid JSONC; "
        "hidden content was omitted."
    )


def make_redacted_diff_with_ownership(
    old_text: str,
    new_text: str,
    path: Path,
    *,
    old_managed: Mapping[str, Collection[str]] | None = None,
    new_managed: Mapping[str, Collection[str]] | None = None,
) -> str:
    """Return a safe unified diff using confirmed ownership evidence per side."""
    old_projection = _project_jsonc_text(old_text, old_managed)
    new_projection = _project_jsonc_text(new_text, new_managed)
    if old_projection is None or new_projection is None:
        return safe_diff_unavailable(path)
    display_path = _safe_display_path(path)
    diff_lines = difflib.unified_diff(
        old_projection.text.splitlines(),
        new_projection.text.splitlines(),
        fromfile=f"{display_path} (current)",
        tofile=f"{display_path} (new)",
        lineterm="",
        n=3,
    )
    lines = [redact_diff_line(line) for line in diff_lines]
    if old_projection.hidden_digest != new_projection.hidden_digest:
        lines.append(_HIDDEN_CHANGED_LINE)
    return "\n".join(lines)


def make_redacted_diff(old_text: str, new_text: str, path: Path) -> str:
    """Return a safe unified diff built from AST projections, never raw JSONC.

    Without supplied ownership evidence only the hidden-change summary is shown.
    """
    return make_redacted_diff_with_ownership(old_text, new_text, path)


def _paths_collide(left: Path, right: Path) -> bool:
    try:
        if left.exists() and right.exists():
            try:
                if os.path.samefile(left, right):
                    return True
            except OSError:
                pass
    except OSError:
        pass
    if normalize_target_path(left) == normalize_target_path(right):
        return True
    try:
        left_real = os.path.realpath(left)
        right_real = os.path.realpath(right)
    except OSError:
        return False
    return normalize_target_path(left_real) == normalize_target_path(right_real)


def _path_within(path: Path, directory: Path) -> bool:
    candidates = (
        (normalize_target_path(path), normalize_target_path(directory)),
        (
            normalize_target_path(os.path.realpath(path)),
            normalize_target_path(os.path.realpath(directory)),
        ),
    )
    for candidate, parent in candidates:
        try:
            if os.path.commonpath([candidate, parent]) == parent:
                return True
        except ValueError:
            continue
    return False


def _is_scheduled_log_rotation_name(name: str) -> bool:
    prefix = SCHEDULED_LOG_FILENAME.casefold() + "."
    lowered = name.casefold()
    if not lowered.startswith(prefix):
        return False
    suffix = lowered[len(prefix) :]
    return bool(suffix) and suffix.isdigit()


def is_scheduled_log_or_rotation(path: Path, paths: AppPaths) -> bool:
    main = scheduled_log_path(paths)
    if _paths_collide(path, main):
        return True
    return _paths_collide(path.parent, paths.log_dir) and _is_scheduled_log_rotation_name(path.name)


def validate_target_path(
    target: Path,
    paths: AppPaths,
    *,
    settings: Settings | None = None,
    settings_path: Path | None = None,
) -> None:
    """Refuse a configuration target that collides with protected service files."""
    target_path = Path(target)
    state_path = paths.state_file_for_target(target_path)
    marker = state_path.with_name(state_path.stem + ".recovery.json")
    backup_dir = (
        settings.resolved_backup_dir(paths.backups_dir_for_target(target_path))
        if settings is not None
        else paths.backups_dir_for_target(target_path)
    )
    service_files: list[tuple[Path, str]] = [
        (paths.last_target_file, "last-target state file"),
        (state_path, "ownership state file"),
        (paths.lock_file_for_target(target_path), "target lock file"),
        (paths.lock_file_for_target(backup_dir), "backup lock file"),
        (marker, "recovery marker file"),
    ]
    settings_file = Path(settings_path) if settings_path is not None else None
    protected: list[tuple[Path, str]] = [
        (paths.settings_file, "tool settings file"),
        *service_files,
    ]
    if settings_file is not None:
        protected.insert(0, (settings_file, "tool settings file"))
    for protected_path, label in protected:
        if _paths_collide(target_path, protected_path):
            raise SettingsError(f"Configuration path must not point to the {label}")
    if _path_within(target_path, paths.state_dir):
        raise SettingsError(
            "Configuration path must not be placed inside the ownership state directory"
        )
    if is_scheduled_log_or_rotation(target_path, paths):
        raise SettingsError(
            "Configuration path must not point to the scheduled update log or its rotation files"
        )
    log_file = settings.resolved_log_file() if settings is not None else None
    if log_file is not None and _paths_collide(target_path, log_file):
        raise SettingsError("Configuration path must not point to the configured logging file")
    if settings_file is not None:
        for protected_path, label in [(target_path, "configuration target"), *service_files]:
            if _paths_collide(settings_file, protected_path):
                raise SettingsError(f"Settings file must not point to the {label}")
        if is_scheduled_log_or_rotation(settings_file, paths):
            raise SettingsError(
                "Settings file must not point to the scheduled update log or its rotation files"
            )
        if log_file is not None and _paths_collide(settings_file, log_file):
            raise SettingsError("Settings file must not point to the configured logging file")


def validate_log_path(log_path: Path, protected_paths: Iterable[Path | None]) -> None:
    """Refuse a log path that collides with configuration, settings or state files."""
    for protected in protected_paths:
        if protected is None:
            continue
        if _paths_collide(log_path, Path(protected)):
            raise SettingsError(
                "logging.file must not point to the OpenCode configuration, tool settings, "
                "or ownership state file"
            )


def validate_scheduled_log_paths(paths: AppPaths, protected_paths: Iterable[Path | None]) -> None:
    """Refuse a scheduled log or any rotation slot that collides with protected paths."""
    protected = [Path(item) for item in protected_paths if item is not None]
    validate_log_path(scheduled_log_path(paths), protected)
    for protected_path in protected:
        if is_scheduled_log_or_rotation(protected_path, paths):
            raise SettingsError(
                "scheduled update log or its rotation files must not point to protected files"
            )


def _validate_log_not_in_state_dir(log_path: Path, paths: AppPaths) -> None:
    name = log_path.name.casefold()
    if _paths_collide(log_path.parent, paths.state_dir) and (
        name == paths.last_target_file.name.casefold()
        or (name.startswith("state-") and name.endswith(".json"))
        or name.endswith(".recovery.json")
    ):
        raise SettingsError("logging.file must not point to the ownership state file")
    if _paths_collide(log_path.parent, paths.state_dir / "locks"):
        raise SettingsError("logging.file must not be placed inside the lock directory")


def _decode_json_string(token: str) -> str | None:
    try:
        value = json.loads(token)
    except (ValueError, TypeError):
        return None
    return value if isinstance(value, str) else None


def _replace_pair(match: re.Match[str], *, conservative: bool) -> str:
    key_token, separator, value_raw = match.group(1), match.group(2), match.group(3)
    decoded_key = _decode_json_string(key_token)
    key_name = decoded_key if decoded_key is not None else ""
    secret = (
        decoded_key is None
        or bool(_SECRET_KEY_RE.search(key_name))
        or (conservative and key_name not in _SAFE_DIFF_KEYS)
    )
    if secret:
        return f'{key_token}{separator}"***"'
    safe_value = value_raw
    for pattern in _TOKEN_PATTERNS:
        safe_value = pattern.sub("***", safe_value)
    return f'{key_token}{separator}"{safe_value}"'


def redact_secrets_text(
    text: str,
    *,
    extra_secrets: Iterable[str] = (),
    conservative: bool = False,
) -> str:
    """Redact likely secrets from arbitrary text.

    ``conservative=True`` is used for configuration diff lines: every JSON string
    value whose key is not on a small safe allowlist is replaced with ``***``.
    """
    if not text:
        return text
    result = text
    extras = tuple(s for s in extra_secrets if isinstance(s, str) and len(s) >= 4)
    # Sort longest first so shorter fragments do not partially replace longer secrets.
    for secret in sorted(set(extras), key=len, reverse=True):
        result = result.replace(secret, "***")
    result = _JSON_PAIR_RE.sub(
        lambda m: _replace_pair(m, conservative=conservative),
        result,
    )
    result = _REFERENCE_RE.sub("***", result)
    for pattern in _TOKEN_PATTERNS:
        result = pattern.sub("***", result)
    result = _PLAIN_SECRET_PAIR_RE.sub(lambda m: f"{m.group(1)}***", result)
    return result


def redact_diff_line(line: str) -> str:
    return redact_secrets_text(line, conservative=True)


class RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            message = str(record.msg)
        record.msg = safe_display_text(message, max_length=_MAX_LOG_MESSAGE_CHARS)
        record.args = ()
        return True


def scheduled_log_path(paths: AppPaths) -> Path:
    return paths.log_dir / SCHEDULED_LOG_FILENAME


def _scheduled_log_limits(settings: Settings | None) -> tuple[int, int]:
    if settings is None:
        return DEFAULT_SCHEDULED_LOG_MAX_BYTES, DEFAULT_SCHEDULED_LOG_BACKUP_COUNT
    return settings.logging.scheduled_max_bytes, settings.logging.scheduled_backup_count


_LOG_CONTROL_EXCEPT_NEWLINE_RE = re.compile(r"[\x00-\x09\x0b-\x1f\x7f]")


def _clean_log_value(value: object) -> str:
    text = str(value).replace("\r\n", "\n").replace("\r", "\n")
    text = _LOG_CONTROL_EXCEPT_NEWLINE_RE.sub(" ", text)
    if len(text) > _MAX_LOG_MESSAGE_CHARS:
        text = text[:_MAX_LOG_MESSAGE_CHARS] + " ...[truncated]"
    return redact_secrets_text(text)


def _rotate_scheduled_log(path: Path, backup_count: int) -> None:
    for candidate in path.parent.glob(path.name + ".*"):
        suffix = candidate.name[len(path.name) + 1 :]
        if not suffix.isdigit():
            continue
        if backup_count <= 0 or int(suffix) > backup_count:
            try:
                candidate.unlink()
            except OSError:
                pass
    if backup_count <= 0:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return
    oldest = path.with_name(f"{path.name}.{backup_count}")
    if oldest.exists():
        oldest.unlink()
    for index in range(backup_count - 1, 0, -1):
        source = path.with_name(f"{path.name}.{index}")
        target = path.with_name(f"{path.name}.{index + 1}")
        if source.exists():
            os.replace(source, target)
    if path.exists():
        os.replace(path, path.with_name(f"{path.name}.1"))


def _append_scheduled_log(
    paths: AppPaths,
    settings: Settings | None,
    text: str,
    *,
    protected_paths: Iterable[Path | None] = (),
) -> bool:
    max_bytes, backup_count = _scheduled_log_limits(settings)
    path = scheduled_log_path(paths)
    if protected_paths:
        validate_scheduled_log_paths(paths, protected_paths)
    cleaned = _clean_log_value(text)
    if not cleaned.endswith("\n"):
        cleaned += "\n"
    encoded = cleaned.encode("utf-8", "replace")
    try:
        with _SCHEDULED_LOG_LOCK:
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists() and path.stat().st_size > 0:
                if path.stat().st_size + len(encoded) > max(1, int(max_bytes)):
                    _rotate_scheduled_log(path, max(0, int(backup_count)))
            with open(path, "ab") as handle:
                handle.write(encoded)
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except OSError:
                    pass
            if os.name != "nt":
                try:
                    os.chmod(path, 0o600)
                except OSError:
                    pass
    except OSError:
        return False
    return True


def write_scheduled_log_start(
    paths: AppPaths,
    *,
    settings: Settings | None,
    started_at: datetime,
    version: str,
    protected_paths: Iterable[Path | None] = (),
) -> bool:
    timestamp = started_at.isoformat(timespec="seconds")
    line = f"[scheduled-update] {timestamp} started: version={version}\n"
    return _append_scheduled_log(paths, settings, line, protected_paths=protected_paths)


def write_scheduled_log_result(
    paths: AppPaths,
    *,
    settings: Settings | None,
    started_at: datetime,
    finished_at: datetime,
    duration_seconds: float,
    version: str,
    exit_code: int,
    result: str,
    models_processed: int = 0,
    variants_added: int = 0,
    variants_changed: int = 0,
    variants_removed: int = 0,
    no_changes: bool = False,
    message: str | None = None,
    cache_info: str | None = None,
    warnings: Sequence[str] = (),
    errors: Sequence[str] = (),
    target: str | None = None,
    protected_paths: Iterable[Path | None] = (),
) -> bool:
    lines = [
        f"[scheduled-update] {finished_at.isoformat(timespec='seconds')} finished",
        f"  Started: {started_at.isoformat(timespec='seconds')}",
        f"  Finished: {finished_at.isoformat(timespec='seconds')}",
        f"  Version: {safe_display_text(version)}",
        f"  Result: {safe_display_text(result)}",
        f"  Exit code: {int(exit_code)}",
        f"  Duration: {duration_seconds:.2f}s",
        f"  Models processed: {int(models_processed)}",
        f"  Variants added: {int(variants_added)}",
        f"  Variants changed: {int(variants_changed)}",
        f"  Variants removed: {int(variants_removed)}",
        f"  No changes: {'yes' if no_changes else 'no'}",
    ]
    if message:
        lines.append(f"  Message: {safe_display_text(message)}")
    if target:
        lines.append(f"  Target: {safe_display_text(target)}")
    if cache_info:
        lines.append(f"  Cache: {safe_display_text(cache_info)}")
    warning_list = [safe_display_text(item) for item in warnings if safe_display_text(item).strip()]
    error_list = [safe_display_text(item) for item in errors if safe_display_text(item).strip()]
    lines.append(f"  Warnings: {len(warning_list)}")
    for item in warning_list:
        lines.append(f"  Warning: {item}")
    lines.append(f"  Errors: {len(error_list)}")
    for item in error_list:
        lines.append(f"  Error: {item}")
    return _append_scheduled_log(
        paths, settings, "\n".join(lines) + "\n", protected_paths=protected_paths
    )


def read_last_scheduled_log_result(paths: AppPaths) -> str | None:
    candidates = [
        scheduled_log_path(paths),
        scheduled_log_path(paths).with_name(SCHEDULED_LOG_FILENAME + ".1"),
    ]
    for path in candidates:
        try:
            if not path.is_file():
                continue
            with open(path, "rb") as handle:
                handle.seek(0, os.SEEK_END)
                size = handle.tell()
                handle.seek(max(0, size - 128 * 1024))
                text = handle.read().decode("utf-8", "replace")
        except OSError:
            continue
        lines = text.splitlines()
        finished_index = None
        for index, line in enumerate(lines):
            if line.startswith("  Finished:"):
                finished_index = index
        if finished_index is None:
            continue
        values: dict[str, str] = {}
        for line in lines[finished_index:]:
            if not line.startswith("  "):
                continue
            key, separator, value = line.strip().partition(":")
            if separator and key in ("Finished", "Result", "Exit code", "Duration", "No changes"):
                values[key] = value.strip()
        if "Finished" in values and "Result" in values:
            summary = f"finished={values['Finished']}, result={values['Result']}"
            if "Exit code" in values:
                summary += f", exit_code={values['Exit code']}"
            if "Duration" in values:
                summary += f", duration={values['Duration']}"
            if values.get("No changes") == "yes":
                summary += ", no_changes=yes"
            return summary
    return None


def setup_logging(
    settings: Settings,
    *,
    verbose: bool = False,
    quiet: bool = False,
    log_file: Path | None = None,
    dry_run: bool = False,
    paths: AppPaths | None = None,
    protected_paths: Iterable[Path | None] = (),
) -> logging.Logger:
    logger = logging.getLogger("opencode_provider_sync")
    logger.handlers.clear()
    logger.propagate = False
    if verbose:
        level = logging.DEBUG
    elif quiet:
        level = logging.ERROR
    else:
        level = getattr(logging, settings.logging.level.upper(), logging.INFO)
    logger.setLevel(level)

    formatter = logging.Formatter("%(levelname)s: %(message)s")
    stream_handler = logging.StreamHandler(sys.stderr)
    stream_handler.setLevel(level)
    stream_handler.setFormatter(formatter)
    stream_handler.addFilter(RedactingFilter())
    logger.addHandler(stream_handler)

    resolved_log = log_file if log_file is not None else settings.resolved_log_file()
    if resolved_log is not None and not dry_run:
        protected: list[Path | None] = list(protected_paths)
        config_path = settings.resolved_config_path()
        if config_path is not None:
            protected.append(config_path)
        if paths is not None:
            protected.extend(
                [
                    paths.settings_file,
                    paths.last_target_file,
                    scheduled_log_path(paths),
                ]
            )
        validate_log_path(resolved_log, protected)
        if paths is not None:
            if is_scheduled_log_or_rotation(resolved_log, paths):
                raise SettingsError(
                    "logging.file must not point to the scheduled update log or its rotation files"
                )
            _validate_log_not_in_state_dir(resolved_log, paths)
        try:
            resolved_log.parent.mkdir(parents=True, exist_ok=True)
            file_handler = logging.FileHandler(resolved_log, encoding="utf-8")
            file_handler.setLevel(level)
            file_handler.setFormatter(
                logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
            )
            file_handler.addFilter(RedactingFilter())
            logger.addHandler(file_handler)
        except OSError:
            logger.warning("Could not open log file; continuing with stderr logging only")
    return logger
