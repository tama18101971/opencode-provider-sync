from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from opencode_provider_sync.errors import SchedulerError
from opencode_provider_sync.paths import AppPaths
from opencode_provider_sync.scheduler import Scheduler, build_scheduled_command, validate_time


class FakeRunner:
    def __init__(
        self,
        responses: list[tuple[int, str, str]] | None = None,
        handler: Any = None,
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self.responses = list(responses or [])
        self.handler = handler

    def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        call = {"args": list(args), **kwargs}
        self.calls.append(call)
        if self.handler is not None:
            return self.handler(args, **kwargs)
        if self.responses:
            rc, out, err = self.responses.pop(0)
        else:
            rc, out, err = 0, "", ""
        return subprocess.CompletedProcess(args, rc, out, err)


def _paths(tmp_path: Path) -> AppPaths:
    return AppPaths.resolve(
        env={"OPENCODE_PROVIDER_SYNC_HOME": str(tmp_path / "app")}, platform="linux"
    )


def test_build_scheduled_command_and_validate_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("opencode_provider_sync.scheduler.shutil.which", lambda _name: None)
    command = build_scheduled_command(config_path=tmp_path / "my config.jsonc")
    assert command[1:3] == ["-m", "opencode_provider_sync"]
    assert command[-4:] == ["--config", str(tmp_path / "my config.jsonc"), "update", "--yes"] or (
        "update" in command and "--yes" in command and "--quiet" in command
    )
    assert "update" in command and "--yes" in command and "--quiet" in command
    settings_command = build_scheduled_command(settings_file=tmp_path / "s.toml")
    assert "--settings" in settings_command
    assert validate_time("08:00") == (8, 0)
    assert validate_time("23:59") == (23, 59)
    for bad in ("8:00", "24:00", "12:60", "ab:cd", ""):
        with pytest.raises(SchedulerError):
            validate_time(bad)


def test_windows_install_dry_run_and_real(tmp_path: Path) -> None:
    runner = FakeRunner()
    scheduler = Scheduler(platform="win32", home=tmp_path, paths=_paths(tmp_path), run_fn=runner)
    command = [
        "C:\\Program Files\\Python\\python.exe",
        "-m",
        "opencode_provider_sync",
        "update",
        "--yes",
    ]
    dry = scheduler.install(
        task_name="OpenCodeProviderSync", time="08:00", command=command, dry_run=True
    )
    assert dry.dry_run is True and dry.ok and "schtasks.exe" in dry.detail
    assert runner.calls == []

    result = scheduler.install(task_name="OpenCodeProviderSync", time="08:00", command=command)
    assert result.ok and result.platform == "windows"
    assert len(runner.calls) == 1
    args = runner.calls[0]["args"]
    assert args[:4] == ["schtasks.exe", "/Create", "/TN", "OpenCodeProviderSync"]
    assert "/SC" in args and "/ST" in args and args[args.index("/ST") + 1] == "08:00"
    tr = args[args.index("/TR") + 1]
    assert "update" in tr and "--yes" in tr


def test_windows_scheduler_failure_and_uninstall_and_status(tmp_path: Path) -> None:
    runner = FakeRunner([(1, "", "ERROR: Access is denied")])
    scheduler = Scheduler(platform="win32", home=tmp_path, paths=_paths(tmp_path), run_fn=runner)
    with pytest.raises(SchedulerError, match="Access is denied"):
        scheduler.install(task_name="T", time="08:00", command=["cmd"])

    # Status installed
    runner2 = FakeRunner([(0, "TaskName: T\r\nStatus: Ready\r\n", "")])
    scheduler2 = Scheduler(platform="win32", home=tmp_path, paths=_paths(tmp_path), run_fn=runner2)
    status = scheduler2.status(task_name="T")
    assert status.ok and "TaskName: T" in status.detail

    # Uninstall success
    runner3 = FakeRunner([(0, "SUCCESS", "")])
    scheduler3 = Scheduler(platform="win32", home=tmp_path, paths=_paths(tmp_path), run_fn=runner3)
    un = scheduler3.uninstall(task_name="T")
    assert un.ok and "deleted" in un.detail
    assert runner3.calls[0]["args"] == ["schtasks.exe", "/Delete", "/TN", "T", "/F"]

    # Uninstall when task is missing: delete fails, query fails -> treated as not installed.
    runner4 = FakeRunner([(1, "", "cannot find"), (1, "", "cannot find")])
    scheduler4 = Scheduler(platform="win32", home=tmp_path, paths=_paths(tmp_path), run_fn=runner4)
    un2 = scheduler4.uninstall(task_name="Missing")
    assert un2.ok and "not installed" in un2.detail


def test_cron_install_replace_status_uninstall(tmp_path: Path) -> None:
    state = {"text": "MAILTO=me\n15 3 * * * /usr/bin/other-job\n"}

    def handler(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args == ["crontab", "-l"]:
            return subprocess.CompletedProcess(args, 0, state["text"], "")
        if args == ["crontab", "-"]:
            state["text"] = kwargs.get("input", "")
        return subprocess.CompletedProcess(args, 0, "", "")

    runner = FakeRunner(handler=handler)
    scheduler = Scheduler(platform="linux", home=tmp_path, paths=_paths(tmp_path), run_fn=runner)
    dry = scheduler.install(
        task_name="TaskA", time="08:00", command=["python", "tool"], dry_run=True
    )
    assert dry.dry_run and "08:00" in dry.detail
    assert all(call["args"] != ["crontab", "-"] for call in runner.calls)

    result = scheduler.install(task_name="TaskA", time="08:00", command=["python", "tool"])
    assert result.ok
    write_calls = [c for c in runner.calls if c["args"] == ["crontab", "-"]]
    assert len(write_calls) == 1
    new_text = state["text"]
    assert "MAILTO=me" in new_text
    assert "15 3 * * * /usr/bin/other-job" in new_text
    assert "# opencode-provider-sync:TaskA" in new_text
    assert "0 8 * * * python tool" in new_text
    assert "scheduled-update.log" in new_text

    # Reinstalling replaces the block instead of duplicating it.
    scheduler2 = scheduler
    scheduler2.install(task_name="TaskA", time="09:30", command=["python", "tool"])
    assert state["text"].count("# opencode-provider-sync:TaskA") == 1
    assert "30 9 * * * python tool" in state["text"]
    assert "0 8 * * *" not in state["text"]

    status_installed = scheduler2.status(task_name="TaskA")
    assert "installed" in status_installed.detail and "not installed" not in status_installed.detail
    status_missing = scheduler2.status(task_name="Other")
    assert "not installed" in status_missing.detail

    uninstall = scheduler2.uninstall(task_name="TaskA")
    assert uninstall.ok
    assert "# opencode-provider-sync:TaskA" not in state["text"]
    assert "MAILTO=me" in state["text"]
    assert "15 3 * * * /usr/bin/other-job" in state["text"]
    # Second uninstall is a no-op.
    noop = scheduler2.uninstall(task_name="TaskA")
    assert "No opencode-provider-sync crontab entry" in noop.detail


def test_cron_no_crontab_error(tmp_path: Path) -> None:
    runner = FakeRunner(
        handler=lambda args, **kwargs: subprocess.CompletedProcess(
            args, 1, "", "crontab: command not found"
        )
    )
    scheduler = Scheduler(platform="linux", home=tmp_path, paths=_paths(tmp_path), run_fn=runner)
    with pytest.raises(SchedulerError):
        scheduler.install(task_name="T", time="08:00", command=["x"])
    status = scheduler.status(task_name="T")
    assert "unavailable" in status.detail


def test_launchd_install_status_uninstall(tmp_path: Path) -> None:
    runner = FakeRunner([(0, "", "")])
    scheduler = Scheduler(
        platform="darwin", home=tmp_path / "home", paths=_paths(tmp_path), run_fn=runner, uid=501
    )
    command = [
        "/usr/bin/python3",
        "-m",
        "opencode_provider_sync",
        "update",
        "--yes",
        "--config",
        "/tmp/a & <b>.jsonc",
    ]
    dry = scheduler.install(task_name="TaskA", time="08:00", command=command, dry_run=True)
    assert dry.dry_run and "launchd" in dry.detail
    assert not (tmp_path / "home").exists()

    result = scheduler.install(task_name="TaskA", time="08:00", command=command)
    assert result.ok
    plist = (
        tmp_path / "home" / "Library" / "LaunchAgents" / "com.opencode-provider-sync.TaskA.plist"
    )
    assert plist.is_file()
    text = plist.read_text(encoding="utf-8")
    assert "<key>Hour</key>" in text and "<integer>8</integer>" in text
    assert "<key>Minute</key>" in text and "<integer>0</integer>" in text
    assert "a &amp; &lt;b&gt;.jsonc" in text
    assert "<key>RunAtLoad</key>" in text and "<false/>" in text
    assert runner.calls[-1]["args"] == ["launchctl", "bootstrap", "gui/501", str(plist)]
    assert scheduler.status(task_name="TaskA").detail.startswith("launchd agent: installed")

    uninstall = scheduler.uninstall(task_name="TaskA")
    assert uninstall.ok and not plist.exists()
    assert runner.calls[-1]["args"] == ["launchctl", "bootout", "gui/501", str(plist)]
    assert "not installed" in scheduler.uninstall(task_name="TaskA").detail


def test_launchd_failure_reports_error(tmp_path: Path) -> None:
    runner = FakeRunner([(5, "", "Bootstrap failed")])
    scheduler = Scheduler(
        platform="darwin", home=tmp_path / "home", paths=_paths(tmp_path), run_fn=runner, uid=1
    )
    with pytest.raises(SchedulerError, match="Bootstrap failed"):
        scheduler.install(task_name="T", time="08:00", command=["python"])
