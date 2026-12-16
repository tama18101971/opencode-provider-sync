from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _powershell() -> str | None:
    if sys.platform != "win32":
        return None
    return shutil.which("powershell.exe") or shutil.which("powershell")


def _bash() -> str | None:
    bash = shutil.which("bash")
    if bash:
        return bash
    for candidate in (
        Path(r"C:\Program Files\Git\bin\bash.exe"),
        Path(r"C:\Program Files\Git\usr\bin\bash.exe"),
    ):
        if candidate.is_file():
            return str(candidate)
    return None


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _safe_uninstall_copy(tmp_path: Path, *, user_path: str, path_capture: Path) -> Path:
    """Copy uninstall.ps1 with user PATH access redirected to test-only storage."""
    source = (ROOT / "scripts" / "uninstall.ps1").read_text(encoding="utf-8")
    get_line = '$userPath = [Environment]::GetEnvironmentVariable("Path", "User")'
    set_line = '[Environment]::SetEnvironmentVariable("Path", ($parts -join ";"), "User")'
    assert get_line in source
    assert set_line in source
    replacement_get = f"$userPath = {_ps_quote(user_path)}"
    replacement_set = (
        f"Set-Content -LiteralPath {_ps_quote(str(path_capture))} "
        '-Value ($parts -join ";") -Encoding UTF8'
    )
    patched = source.replace(get_line, replacement_get).replace(set_line, replacement_set)
    assert get_line not in patched
    assert set_line not in patched
    assert replacement_get in patched
    assert replacement_set in patched
    copy_path = tmp_path / "uninstall-under-test.ps1"
    copy_path.write_text(patched, encoding="utf-8-sig")
    return copy_path


def test_shell_installers_syntax() -> None:
    bash = _bash()
    if not bash:
        pytest.skip("bash is not available")
    for script in ("install.sh", "uninstall.sh"):
        proc = subprocess.run(
            [bash, "-n", str(ROOT / "scripts" / script)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        assert proc.returncode == 0, f"{script}: {proc.stderr}"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell scripts")
def test_powershell_installers_parse_without_errors(tmp_path: Path) -> None:
    powershell = _powershell()
    if not powershell:
        pytest.skip("Windows PowerShell is not available")
    parse_script = tmp_path / "parse-scripts.ps1"
    install_script = str(ROOT / "scripts" / "install.ps1").replace("'", "''")
    uninstall_script = str(ROOT / "scripts" / "uninstall.ps1").replace("'", "''")
    parse_script.write_text(
        "$ErrorActionPreference = 'Stop'\n"
        "$failed = $false\n"
        f"foreach ($path in @('{install_script}', '{uninstall_script}')) {{\n"
        "    $tokens = $null\n"
        "    $errors = $null\n"
        "    [System.Management.Automation.Language.Parser]::ParseFile($path, [ref]$tokens, [ref]$errors) | Out-Null\n"
        "    if ($errors -and $errors.Count -gt 0) {\n"
        "        $failed = $true\n"
        "        Write-Output ($path + ': ' + ($errors | ForEach-Object { $_.Message }))\n"
        "    }\n"
        "}\n"
        "if ($failed) { exit 1 }\n",
        encoding="utf-8-sig",
    )
    proc = subprocess.run(
        [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(parse_script)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell scripts")
def test_uninstall_ps1_succeeds_when_scheduled_task_is_missing(tmp_path: Path) -> None:
    """Regression: a missing Task Scheduler task must not abort uninstall.ps1 on PowerShell 5.1."""
    powershell = _powershell()
    if not powershell:
        pytest.skip("Windows PowerShell is not available")
    local_app_data = tmp_path / "localappdata"
    install_root = local_app_data / "opencode-provider-sync"
    (install_root / "bin").mkdir(parents=True)
    (install_root / "state").mkdir(parents=True)
    (install_root / "bin" / "opencode-provider-sync.cmd").write_text(
        "@echo off\r\n", encoding="ascii"
    )
    (install_root / "state" / "data.json").write_text("{}", encoding="utf-8")

    bin_dir = install_root / "bin"
    other_before = tmp_path / "other-bin-before"
    other_after = tmp_path / "other-bin-after"
    user_path = ";".join((str(other_before), str(bin_dir), str(other_after)))
    path_capture = tmp_path / "captured-user-path.txt"
    safe_script = _safe_uninstall_copy(tmp_path, user_path=user_path, path_capture=path_capture)
    script_path = str(safe_script).replace("'", "''")
    wrapper = tmp_path / "run-uninstall-test.ps1"
    # Shadow Get-ScheduledTask with a function that raises an ObjectNotFound error,
    # reproducing the "task not found" behaviour on Windows PowerShell 5.1 without
    # touching the real Task Scheduler.
    wrapper.write_text(
        "function global:Get-ScheduledTask {\n"
        "    [CmdletBinding()]\n"
        "    param([string]$TaskName)\n"
        "    $ex = [System.Management.Automation.ItemNotFoundException]::new('Task not found')\n"
        "    $er = [System.Management.Automation.ErrorRecord]::new($ex, 'TaskNotFound', "
        "[System.Management.Automation.ErrorCategory]::ObjectNotFound, $TaskName)\n"
        "    throw $er\n"
        "}\n"
        "function global:Unregister-ScheduledTask {\n"
        "    throw 'Unregister-ScheduledTask must not be called for a missing task'\n"
        "}\n"
        f"& '{script_path}' -RemoveData -Yes\n",
        encoding="utf-8-sig",
    )
    env = os.environ.copy()
    env["LOCALAPPDATA"] = str(local_app_data)
    proc = subprocess.run(
        [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(wrapper)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        cwd=str(ROOT),
        timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "Scheduled task not installed" in proc.stdout
    assert "Removed CLI wrapper" in proc.stdout
    assert "Removed from user PATH" in proc.stdout
    assert path_capture.read_text(encoding="utf-8-sig").strip() == (f"{other_before};{other_after}")
    assert not install_root.exists()
    assert "OpenCode configuration files were not modified." in proc.stdout


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell scripts")
def test_uninstall_ps1_does_not_mask_scheduled_task_access_error(tmp_path: Path) -> None:
    powershell = _powershell()
    if not powershell:
        pytest.skip("Windows PowerShell is not available")
    local_app_data = tmp_path / "localappdata"
    install_root = local_app_data / "opencode-provider-sync"
    (install_root / "bin").mkdir(parents=True)
    (install_root / "state").mkdir(parents=True)
    (install_root / "bin" / "opencode-provider-sync.cmd").write_text(
        "@echo off\r\n", encoding="ascii"
    )
    (install_root / "state" / "data.json").write_text("{}", encoding="utf-8")

    bin_dir = install_root / "bin"
    user_path = str(tmp_path / "unrelated-bin") + ";" + str(bin_dir)
    path_capture = tmp_path / "captured-denied-user-path.txt"
    safe_script = _safe_uninstall_copy(tmp_path, user_path=user_path, path_capture=path_capture)
    script_path = str(safe_script).replace("'", "''")
    wrapper = tmp_path / "run-uninstall-denied.ps1"
    wrapper.write_text(
        "function global:Get-ScheduledTask {\n"
        "    [CmdletBinding()]\n"
        "    param([string]$TaskName)\n"
        "    $ex = [System.UnauthorizedAccessException]::new('Access is denied.')\n"
        "    $er = [System.Management.Automation.ErrorRecord]::new($ex, 'AccessDenied', "
        "[System.Management.Automation.ErrorCategory]::PermissionDenied, $TaskName)\n"
        "    throw $er\n"
        "}\n"
        "function global:Unregister-ScheduledTask {\n"
        "    throw 'Unregister-ScheduledTask must not be called when inspection failed'\n"
        "}\n"
        f"& '{script_path}' -RemoveData -Yes\n",
        encoding="utf-8-sig",
    )
    env = os.environ.copy()
    env["LOCALAPPDATA"] = str(local_app_data)
    proc = subprocess.run(
        [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(wrapper)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        cwd=str(ROOT),
        timeout=60,
    )
    combined = proc.stdout + proc.stderr
    assert proc.returncode == 0, combined
    assert "Scheduled task not installed" not in proc.stdout
    assert "Could not inspect scheduled task" in combined
    assert "Removed from user PATH" in proc.stdout
    assert path_capture.read_text(encoding="utf-8-sig").strip() == str(tmp_path / "unrelated-bin")
    assert "OpenCode configuration files were not modified." in proc.stdout
