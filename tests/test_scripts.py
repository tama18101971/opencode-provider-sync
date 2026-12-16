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

    script_path = str(ROOT / "scripts" / "uninstall.ps1").replace("'", "''")
    wrapper = tmp_path / "run-uninstall-test.ps1"
    # Shadow schtasks.exe with a function that writes to the error stream and exits with 1,
    # reproducing the "task not found" behaviour of the native tool under PowerShell 5.1.
    wrapper.write_text(
        "function global:schtasks.exe {\n"
        "    $global:LASTEXITCODE = 1\n"
        "    Write-Error 'ERROR: The specified task does not exist.'\n"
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
    assert not install_root.exists()
    assert "OpenCode configuration files were not modified." in proc.stdout
