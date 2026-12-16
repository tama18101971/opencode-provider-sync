"""Cross-platform scheduled update management (Windows Task Scheduler, cron, launchd).

This module never runs an update itself and never installs a schedule implicitly.
Installation requires explicit CLI invocation (and --yes in non-interactive mode).
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast
from xml.sax.saxutils import escape as xml_escape

from .errors import SchedulerError
from .paths import AppPaths

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_SAFE_LABEL_RE = re.compile(r"[^A-Za-z0-9._-]+")


@dataclass(frozen=True)
class ScheduleResult:
    ok: bool
    platform: str
    action: str
    detail: str
    command: list[str] | None = None
    dry_run: bool = False
    installed: bool | None = None


def validate_time(value: str) -> tuple[int, int]:
    match = _TIME_RE.match(value.strip())
    if match is None:
        raise SchedulerError("Schedule time must be in HH:MM 24-hour format")
    return int(match.group(1)), int(match.group(2))


def build_scheduled_command(
    *,
    config_path: str | os.PathLike[str] | None = None,
    settings_file: str | os.PathLike[str] | None = None,
) -> list[str]:
    """Command run by the scheduled task (non-interactive, all safety checks kept)."""
    exe = shutil.which("opencode-provider-sync")
    if exe:
        command = [exe]
    else:
        command = [sys.executable, "-m", "opencode_provider_sync"]
    command.extend(["update", "--yes", "--quiet"])
    if settings_file is not None:
        command.extend(["--settings", os.fspath(settings_file)])
    if config_path is not None:
        command.extend(["--config", os.fspath(config_path)])
    return command


class Scheduler:
    def __init__(
        self,
        *,
        platform: str | None = None,
        home: Path | None = None,
        paths: AppPaths | None = None,
        env: Mapping[str, str] | None = None,
        run_fn: Callable[..., Any] = subprocess.run,
        uid: int | None = None,
    ) -> None:
        self.platform = sys.platform if platform is None else platform
        env = os.environ if env is None else env
        if home is not None:
            self.home = home
        elif self.platform.startswith("win"):
            raw = env.get("USERPROFILE") or env.get("HOME")
            self.home = Path(raw) if raw else Path.home()
        else:
            raw = env.get("HOME") or env.get("USERPROFILE")
            self.home = Path(raw) if raw else Path.home()
        self.paths = paths or AppPaths.resolve(env=env, platform=self.platform)
        self._run = run_fn
        self.uid = uid if uid is not None else (os.getuid() if hasattr(os, "getuid") else 0)

    def _run_tool(
        self, args: Sequence[str], *, input_text: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        try:
            return cast(
                subprocess.CompletedProcess[str],
                self._run(
                    list(args),
                    input=input_text,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=False,
                ),
            )
        except FileNotFoundError:
            raise SchedulerError(f"Required scheduler command not found: {args[0]}") from None
        except OSError as exc:
            raise SchedulerError(f"Failed to run {args[0]}: {exc}") from None

    # ------------------------------------------------------------- public API
    def install(
        self,
        *,
        task_name: str,
        time: str,
        command: Sequence[str],
        dry_run: bool = False,
    ) -> ScheduleResult:
        return self._install(task_name=task_name, time=time, command=list(command), dry_run=dry_run)

    def _install(
        self, *, task_name: str, time: str, command: list[str], dry_run: bool
    ) -> ScheduleResult:
        if self.platform.startswith("win"):
            return self._windows_install(task_name, time, command, dry_run)
        if self.platform == "darwin":
            return self._launchd_install(task_name, time, command, dry_run)
        return self._cron_install(task_name, time, command, dry_run)

    def uninstall(self, *, task_name: str, dry_run: bool = False) -> ScheduleResult:
        if self.platform.startswith("win"):
            return self._windows_uninstall(task_name, dry_run)
        if self.platform == "darwin":
            return self._launchd_uninstall(task_name, dry_run)
        return self._cron_uninstall(task_name, dry_run)

    def status(self, *, task_name: str) -> ScheduleResult:
        if self.platform.startswith("win"):
            return self._windows_status(task_name)
        if self.platform == "darwin":
            return self._launchd_status(task_name)
        return self._cron_status(task_name)

    # ------------------------------------------------------------- Windows
    def _windows_install(
        self, task_name: str, time: str, command: list[str], dry_run: bool
    ) -> ScheduleResult:
        validate_time(time)
        if not task_name.strip():
            raise SchedulerError("Task name must not be empty")
        command_line = subprocess.list2cmdline(command)
        args = [
            "schtasks.exe",
            "/Create",
            "/TN",
            task_name,
            "/TR",
            command_line,
            "/SC",
            "DAILY",
            "/ST",
            time,
            "/F",
        ]
        if dry_run:
            return ScheduleResult(
                True,
                "windows",
                "install",
                "Would register daily Windows scheduled task: " + " ".join(args),
                command=command,
                dry_run=True,
            )
        proc = self._run_tool(args)
        if proc.returncode != 0:
            raise SchedulerError(
                "Could not register Windows scheduled task: "
                + (
                    (proc.stderr or proc.stdout or "").strip()[:500]
                    or f"schtasks exited with {proc.returncode}"
                )
            )
        return ScheduleResult(
            True,
            "windows",
            "install",
            f"Scheduled task {task_name!r} registered daily at {time} (current user, no admin required)",
            command=command,
        )

    def _windows_uninstall(self, task_name: str, dry_run: bool) -> ScheduleResult:
        args = ["schtasks.exe", "/Delete", "/TN", task_name, "/F"]
        if dry_run:
            return ScheduleResult(
                True,
                "windows",
                "uninstall",
                "Would delete scheduled task " + task_name,
                dry_run=True,
            )
        proc = self._run_tool(args)
        if proc.returncode == 0:
            return ScheduleResult(
                True, "windows", "uninstall", f"Scheduled task {task_name!r} deleted"
            )
        status = self._windows_status(task_name)
        if status.installed is False:
            return ScheduleResult(
                True,
                "windows",
                "uninstall",
                f"Scheduled task {task_name!r} is not installed",
                installed=False,
            )
        raise SchedulerError(
            "Could not delete Windows scheduled task: "
            + (
                (proc.stderr or proc.stdout or "").strip()[:500]
                or f"schtasks exited with {proc.returncode}"
            )
        )

    def _windows_status(self, task_name: str) -> ScheduleResult:
        proc = self._run_tool(["schtasks.exe", "/Query", "/TN", task_name, "/FO", "LIST"])
        if proc.returncode == 0:
            detail = (proc.stdout or "").strip().splitlines()
            summary = detail[0] if detail else "installed"
            return ScheduleResult(
                True,
                "windows",
                "status",
                f"Scheduled task {task_name!r}: {summary}",
                installed=True,
            )
        return ScheduleResult(
            True,
            "windows",
            "status",
            f"Scheduled task {task_name!r}: not installed",
            installed=False,
        )

    # ------------------------------------------------------------- Linux cron
    def _cron_marker(self, task_name: str) -> str:
        return f"# opencode-provider-sync:{task_name}"

    def _read_crontab(self) -> tuple[str, bool]:
        proc = self._run_tool(["crontab", "-l"])
        if proc.returncode == 0:
            return proc.stdout or "", True
        stderr = (proc.stderr or "").lower()
        if "no crontab" in stderr or "no crontabs" in stderr:
            return "", True
        return "", False

    @staticmethod
    def _remove_marked_block(text: str, marker: str) -> str:
        lines = text.splitlines()
        result: list[str] = []
        i = 0
        while i < len(lines):
            if lines[i].strip() == marker:
                i += 2  # skip marker and its cron line
                continue
            result.append(lines[i])
            i += 1
        return "\n".join(result)

    def _cron_install(
        self, task_name: str, time: str, command: list[str], dry_run: bool
    ) -> ScheduleResult:
        hour, minute = validate_time(time)
        marker = self._cron_marker(task_name)
        existing, ok = self._read_crontab()
        if not ok:
            raise SchedulerError("Cannot read crontab; is cron installed for this user?")
        log_file = self.paths.log_dir / "scheduled-update.log"
        command_line = shlex.join(command) + f" >> {shlex.quote(str(log_file))} 2>&1"
        cron_line = f"{minute} {hour} * * * {command_line}"
        cleaned = self._remove_marked_block(existing, marker)
        lines = [line for line in cleaned.splitlines() if line.strip()]
        lines.extend([marker, cron_line])
        new_text = "\n".join(lines) + "\n"
        if dry_run:
            return ScheduleResult(
                True,
                "cron",
                "install",
                f"Would install crontab entry daily at {hour:02d}:{minute:02d}: {cron_line}",
                command=command,
                dry_run=True,
            )
        proc = self._run_tool(["crontab", "-"], input_text=new_text)
        if proc.returncode != 0:
            raise SchedulerError(
                "Could not update crontab: "
                + ((proc.stderr or proc.stdout or "").strip()[:500] or f"exit {proc.returncode}")
            )
        return ScheduleResult(
            True,
            "cron",
            "install",
            f"Crontab entry installed (daily at {hour:02d}:{minute:02d})",
            command=command,
        )

    def _cron_uninstall(self, task_name: str, dry_run: bool) -> ScheduleResult:
        marker = self._cron_marker(task_name)
        existing, ok = self._read_crontab()
        if not ok:
            raise SchedulerError("Cannot read crontab; is cron installed for this user?")
        if marker not in existing:
            return ScheduleResult(
                True, "cron", "uninstall", "No opencode-provider-sync crontab entry found"
            )
        if dry_run:
            return ScheduleResult(
                True,
                "cron",
                "uninstall",
                "Would remove opencode-provider-sync crontab entry",
                dry_run=True,
            )
        cleaned = self._remove_marked_block(existing, marker)
        new_text = (cleaned.rstrip("\n") + "\n") if cleaned.strip() else ""
        proc = self._run_tool(["crontab", "-"], input_text=new_text)
        if proc.returncode != 0:
            raise SchedulerError(
                "Could not update crontab: "
                + ((proc.stderr or "").strip()[:500] or f"exit {proc.returncode}")
            )
        return ScheduleResult(
            True, "cron", "uninstall", "Removed opencode-provider-sync crontab entry"
        )

    def _cron_status(self, task_name: str) -> ScheduleResult:
        marker = self._cron_marker(task_name)
        existing, ok = self._read_crontab()
        if not ok:
            return ScheduleResult(
                True, "cron", "status", "crontab unavailable or unreadable", installed=None
            )
        if marker in existing:
            return ScheduleResult(
                True, "cron", "status", "Cron schedule: installed", installed=True
            )
        return ScheduleResult(
            True, "cron", "status", "Cron schedule: not installed", installed=False
        )

    # ------------------------------------------------------------- macOS launchd
    def _launchd_label(self, task_name: str) -> str:
        safe = _SAFE_LABEL_RE.sub("-", task_name).strip("-") or "default"
        return f"com.opencode-provider-sync.{safe}"

    def _launchd_plist_path(self, task_name: str) -> Path:
        return self.home / "Library" / "LaunchAgents" / f"{self._launchd_label(task_name)}.plist"

    def _launchd_plist(self, task_name: str, time: str, command: list[str]) -> str:
        hour, minute = validate_time(time)
        log_file = self.paths.log_dir / "scheduled-update.log"
        err_file = self.paths.log_dir / "scheduled-update.err.log"
        args_xml = "\n".join(f"        <string>{xml_escape(arg)}</string>" for arg in command)
        return (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
            '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
            '<plist version="1.0">\n'
            "<dict>\n"
            "    <key>Label</key>\n"
            f"    <string>{xml_escape(self._launchd_label(task_name))}</string>\n"
            "    <key>ProgramArguments</key>\n"
            "    <array>\n"
            f"{args_xml}\n"
            "    </array>\n"
            "    <key>RunAtLoad</key>\n"
            "    <false/>\n"
            "    <key>StartCalendarInterval</key>\n"
            "    <dict>\n"
            "        <key>Hour</key>\n"
            f"        <integer>{hour}</integer>\n"
            "        <key>Minute</key>\n"
            f"        <integer>{minute}</integer>\n"
            "    </dict>\n"
            "    <key>StandardOutPath</key>\n"
            f"    <string>{xml_escape(str(log_file))}</string>\n"
            "    <key>StandardErrorPath</key>\n"
            f"    <string>{xml_escape(str(err_file))}</string>\n"
            "</dict>\n"
            "</plist>\n"
        )

    def _launchd_install(
        self, task_name: str, time: str, command: list[str], dry_run: bool
    ) -> ScheduleResult:
        validate_time(time)
        plist_path = self._launchd_plist_path(task_name)
        content = self._launchd_plist(task_name, time, command)
        if dry_run:
            return ScheduleResult(
                True,
                "launchd",
                "install",
                f"Would write launchd agent {plist_path} (daily at {time})",
                command=command,
                dry_run=True,
            )
        try:
            plist_path.parent.mkdir(parents=True, exist_ok=True)
            plist_path.write_text(content, encoding="utf-8", newline="\n")
        except OSError as exc:
            raise SchedulerError(f"Cannot write launchd plist {plist_path}: {exc}") from None
        proc = self._run_tool(["launchctl", "bootstrap", f"gui/{self.uid}", str(plist_path)])
        if proc.returncode != 0:
            raise SchedulerError(
                "Could not load launchd agent: "
                + ((proc.stderr or proc.stdout or "").strip()[:500] or f"exit {proc.returncode}")
            )
        return ScheduleResult(
            True,
            "launchd",
            "install",
            f"Installed launchd agent {plist_path} (daily at {time})",
            command=command,
        )

    def _launchd_uninstall(self, task_name: str, dry_run: bool) -> ScheduleResult:
        plist_path = self._launchd_plist_path(task_name)
        if not plist_path.exists():
            return ScheduleResult(
                True,
                "launchd",
                "uninstall",
                "No launchd agent installed for this task (not installed)",
                installed=False,
            )
        if dry_run:
            return ScheduleResult(
                True,
                "launchd",
                "uninstall",
                f"Would remove launchd agent {plist_path}",
                dry_run=True,
            )
        self._run_tool(["launchctl", "bootout", f"gui/{self.uid}", str(plist_path)])
        try:
            plist_path.unlink()
        except OSError as exc:
            raise SchedulerError(f"Cannot remove launchd plist {plist_path}: {exc}") from None
        return ScheduleResult(True, "launchd", "uninstall", f"Removed launchd agent {plist_path}")

    def _launchd_status(self, task_name: str) -> ScheduleResult:
        plist_path = self._launchd_plist_path(task_name)
        if plist_path.is_file():
            return ScheduleResult(
                True,
                "launchd",
                "status",
                f"launchd agent: installed ({plist_path})",
                installed=True,
            )
        return ScheduleResult(
            True, "launchd", "status", "launchd agent: not installed", installed=False
        )
