from __future__ import annotations

import base64
import codecs
import subprocess
from pathlib import Path
from typing import Any

import pytest

from opencode_provider_sync import scheduler as scheduler_module
from opencode_provider_sync.errors import SchedulerError
from opencode_provider_sync.paths import AppPaths
from opencode_provider_sync.scheduler import (
    Scheduler,
    build_scheduled_command,
    decode_windows_output,
    validate_time,
)


class FakeRunner:
    def __init__(
        self,
        responses: list[tuple[int, Any, Any]] | None = None,
        handler: Any = None,
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self.responses = list(responses or [])
        self.handler = handler

    def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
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


def _ps_values(**values: str) -> str:
    return "\n".join(f"{key}={value}" for key, value in values.items()) + "\n"


def _b64(value: str) -> str:
    return base64.b64encode(value.encode("utf-8")).decode("ascii")


def _decode_script(call: dict[str, Any]) -> str:
    args = call["args"]
    assert args[0] == "powershell.exe"
    index = args.index("-EncodedCommand")
    return base64.b64decode(args[index + 1]).decode("utf-16-le")


def _win_scheduler(tmp_path: Path, runner: Any) -> Scheduler:
    return Scheduler(platform="win32", home=tmp_path, paths=_paths(tmp_path), run_fn=runner)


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


def test_windows_install_dry_run_has_no_side_effects(tmp_path: Path) -> None:
    runner = FakeRunner()
    scheduler = _win_scheduler(tmp_path, runner)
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
    assert dry.dry_run is True and dry.ok
    assert "Would register daily Windows scheduled task 'OpenCodeProviderSync'" in dry.detail
    for expected in (
        "StartWhenAvailable=true",
        "WakeToRun=false",
        "DisallowStartIfOnBatteries=false",
        "StopIfGoingOnBatteries=false",
        "MultipleInstances=IgnoreNew",
        "ExecutionTimeLimit=PT15M",
        "RestartCount=3",
        "RestartInterval=PT5M",
    ):
        assert expected in dry.detail
    assert runner.calls == []
    assert not (tmp_path / "app").exists()


def test_windows_install_script_settings_and_safe_arguments(tmp_path: Path) -> None:
    runner = FakeRunner([(0, _ps_values(OCPS_RESULT="ok"), "")])
    scheduler = _win_scheduler(tmp_path, runner)
    config_path = "C:\\Users\\Test User\\Мои документы\\opencode.jsonc"
    command = [
        "C:\\Program Files\\OpenCode Sync\\opencode-provider-sync.cmd",
        "update",
        "--yes",
        "--quiet",
        "--config",
        config_path,
        "--settings",
        "C:\\Users\\Test User\\config files\\tool.toml",
    ]
    task_name = "OpenCodeProviderSync"
    result = scheduler.install(task_name=task_name, time="08:00", command=command)
    assert result.ok and result.platform == "windows"
    assert "registered daily at 08:00" in result.detail
    assert "interactive logon" in result.detail
    assert "no admin required" in result.detail
    assert len(runner.calls) == 1
    call = runner.calls[0]
    assert call.get("shell", False) is False
    assert "powershell.exe" == call["args"][0]
    assert "-NoProfile" in call["args"]
    assert "-NonInteractive" in call["args"]
    script = _decode_script(call)
    assert script.isascii()
    for expected in (
        "Register-ScheduledTask",
        "-Force",
        "-StartWhenAvailable",
        "-WakeToRun:$false",
        "-AllowStartIfOnBatteries",
        "-DontStopIfGoingOnBatteries",
        "-MultipleInstances IgnoreNew",
        "-ExecutionTimeLimit (New-TimeSpan -Minutes 15)",
        "-RestartCount 3",
        "-RestartInterval (New-TimeSpan -Minutes 5)",
        "LogonType Interactive",
        "RunLevel Limited",
        "GetCurrent().Name",
    ):
        assert expected in script
    # User-controlled values are passed through environment variables, not interpolated
    # into the script or command line.
    assert task_name not in script
    assert config_path not in script
    assert task_name not in call["args"]
    assert all(config_path not in arg for arg in call["args"])
    env = call["env"]
    assert env["OCPS_TASK_NAME"] == task_name
    assert env["OCPS_TIME"] == "08:00"
    assert env["OCPS_EXECUTABLE"] == command[0]
    assert env["OCPS_ARGUMENTS"] == subprocess.list2cmdline(command[1:])
    assert config_path in env["OCPS_ARGUMENTS"]
    assert command[0] in env["OCPS_EXECUTABLE"]
    assert "\\" in env["OCPS_ARGUMENTS"]


def test_windows_reinstall_is_idempotent(tmp_path: Path) -> None:
    ok = _ps_values(OCPS_RESULT="ok")
    runner = FakeRunner([(0, ok, ""), (0, ok, "")])
    scheduler = _win_scheduler(tmp_path, runner)
    command = ["C:\\Program Files\\python.exe", "-m", "opencode_provider_sync"]
    first = scheduler.install(task_name="TaskA", time="08:00", command=command)
    second = scheduler.install(task_name="TaskA", time="09:15", command=command)
    assert first.ok and second.ok
    assert len(runner.calls) == 2
    for call in runner.calls:
        script = _decode_script(call)
        assert "Register-ScheduledTask" in script
        assert "-Force" in script
    assert runner.calls[1]["env"]["OCPS_TIME"] == "09:15"


def test_windows_install_failure_and_uninstall_and_status(tmp_path: Path) -> None:
    runner = FakeRunner(
        [
            (
                1,
                _ps_values(
                    OCPS_RESULT="error",
                    OCPS_CATEGORY="PermissionDenied",
                    OCPS_HRESULT="-2147024891",
                    OCPS_MESSAGE_B64=_b64("Отказано в доступе"),
                ),
                "",
            )
        ]
    )
    scheduler = _win_scheduler(tmp_path, runner)
    with pytest.raises(SchedulerError, match="Access denied") as info:
        scheduler.install(task_name="T", time="08:00", command=["cmd"])
    assert "Отказано в доступе" in str(info.value)

    runner_generic = FakeRunner(
        [
            (
                1,
                _ps_values(
                    OCPS_RESULT="error",
                    OCPS_CATEGORY="NotSpecified",
                    OCPS_HRESULT="-1",
                    OCPS_MESSAGE_B64=_b64("Task Scheduler service unavailable"),
                ),
                "",
            )
        ]
    )
    with pytest.raises(SchedulerError, match="Could not register") as generic_info:
        _win_scheduler(tmp_path, runner_generic).install(
            task_name="T", time="08:00", command=["cmd"]
        )
    assert "service unavailable" in str(generic_info.value)

    # Status installed ignores localized first line / unrelated output.
    runner2 = FakeRunner([(0, "Папка: \\\r\n" + _ps_values(OCPS_STATUS="installed"), "")])
    status = _win_scheduler(tmp_path, runner2).status(task_name="OpenCodeProviderSync")
    assert status.ok and status.installed is True
    assert status.detail == "Scheduled task 'OpenCodeProviderSync': installed"
    assert status.detail != "Scheduled task 'OpenCodeProviderSync': Папка: \\"

    runner_missing = FakeRunner([(0, _ps_values(OCPS_STATUS="not_installed"), "")])
    missing = _win_scheduler(tmp_path, runner_missing).status(task_name="OpenCodeProviderSync")
    assert missing.ok and missing.installed is False
    assert missing.detail == "Scheduled task 'OpenCodeProviderSync': not installed"

    # Access denied and other system errors are not masked as "not installed".
    runner_denied = FakeRunner(
        [
            (
                1,
                _ps_values(
                    OCPS_STATUS="error",
                    OCPS_CATEGORY="PermissionDenied",
                    OCPS_HRESULT="-2147024891",
                    OCPS_MESSAGE_B64=_b64("Access is denied."),
                ),
                "",
            )
        ]
    )
    with pytest.raises(SchedulerError, match="Access denied while querying"):
        _win_scheduler(tmp_path, runner_denied).status(task_name="T")

    runner_error = FakeRunner(
        [
            (
                1,
                _ps_values(
                    OCPS_STATUS="error",
                    OCPS_CATEGORY="NotSpecified",
                    OCPS_HRESULT="-1",
                    OCPS_MESSAGE_B64=_b64("Service unavailable"),
                ),
                "",
            )
        ]
    )
    with pytest.raises(SchedulerError, match="Could not query") as err_info:
        _win_scheduler(tmp_path, runner_error).status(task_name="T")
    assert "Service unavailable" in str(err_info.value)

    # Uninstall success
    runner3 = FakeRunner([(0, _ps_values(OCPS_RESULT="deleted"), "")])
    un = _win_scheduler(tmp_path, runner3).uninstall(task_name="T")
    assert un.ok and "deleted" in un.detail
    assert runner3.calls[0]["env"]["OCPS_TASK_NAME"] == "T"

    # Repeated uninstall / missing task is a successful no-op, not masking errors.
    runner4 = FakeRunner([(0, _ps_values(OCPS_RESULT="not_installed"), "")])
    un2 = _win_scheduler(tmp_path, runner4).uninstall(task_name="Missing")
    assert un2.ok and "not installed" in un2.detail

    runner5 = FakeRunner(
        [
            (
                1,
                _ps_values(
                    OCPS_RESULT="error",
                    OCPS_CATEGORY="PermissionDenied",
                    OCPS_HRESULT="-2147024891",
                    OCPS_MESSAGE_B64=_b64("Access is denied."),
                ),
                "",
            )
        ]
    )
    with pytest.raises(SchedulerError, match="Access denied while deleting"):
        _win_scheduler(tmp_path, runner5).uninstall(task_name="T")

    runner6 = FakeRunner(
        [
            (
                1,
                _ps_values(
                    OCPS_RESULT="error",
                    OCPS_CATEGORY="NotSpecified",
                    OCPS_HRESULT="-1",
                    OCPS_MESSAGE_B64=_b64("Could not delete task"),
                ),
                "",
            )
        ]
    )
    with pytest.raises(SchedulerError, match="Could not delete") as remove_info:
        _win_scheduler(tmp_path, runner6).uninstall(task_name="T")
    assert "Could not delete task" in str(remove_info.value)

    # Dry-run uninstall must not call the system tool.
    runner_dry = FakeRunner()
    dry = _win_scheduler(tmp_path, runner_dry).uninstall(task_name="T", dry_run=True)
    assert dry.ok and dry.dry_run and runner_dry.calls == []


def test_windows_localized_error_output_is_decoded(tmp_path: Path) -> None:
    localized = "ОШИБКА: отказано в доступе"
    raw = localized.encode("cp866")
    runner = FakeRunner([(1, b"", raw)])
    scheduler = _win_scheduler(tmp_path, runner)
    with pytest.raises(SchedulerError) as info:
        scheduler.status(task_name="T")
    text = str(info.value)
    assert localized in text
    assert "\ufffd" not in text
    assert "Access denied" in text


def test_decode_windows_output_handles_encodings() -> None:
    text = "ОШИБКА: не удается найти указанное задание."
    cp866 = text.encode("cp866")
    assert decode_windows_output(cp866) == text
    assert decode_windows_output(text) == text
    assert decode_windows_output(None) == ""
    assert decode_windows_output(text.encode("utf-8")) == text
    assert decode_windows_output(codecs.BOM_UTF8 + text.encode("utf-8")) == text
    assert decode_windows_output(text.encode("utf-16")) == text


def test_decode_windows_output_prefers_cyrillic_over_western_oem(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(scheduler_module, "_supports_cyrillic", lambda encoding: False)
    encodings = scheduler_module._windows_output_encodings()
    assert encodings.index("cp866") < encodings.index("oem")
    assert encodings.index("cp1251") < encodings.index("mbcs")
    # On a Cyrillic-capable locale the native OEM/ANSI code pages stay first.
    monkeypatch.setattr(scheduler_module, "_supports_cyrillic", lambda encoding: True)
    encodings = scheduler_module._windows_output_encodings()
    assert encodings.index("oem") < encodings.index("mbcs") < encodings.index("cp866")


def test_windows_status_not_found_category_without_marker_is_not_installed(
    tmp_path: Path,
) -> None:
    runner = FakeRunner(
        [
            (
                1,
                _ps_values(
                    OCPS_STATUS="error",
                    OCPS_CATEGORY="ObjectNotFound",
                    OCPS_ERROR_ID="CmdletizationQuery_NotFound_TaskName,Get-ScheduledTask",
                ),
                "",
            )
        ]
    )
    status = _win_scheduler(tmp_path, runner).status(task_name="Missing")
    assert status.ok and status.installed is False
    assert status.detail == "Scheduled task 'Missing': not installed"


def test_windows_install_invalid_inputs_and_missing_command(tmp_path: Path) -> None:
    runner = FakeRunner()
    scheduler = _win_scheduler(tmp_path, runner)
    with pytest.raises(SchedulerError):
        scheduler.install(task_name="", time="08:00", command=["cmd"])
    with pytest.raises(SchedulerError):
        scheduler.install(task_name="T", time="bad", command=["cmd"])
    with pytest.raises(SchedulerError):
        scheduler.install(task_name="T", time="08:00", command=[])
    with pytest.raises(SchedulerError):
        scheduler.uninstall(task_name="")
    with pytest.raises(SchedulerError):
        scheduler.status(task_name="")
    assert runner.calls == []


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
    assert ">/dev/null 2>&1" in new_text
    assert "scheduled-update.log" not in new_text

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
    assert "<key>StandardOutPath</key>\n    <string>/dev/null</string>" in text
    assert "<key>StandardErrorPath</key>\n    <string>/dev/null</string>" in text
    assert "scheduled-update.log" not in text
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
