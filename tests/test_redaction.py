from __future__ import annotations

import logging
from pathlib import Path

from opencode_provider_sync.logging_utils import (
    RedactingFilter,
    redact_diff_line,
    redact_secrets_text,
    setup_logging,
)
from opencode_provider_sync.settings import LoggingSettings, Settings


def test_redact_secret_keys_and_token_patterns() -> None:
    line = (
        '{"apiKey": "sk-or-v1-abcdef123456", "token": "tok-123", '
        '"Authorization": "Bearer abcdef123456", "password": "p", '
        '"name": "Venice", "model": "openrouter/deepseek/test-model"}'
    )
    redacted = redact_secrets_text(line)
    for secret in ("sk-or-v1-abcdef123456", "tok-123", "Bearer abcdef123456", '"p"'):
        assert secret not in redacted
    assert "Venice" in redacted
    assert "openrouter/deepseek/test-model" in redacted
    assert "sk-or-v1-abcdef123456" not in redact_secrets_text("key sk-or-v1-abcdef123456 leaked")
    assert "Bearer abcdef123456" not in redact_secrets_text("Authorization: Bearer abcdef123456")
    assert "***" in redact_secrets_text(
        "secret=supersecretvalue", extra_secrets=["supersecretvalue"]
    )
    # Plain-text/comment-style secret assignments are redacted too.
    assert "hunter2" not in redact_secrets_text("// password: hunter2")
    assert "hunter2" not in redact_secrets_text("token=abc123 other=ok")
    assert "other=ok" in redact_secrets_text("token=abc123 other=ok")


def test_conservative_diff_redaction_hides_unknown_values() -> None:
    lines = [
        '-    "apiKey": "sk-secret-value",',
        '-    "theme": "my-theme",',
        '-    "model": "openrouter/deepseek/test-model",',
        '-    "id": "Provider: Venice",',
        '-    "allow_fallbacks": "false",',
        '+    "id": "Provider: Venice",',
        '     "environment": {"SOME_VAR": "plain-secret"},',
        " // note: password: comment-secret",
    ]
    redacted = [redact_diff_line(line) for line in lines]
    joined = "\n".join(redacted)
    for secret in ("sk-secret-value", "my-theme", "plain-secret", "comment-secret"):
        assert secret not in joined
    assert "Provider: Venice" in joined
    assert "openrouter/deepseek/test-model" in joined
    assert redacted[4] == lines[4]
    # Diff marker and structure preserved.
    assert redacted[1].startswith('-    "theme": "***",')


def test_redacting_filter_cleans_log_records() -> None:
    record = logging.LogRecord(
        name="opencode_provider_sync",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="request failed with %s",
        args=("sk-or-v1-1234567890abcdef",),
        exc_info=None,
    )
    assert RedactingFilter().filter(record) is True
    assert "sk-or-v1-1234567890abcdef" not in record.getMessage()
    assert "***" in record.getMessage()


def test_setup_logging_levels_and_file_redaction(tmp_path: Path) -> None:
    log_file = tmp_path / "logs" / "tool.log"
    settings = Settings(logging=LoggingSettings(level="DEBUG", file=str(log_file)))
    logger = setup_logging(settings, verbose=False, quiet=False, dry_run=False)
    logger.info("apiKey=%s", "sk-secret-123456")
    for handler in logger.handlers:
        handler.flush()
        handler.close()
    logger.handlers.clear()
    text = log_file.read_text(encoding="utf-8")
    assert "sk-secret-123456" not in text
    assert "apiKey=***" in text

    # Dry run must not create a log file.
    dry_log = tmp_path / "logs" / "dry.log"
    settings_dry = Settings(logging=LoggingSettings(file=str(dry_log)))
    logger_dry = setup_logging(settings_dry, dry_run=True)
    logger_dry.error("something happened")
    for handler in logger_dry.handlers:
        handler.close()
    logger_dry.handlers.clear()
    assert not dry_log.exists()

    quiet_logger = setup_logging(settings, quiet=True)
    assert quiet_logger.level == logging.ERROR
    for handler in quiet_logger.handlers:
        handler.close()
    quiet_logger.handlers.clear()
