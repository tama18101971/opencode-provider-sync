from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

import opencode_provider_sync.cli as cli
import opencode_provider_sync.sync as sync
from conftest import FakeClient, IsolatedEnv, make_endpoint, make_endpoints
from opencode_provider_sync.backup import BackupManager
from opencode_provider_sync.config import ConfigDocument
from opencode_provider_sync.errors import NetworkError
from opencode_provider_sync.logging_utils import (
    DEFAULT_SCHEDULED_LOG_BACKUP_COUNT,
    DEFAULT_SCHEDULED_LOG_MAX_BYTES,
    SCHEDULED_LOG_FILENAME,
    read_last_scheduled_log_result,
    scheduled_log_path,
    write_scheduled_log_result,
    write_scheduled_log_start,
)
from opencode_provider_sync.paths import AppPaths
from opencode_provider_sync.scheduler import ScheduleResult
from opencode_provider_sync.settings import LoggingSettings, Settings
from opencode_provider_sync.state import FileLock, StateStore

MODEL = "deepseek/test-model"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


def _config() -> str:
    return (
        "{\n"
        '  "$schema": "https://opencode.ai/config.json",\n'
        f'  "model": "openrouter/{MODEL}",\n'
        '  "providers": {"acme": {"apiKey": "sk-acme-secret-123456"}},\n'
        "}\n"
    )


def _endpoints() -> list[Any]:
    return make_endpoints(
        MODEL,
        make_endpoint("venice/fp8", "Venice", prompt="0.000001", completion="0.000002"),
        make_endpoint("together/fp8", "Together", prompt="0.000002", completion="0.000001"),
    )


def _patch_fake(monkeypatch: pytest.MonkeyPatch, fake: FakeClient) -> None:
    monkeypatch.setattr(cli, "OpenRouterClient", lambda *args, **kwargs: fake)
    monkeypatch.setattr(sync, "OpenRouterClient", lambda *args, **kwargs: fake)


class _FakeScheduler:
    def __init__(self, **kwargs: Any) -> None:
        pass

    def status(self, **kwargs: Any) -> ScheduleResult:
        return ScheduleResult(True, "fake", "status", "Fake schedule status")


@pytest.fixture
def env(isolated_env: IsolatedEnv) -> IsolatedEnv:
    return isolated_env


def test_scheduled_log_defaults_and_paths(tmp_path: Path) -> None:
    logging_settings = Settings().logging
    assert logging_settings.scheduled_max_bytes == DEFAULT_SCHEDULED_LOG_MAX_BYTES == 1024 * 1024
    assert logging_settings.scheduled_backup_count == DEFAULT_SCHEDULED_LOG_BACKUP_COUNT == 3
    for platform in ("win32", "linux", "darwin"):
        paths = AppPaths.resolve(
            env={"OPENCODE_PROVIDER_SYNC_HOME": str(tmp_path / f"app-{platform}")},
            platform=platform,
        )
        assert scheduled_log_path(paths) == paths.log_dir / SCHEDULED_LOG_FILENAME
        assert scheduled_log_path(paths).name == "scheduled-update.log"


def test_scheduled_log_contains_required_fields_and_redacts_secrets(tmp_path: Path) -> None:
    paths = AppPaths.resolve(
        env={"OPENCODE_PROVIDER_SYNC_HOME": str(tmp_path / "app")}, platform="linux"
    )
    settings = Settings()
    started = datetime(2026, 12, 16, 14, 13, 0, tzinfo=timezone(timedelta(hours=3)))
    finished = started + timedelta(seconds=3, milliseconds=250)
    assert write_scheduled_log_start(paths, settings=settings, started_at=started, version="0.2.0")
    ok = write_scheduled_log_result(
        paths,
        settings=settings,
        started_at=started,
        finished_at=finished,
        duration_seconds=3.25,
        version="0.2.0",
        exit_code=0,
        result="no_changes",
        models_processed=2,
        variants_added=1,
        variants_changed=2,
        variants_removed=3,
        no_changes=True,
        message="No changes: configuration is already up to date.",
        cache_info="used (endpoints:cache-fresh=2)",
        warnings=[
            "apiKey: sk-or-v1-abcdef123456",
            "Authorization: Bearer abcdef123456",
        ],
        errors=["password=hunter2"],
        target=str(tmp_path / "opencode.jsonc"),
    )
    assert ok is True
    text = scheduled_log_path(paths).read_text(encoding="utf-8")
    for expected in (
        "started: version=0.2.0",
        "Started: 2026-12-16T14:13:00+03:00",
        "Finished: 2026-12-16T14:13:03+03:00",
        "Version: 0.2.0",
        "Result: no_changes",
        "Exit code: 0",
        "Duration: 3.25s",
        "Models processed: 2",
        "Variants added: 1",
        "Variants changed: 2",
        "Variants removed: 3",
        "No changes: yes",
        "Message: No changes: configuration is already up to date.",
        "Cache: used (endpoints:cache-fresh=2)",
        "Warnings: 2",
        "Errors: 1",
    ):
        assert expected in text
    for secret in ("sk-or-v1-abcdef123456", "abcdef123456", "hunter2"):
        assert secret not in text
    assert "***" in text
    summary = read_last_scheduled_log_result(paths)
    assert summary is not None
    assert "result=no_changes" in summary
    assert "exit_code=0" in summary
    assert "duration=3.25s" in summary
    assert "no_changes=yes" in summary


def test_scheduled_log_rotation_is_bounded(tmp_path: Path) -> None:
    paths = AppPaths.resolve(
        env={"OPENCODE_PROVIDER_SYNC_HOME": str(tmp_path / "app")}, platform="linux"
    )
    settings = Settings(logging=LoggingSettings(scheduled_max_bytes=350, scheduled_backup_count=2))
    started = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)
    for index in range(8):
        write_scheduled_log_result(
            paths,
            settings=settings,
            started_at=started,
            finished_at=started + timedelta(seconds=index + 1),
            duration_seconds=1.0,
            version="0.2.0",
            exit_code=0,
            result="success",
            message=f"run-{index} " + "x" * 120,
        )
    log = scheduled_log_path(paths)
    files = sorted(p.name for p in log.parent.glob("scheduled-update.log*"))
    assert files == [
        "scheduled-update.log",
        "scheduled-update.log.1",
        "scheduled-update.log.2",
    ]
    assert not log.with_name("scheduled-update.log.3").exists()
    combined = "\n".join((log.parent / name).read_text(encoding="utf-8") for name in files)
    assert "run-7" in combined
    assert "run-0" not in combined
    # Missing/empty archive rotation and zero backup count remain bounded.
    streamlined = Settings(
        logging=LoggingSettings(scheduled_max_bytes=120, scheduled_backup_count=0)
    )
    for index in range(4):
        write_scheduled_log_result(
            paths,
            settings=streamlined,
            started_at=started,
            finished_at=started,
            duration_seconds=1.0,
            version="0.2.0",
            exit_code=0,
            result="success",
            message=f"single-{index} " + "y" * 80,
        )
    files = sorted(p.name for p in log.parent.glob("scheduled-update.log*"))
    assert files == ["scheduled-update.log"]


def test_update_writes_scheduled_log_and_quiet_suppresses_console_only(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    _patch_fake(monkeypatch, FakeClient({MODEL: _endpoints()}))
    assert cli.main(["update", "--config", str(target), "--yes", "--quiet"]) == 0
    assert capsys.readouterr().out == ""
    log_path = scheduled_log_path(env.paths)
    assert log_path.is_file()
    text = log_path.read_text(encoding="utf-8")
    for expected in (
        "Started:",
        "Finished:",
        "Version: 0.2.0",
        "Result: success",
        "Exit code: 0",
        "Duration:",
        "Models processed: 1",
        "Variants added: 3",
        "Variants changed: 0",
        "Variants removed: 0",
        "No changes: no",
        "Cache: not used",
        "Warnings: 0",
        "Errors: 0",
    ):
        assert expected in text
    assert "sk-acme-secret-123456" not in text
    assert "$schema" not in text
    assert "Provider:" not in text

    # Second run has no changes, still exit code 0 and a persistent no-changes entry.
    assert cli.main(["update", "--config", str(target), "--yes", "--quiet"]) == 0
    assert capsys.readouterr().out == ""
    second = log_path.read_text(encoding="utf-8")
    assert second.count("finished") == 2
    assert "Result: no_changes" in second
    assert "No changes: yes" in second
    assert "No changes: configuration is already up to date." in second
    assert "Variants added: 0" in second
    last = read_last_scheduled_log_result(env.paths)
    assert last is not None and "result=no_changes" in last and "no_changes=yes" in last


def test_update_records_cache_usage_in_scheduled_log(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    _patch_fake(monkeypatch, FakeClient({MODEL: _endpoints()}, source="cache-fresh"))
    assert cli.main(["update", "--config", str(target), "--yes", "--quiet"]) == 0
    capsys.readouterr()
    text = scheduled_log_path(env.paths).read_text(encoding="utf-8")
    assert "Cache: used (endpoints:cache-fresh=1)" in text


def test_dry_run_writes_no_scheduled_log(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    _patch_fake(monkeypatch, FakeClient({MODEL: _endpoints()}))
    assert cli.main(["update", "--config", str(target), "--dry-run", "--diff"]) == 0
    capsys.readouterr()
    assert not scheduled_log_path(env.paths).exists()
    assert not env.paths.log_dir.exists()


def test_update_failure_returns_nonzero_and_is_logged(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    temporary = NetworkError("temporary OpenRouter timeout")
    _patch_fake(monkeypatch, FakeClient({MODEL: temporary}))
    assert cli.main(["update", "--config", str(target), "--yes", "--quiet"]) == 1
    assert capsys.readouterr().out == ""
    text = scheduled_log_path(env.paths).read_text(encoding="utf-8")
    assert "Result: failed" in text
    assert "Exit code: 1" in text
    assert "Models processed: 1" in text
    assert "Errors: 1" in text
    assert "temporary OpenRouter timeout" in text
    assert "sk-acme-secret-123456" not in text

    # Errors raised before run_update (invalid config) still produce a log entry.
    log_path = scheduled_log_path(env.paths)
    log_path.unlink()
    target.write_text('{"providers": {', encoding="utf-8")
    assert cli.main(["update", "--config", str(target), "--yes", "--quiet"]) == 1
    assert capsys.readouterr().out == ""
    error_text = log_path.read_text(encoding="utf-8")
    assert "Result: failed" in error_text
    assert "Exit code: 1" in error_text
    assert "Errors: 1" in error_text
    assert "sk-acme-secret-123456" not in error_text


def test_status_reports_scheduled_log_path_and_last_result(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "Scheduler", _FakeScheduler)
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    assert cli.main(["status", "--config", str(target)]) == 0
    out = capsys.readouterr().out
    assert f"Scheduled update log: {scheduled_log_path(env.paths)}" in out
    assert "Last scheduled update: none recorded" in out

    _patch_fake(monkeypatch, FakeClient({MODEL: _endpoints()}))
    assert cli.main(["update", "--config", str(target), "--yes", "--quiet"]) == 0
    capsys.readouterr()
    assert cli.main(["status", "--config", str(target)]) == 0
    out2 = capsys.readouterr().out
    assert f"Scheduled update log: {scheduled_log_path(env.paths)}" in out2
    assert "Last scheduled update: finished=" in out2
    assert "result=success" in out2
    assert "exit_code=0" in out2
    assert "sk-acme-secret-123456" not in out2


def test_update_warnings_are_recorded_in_scheduled_log(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = env.project / "opencode.jsonc"
    text = (
        "{\n"
        f'  "model": "openrouter/{MODEL}",\n'
        '  "providers": {"openrouter": {"models": {\n'
        f'    "{MODEL}": {{"variants": [{{"id": "Provider: Venice", "body": {{}}}}]}}\n'
        "  }}}\n"
        "}\n"
    )
    _write(target, text)
    _patch_fake(monkeypatch, FakeClient({MODEL: _endpoints()}))
    assert cli.main(["update", "--config", str(target), "--yes", "--quiet"]) == 0
    assert capsys.readouterr().out == ""
    log_text = scheduled_log_path(env.paths).read_text(encoding="utf-8")
    assert "Warnings: 1" in log_text
    assert "Conflict:" in log_text
    assert "Provider: Venice" in log_text
    assert "sk-acme-secret-123456" not in log_text


def test_time_limit_recovery_with_stale_lock_and_temp_file(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    # Simulate a previous run hard-terminated at the 15-minute limit: the OS has
    # released the advisory lock, but the lock file and an orphaned temp file remain.
    lock_path = env.paths.lock_file_for_target(target)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_bytes(b"\0")
    orphan = target.parent / ".opencode.jsonc.orphan.tmp"
    orphan.write_bytes(b"partial")
    _patch_fake(monkeypatch, FakeClient({MODEL: _endpoints()}))
    assert cli.main(["update", "--config", str(target), "--yes", "--quiet"]) == 0
    assert capsys.readouterr().out == ""
    doc = ConfigDocument.load(target, strict=True)
    variants = doc.openrouter_models_v2()[MODEL]["variants"]
    assert [item["id"] for item in variants] == [
        "Provider: Venice",
        "Provider: Together",
        "Provider: Auto (OpenRouter)",
    ]
    backups = BackupManager(env.paths.backups_dir_for_target(target)).list_backups()
    assert len(backups) == 1
    state, _ = StateStore(env.paths, target).load()
    assert MODEL in state.models
    # The advisory lock is released after the update and can be acquired immediately.
    with FileLock(lock_path, timeout=0.0):
        pass
    # No new temporary file from our transaction is left behind.
    temp_files = sorted(p.name for p in target.parent.iterdir() if p.name.endswith(".tmp"))
    assert temp_files == [orphan.name]


def test_scheduled_log_write_failure_does_not_break_update(
    env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = env.project / "opencode.jsonc"
    _write(target, _config())
    _patch_fake(monkeypatch, FakeClient({MODEL: _endpoints()}))
    # Make the log directory path a file so writing the log fails cleanly.
    env.paths.log_dir.parent.mkdir(parents=True, exist_ok=True)
    env.paths.log_dir.write_text("not a directory", encoding="utf-8")
    assert cli.main(["update", "--config", str(target), "--yes", "--quiet"]) == 0
    assert capsys.readouterr().out == ""
    assert "Provider: Venice" in target.read_text(encoding="utf-8")
