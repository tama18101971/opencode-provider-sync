"""Logging setup and secret redaction used for logs and diffs."""

from __future__ import annotations

import json
import logging
import re
import sys
from collections.abc import Iterable
from pathlib import Path

from .settings import Settings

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
