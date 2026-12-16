"""Logging setup and secret redaction used for logs and diffs."""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import threading
from collections.abc import Iterable, Sequence
from datetime import datetime
from pathlib import Path

from .paths import AppPaths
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
        record.msg = redact_secrets_text(message)
        record.args = ()
        return True


def scheduled_log_path(paths: AppPaths) -> Path:
    return paths.log_dir / SCHEDULED_LOG_FILENAME


def _scheduled_log_limits(settings: Settings | None) -> tuple[int, int]:
    if settings is None:
        return DEFAULT_SCHEDULED_LOG_MAX_BYTES, DEFAULT_SCHEDULED_LOG_BACKUP_COUNT
    return settings.logging.scheduled_max_bytes, settings.logging.scheduled_backup_count


def _clean_log_value(value: object) -> str:
    text = str(value).replace("\r\n", "\n").replace("\r", "\n")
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


def _append_scheduled_log(paths: AppPaths, settings: Settings | None, text: str) -> bool:
    max_bytes, backup_count = _scheduled_log_limits(settings)
    path = scheduled_log_path(paths)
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
) -> bool:
    timestamp = started_at.isoformat(timespec="seconds")
    line = f"[scheduled-update] {timestamp} started: version={version}\n"
    return _append_scheduled_log(paths, settings, line)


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
) -> bool:
    lines = [
        f"[scheduled-update] {finished_at.isoformat(timespec='seconds')} finished",
        f"  Started: {started_at.isoformat(timespec='seconds')}",
        f"  Finished: {finished_at.isoformat(timespec='seconds')}",
        f"  Version: {version}",
        f"  Result: {result}",
        f"  Exit code: {exit_code}",
        f"  Duration: {duration_seconds:.2f}s",
        f"  Models processed: {models_processed}",
        f"  Variants added: {variants_added}",
        f"  Variants changed: {variants_changed}",
        f"  Variants removed: {variants_removed}",
        f"  No changes: {'yes' if no_changes else 'no'}",
    ]
    if message:
        lines.append(f"  Message: {message}")
    if target:
        lines.append(f"  Target: {target}")
    if cache_info:
        lines.append(f"  Cache: {cache_info}")
    warning_list = [str(item) for item in warnings if str(item).strip()]
    error_list = [str(item) for item in errors if str(item).strip()]
    lines.append(f"  Warnings: {len(warning_list)}")
    for item in warning_list:
        lines.append(f"  Warning: {item}")
    lines.append(f"  Errors: {len(error_list)}")
    for item in error_list:
        lines.append(f"  Error: {item}")
    return _append_scheduled_log(paths, settings, "\n".join(lines) + "\n")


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
