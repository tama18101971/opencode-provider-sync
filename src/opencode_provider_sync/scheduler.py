"""Cross-platform scheduled update management (Windows Task Scheduler, cron, launchd).

This module never runs an update itself and never installs a schedule implicitly.
Installation requires explicit CLI invocation (and --yes in non-interactive mode).
"""

from __future__ import annotations

import base64
import codecs
import locale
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

_WINDOWS_PS_ERROR_HELPER = r"""
function Write-OcpsError {
    param($Err, [string]$Prefix)
    $category = ''
    $errorId = ''
    $hresult = 0
    $message = ''
    try { $category = [string]$Err.CategoryInfo.Category } catch { }
    try { $errorId = [string]$Err.FullyQualifiedErrorId } catch { }
    try { $hresult = [int]$Err.Exception.HResult } catch { $hresult = 0 }
    try { $message = [string]$Err.Exception.Message } catch { $message = '' }
    if (-not $message) { try { $message = [string]$Err } catch { $message = 'unknown error' } }
    $b64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($message))
    Write-Output ($Prefix + '=error')
    Write-Output ('OCPS_CATEGORY=' + $category)
    Write-Output ('OCPS_ERROR_ID=' + $errorId)
    Write-Output ('OCPS_HRESULT=' + $hresult)
    Write-Output ('OCPS_MESSAGE_B64=' + $b64)
}
"""

# The PowerShell scripts are static; user-controlled values are passed only through
# environment variables, never interpolated into script text or a shell command line.
_WINDOWS_INSTALL_SCRIPT = (
    """$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
"""
    + _WINDOWS_PS_ERROR_HELPER
    + r"""
try {
    $taskName = [string]$env:OCPS_TASK_NAME
    $timeText = [string]$env:OCPS_TIME
    $exe = [string]$env:OCPS_EXECUTABLE
    $arguments = [string]$env:OCPS_ARGUMENTS
    if (-not $taskName) { throw 'Task name must not be empty' }
    if (-not $exe) { throw 'Scheduled command must not be empty' }
    $at = [datetime]::ParseExact($timeText, 'HH:mm', [System.Globalization.CultureInfo]::InvariantCulture)
    $principal = New-ScheduledTaskPrincipal -UserId ([System.Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive -RunLevel Limited
    $action = New-ScheduledTaskAction -Execute $exe -Argument $arguments
    $trigger = New-ScheduledTaskTrigger -Daily -At $at
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -WakeToRun:$false -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 15) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 5)
    Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Description 'Daily opencode-provider-sync update' -Force | Out-Null
    Write-Output 'OCPS_RESULT=ok'
    exit 0
} catch {
    Write-OcpsError -Err $_ -Prefix 'OCPS_RESULT'
    exit 1
}
"""
)

_WINDOWS_STATUS_SCRIPT = (
    """$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
"""
    + _WINDOWS_PS_ERROR_HELPER
    + r"""
$taskName = [string]$env:OCPS_TASK_NAME
try {
    $found = @(Get-ScheduledTask -TaskName $taskName -ErrorAction Stop | Where-Object { $_.TaskName -eq $taskName })
} catch {
    $category = ''
    $errorId = ''
    try { $category = [string]$_.CategoryInfo.Category } catch { }
    try { $errorId = [string]$_.FullyQualifiedErrorId } catch { }
    if ($category -eq 'ObjectNotFound' -or $errorId -like 'CmdletizationQuery_NotFound*') {
        Write-Output 'OCPS_STATUS=not_installed'
        exit 0
    }
    Write-OcpsError -Err $_ -Prefix 'OCPS_STATUS'
    exit 1
}
if ($found.Count -gt 0) {
    Write-Output 'OCPS_STATUS=installed'
} else {
    Write-Output 'OCPS_STATUS=not_installed'
}
exit 0
"""
)

_WINDOWS_UNINSTALL_SCRIPT = (
    """$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
"""
    + _WINDOWS_PS_ERROR_HELPER
    + r"""
$taskName = [string]$env:OCPS_TASK_NAME
try {
    $found = @(Get-ScheduledTask -TaskName $taskName -ErrorAction Stop | Where-Object { $_.TaskName -eq $taskName })
} catch {
    $category = ''
    $errorId = ''
    try { $category = [string]$_.CategoryInfo.Category } catch { }
    try { $errorId = [string]$_.FullyQualifiedErrorId } catch { }
    if ($category -eq 'ObjectNotFound' -or $errorId -like 'CmdletizationQuery_NotFound*') {
        Write-Output 'OCPS_RESULT=not_installed'
        exit 0
    }
    Write-OcpsError -Err $_ -Prefix 'OCPS_RESULT'
    exit 1
}
if ($found.Count -eq 0) {
    Write-Output 'OCPS_RESULT=not_installed'
    exit 0
}
try {
    $found[0] | Unregister-ScheduledTask -Confirm:$false -ErrorAction Stop
    Write-Output 'OCPS_RESULT=deleted'
    exit 0
} catch {
    $category = ''
    $errorId = ''
    try { $category = [string]$_.CategoryInfo.Category } catch { }
    try { $errorId = [string]$_.FullyQualifiedErrorId } catch { }
    if ($category -eq 'ObjectNotFound' -or $errorId -like 'CmdletizationQuery_NotFound*') {
        Write-Output 'OCPS_RESULT=not_installed'
        exit 0
    }
    Write-OcpsError -Err $_ -Prefix 'OCPS_RESULT'
    exit 1
}
"""
)


@dataclass(frozen=True)
class _PsOutput:
    values: dict[str, str]
    stdout: str
    stderr: str
    returncode: int


def _supports_cyrillic(encoding: str) -> bool:
    try:
        "Я".encode(encoding)
    except (UnicodeEncodeError, LookupError):
        return False
    return True


def _windows_output_encodings() -> list[str]:
    """Return Windows single-byte candidate encodings in safe priority order.

    A Western OEM/ANSI code page (for example CP437/CP1252) can decode almost any
    byte sequence without raising, producing mojibake for CP866 text. Put the
    Cyrillic console encodings before Western single-byte code pages, while still
    preferring the current locale's OEM/ANSI code page when it can encode Cyrillic.
    """
    cyrillic_capable: list[str] = []
    western: list[str] = []
    for encoding in ("oem", "mbcs"):
        if _supports_cyrillic(encoding):
            cyrillic_capable.append(encoding)
        else:
            western.append(encoding)
    return cyrillic_capable + ["cp866", "cp1251"] + western


def decode_windows_output(data: bytes | str | None) -> str:
    """Decode Windows console/system output without assuming UTF-8.

    Windows console tools (including localized ``schtasks.exe``) usually emit the
    OEM code page (for example CP866 on Russian Windows), while PowerShell/UTF-8
    output may also occur. BOMs and valid UTF-8 are respected first; otherwise
    the Windows OEM/ANSI code pages and common Cyrillic console encodings are tried.
    """
    if data is None:
        return ""
    if isinstance(data, str):
        return data
    if not data:
        return ""
    if data.startswith(codecs.BOM_UTF8):
        return data.decode("utf-8-sig", errors="replace")
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return data.decode("utf-16", errors="replace")
    encodings: list[str] = ["utf-8"]
    if os.name == "nt":
        encodings.extend(_windows_output_encodings())
    else:
        encodings.extend(["cp866", "cp1251"])
    preferred = locale.getpreferredencoding(False)
    if preferred:
        encodings.append(preferred)
    for encoding in dict.fromkeys(encodings):
        try:
            return data.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", errors="replace")


def _parse_ps_values(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip().lstrip("\ufeff")
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("OCPS_"):
            values[key] = value.strip()
    return values


def _decode_ps_message(values: Mapping[str, str]) -> str:
    encoded = values.get("OCPS_MESSAGE_B64", "")
    if encoded:
        try:
            return base64.b64decode(encoded.encode("ascii"), validate=True).decode(
                "utf-8", errors="replace"
            )
        except (ValueError, UnicodeError):
            return encoded
    return values.get("OCPS_MESSAGE", "")


def _is_not_found_error(category: str, error_id: str) -> bool:
    return category.casefold() == "objectnotfound" or error_id.casefold().startswith(
        "cmdletizationquery_notfound"
    )


def _is_access_denied_error(category: str, hresult: str, message: str) -> bool:
    normalized = category.casefold().replace("_", "")
    if normalized in {
        "permissiondenied",
        "securityerror",
        "authenticationerror",
        "unauthorizedaccess",
    }:
        return True
    try:
        code = int(hresult)
    except (TypeError, ValueError):
        code = 0
    if code in {-2147024891, 2147942405, 5}:
        return True
    lowered = message.casefold()
    return (
        "access is denied" in lowered
        or "access denied" in lowered
        or "отказано в доступе" in lowered
    )


def _ps_error_details(values: Mapping[str, str], fallback: str, returncode: int) -> str:
    message = _decode_ps_message(values)
    category = values.get("OCPS_CATEGORY", "")
    error_id = values.get("OCPS_ERROR_ID", "")
    hresult = values.get("OCPS_HRESULT", "")
    parts = [part for part in (message, f"category={category}" if category else "") if part]
    if error_id:
        parts.append(f"error_id={error_id}")
    if hresult and hresult != "0":
        parts.append(f"hresult={hresult}")
    if not message:
        raw = " ".join(fallback.split())
        if raw:
            parts.insert(0, raw[:500])
    if not parts:
        parts.append(f"PowerShell exited with {returncode}")
    return "; ".join(parts)[:500]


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
        self._env = dict(env)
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

    def _run_windows_powershell(self, script: str, extra_env: Mapping[str, str]) -> _PsOutput:
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        args = [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-EncodedCommand",
            encoded,
        ]
        env = os.environ.copy()
        env.update(self._env)
        env.update(extra_env)
        try:
            proc = self._run(
                args,
                input=None,
                capture_output=True,
                text=False,
                check=False,
                env=env,
            )
        except FileNotFoundError:
            raise SchedulerError("Required scheduler command not found: powershell.exe") from None
        except OSError as exc:
            raise SchedulerError(f"Failed to run powershell.exe: {exc}") from None
        stdout = decode_windows_output(getattr(proc, "stdout", b""))
        stderr = decode_windows_output(getattr(proc, "stderr", b""))
        return _PsOutput(
            values=_parse_ps_values(stdout),
            stdout=stdout,
            stderr=stderr,
            returncode=int(getattr(proc, "returncode", 1)),
        )

    @staticmethod
    def _windows_ps_error_message(ps: _PsOutput) -> str:
        return _ps_error_details(ps.values, ps.stderr or ps.stdout, ps.returncode)

    @staticmethod
    def _raise_windows_ps_error(ps: _PsOutput, action: str, task_name: str) -> None:
        message = Scheduler._windows_ps_error_message(ps)
        category = ps.values.get("OCPS_CATEGORY", "")
        hresult = ps.values.get("OCPS_HRESULT", "")
        if _is_access_denied_error(category, hresult, message):
            gerund = {"register": "registering", "delete": "deleting", "query": "querying"}.get(
                action, action
            )
            raise SchedulerError(
                f"Access denied while {gerund} Windows scheduled task {task_name!r}: {message}"
            )
        raise SchedulerError(f"Could not {action} Windows scheduled task {task_name!r}: {message}")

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
        if not command:
            raise SchedulerError("Scheduled command must not be empty")
        executable = command[0]
        arguments = subprocess.list2cmdline(command[1:])
        if dry_run:
            return ScheduleResult(
                True,
                "windows",
                "install",
                f"Would register daily Windows scheduled task {task_name!r} at {time} "
                "(current user, Interactive logon, LeastPrivilege; "
                "StartWhenAvailable=true, WakeToRun=false, "
                "DisallowStartIfOnBatteries=false, StopIfGoingOnBatteries=false, "
                "MultipleInstances=IgnoreNew, ExecutionTimeLimit=PT15M, "
                "RestartCount=3, RestartInterval=PT5M)",
                command=command,
                dry_run=True,
            )
        ps = self._run_windows_powershell(
            _WINDOWS_INSTALL_SCRIPT,
            {
                "OCPS_TASK_NAME": task_name,
                "OCPS_TIME": time,
                "OCPS_EXECUTABLE": executable,
                "OCPS_ARGUMENTS": arguments,
            },
        )
        if ps.values.get("OCPS_RESULT") == "ok":
            return ScheduleResult(
                True,
                "windows",
                "install",
                f"Scheduled task {task_name!r} registered daily at {time} "
                "(current user, interactive logon, no admin required)",
                command=command,
            )
        self._raise_windows_ps_error(ps, "register", task_name)
        raise AssertionError("unreachable")  # pragma: no cover

    def _windows_uninstall(self, task_name: str, dry_run: bool) -> ScheduleResult:
        if not task_name.strip():
            raise SchedulerError("Task name must not be empty")
        if dry_run:
            return ScheduleResult(
                True,
                "windows",
                "uninstall",
                "Would delete scheduled task " + task_name,
                dry_run=True,
            )
        ps = self._run_windows_powershell(
            _WINDOWS_UNINSTALL_SCRIPT,
            {"OCPS_TASK_NAME": task_name},
        )
        outcome = ps.values.get("OCPS_RESULT")
        if outcome == "deleted":
            return ScheduleResult(
                True, "windows", "uninstall", f"Scheduled task {task_name!r} deleted"
            )
        if outcome == "not_installed":
            return ScheduleResult(
                True,
                "windows",
                "uninstall",
                f"Scheduled task {task_name!r} is not installed",
                installed=False,
            )
        if outcome == "error" and _is_not_found_error(
            ps.values.get("OCPS_CATEGORY", ""), ps.values.get("OCPS_ERROR_ID", "")
        ):
            return ScheduleResult(
                True,
                "windows",
                "uninstall",
                f"Scheduled task {task_name!r} is not installed",
                installed=False,
            )
        self._raise_windows_ps_error(ps, "delete", task_name)
        raise AssertionError("unreachable")  # pragma: no cover

    def _windows_status(self, task_name: str) -> ScheduleResult:
        if not task_name.strip():
            raise SchedulerError("Task name must not be empty")
        ps = self._run_windows_powershell(
            _WINDOWS_STATUS_SCRIPT,
            {"OCPS_TASK_NAME": task_name},
        )
        outcome = ps.values.get("OCPS_STATUS")
        if outcome == "installed":
            return ScheduleResult(
                True,
                "windows",
                "status",
                f"Scheduled task {task_name!r}: installed",
                installed=True,
            )
        if outcome == "not_installed":
            return ScheduleResult(
                True,
                "windows",
                "status",
                f"Scheduled task {task_name!r}: not installed",
                installed=False,
            )
        if outcome == "error":
            if _is_not_found_error(
                ps.values.get("OCPS_CATEGORY", ""), ps.values.get("OCPS_ERROR_ID", "")
            ):
                return ScheduleResult(
                    True,
                    "windows",
                    "status",
                    f"Scheduled task {task_name!r}: not installed",
                    installed=False,
                )
            self._raise_windows_ps_error(ps, "query", task_name)
        message = self._windows_ps_error_message(ps)
        if _is_access_denied_error(
            ps.values.get("OCPS_CATEGORY", ""),
            ps.values.get("OCPS_HRESULT", ""),
            message,
        ):
            raise SchedulerError(
                f"Access denied while querying Windows scheduled task {task_name!r}: {message}"
            )
        raise SchedulerError(f"Could not query Windows scheduled task {task_name!r}: {message}")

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
        # The CLI writes its own rotating scheduled-update.log; leave shell streams
        # unattached so cron cannot grow an unbounded second log file.
        command_line = shlex.join(command) + " >/dev/null 2>&1"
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
        # The CLI manages its own rotating scheduled-update.log; do not let launchd
        # create additional unbounded stdout/stderr log files.
        log_file = "/dev/null"
        err_file = "/dev/null"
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
