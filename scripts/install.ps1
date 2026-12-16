#Requires -Version 5.1
<#
.SYNOPSIS
    Install opencode-provider-sync for the current user (no administrator rights required).

.DESCRIPTION
    Creates a private virtual environment under %LOCALAPPDATA%\opencode-provider-sync,
    installs the package from this repository, creates a CLI wrapper and adds the wrapper
    directory to the user PATH. It does NOT change the PowerShell execution policy, does
    NOT modify any OpenCode configuration and does NOT run an update automatically.
    A daily scheduled update can be installed only with explicit consent (-WithSchedule
    or an interactive confirmation).

.PARAMETER WithSchedule
    Install the optional daily Windows Task Scheduler job (default time 08:00 local).

.PARAMETER ScheduleTime
    Local time for the scheduled task in HH:MM format (default 08:00).

.PARAMETER NoSchedule
    Do not ask about installing a scheduled task.

.PARAMETER NoPath
    Do not modify the user PATH (useful for testing or custom wrappers).

.PARAMETER PythonPath
    Explicit path to a Python 3.10+ executable.
#>
[CmdletBinding()]
param(
    [switch]$WithSchedule,
    [switch]$NoSchedule,
    [switch]$NoPath,
    [string]$ScheduleTime = "08:00",
    [string]$PythonPath = ""
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

function Find-Python {
    param([string]$ExplicitPath)
    $candidates = @()
    if ($ExplicitPath) {
        $candidates += ,@($ExplicitPath)
    }
    $py = Get-Command py -ErrorAction SilentlyContinue
    if ($py) {
        $candidates += ,@($py.Source, "-3")
    }
    foreach ($name in @("python", "python3")) {
        $cmd = Get-Command $name -ErrorAction SilentlyContinue
        if ($cmd -and $cmd.Source -and ($cmd.Source -notmatch "WindowsApps")) {
            $candidates += ,@($cmd.Source)
        }
    }
    foreach ($candidate in $candidates) {
        $exe = $candidate[0]
        $prefix = @()
        if ($candidate.Length -gt 1) {
            $prefix = $candidate[1..($candidate.Length - 1)]
        }
        try {
            # A candidate may write to stderr (for example py -3 without Python 3);
            # keep that non-fatal while probing candidates.
            $previousErrorAction = $ErrorActionPreference
            $ErrorActionPreference = "Continue"
            try {
                $versionText = & $exe @prefix -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
                $probeExitCode = $LASTEXITCODE
            } finally {
                $ErrorActionPreference = $previousErrorAction
            }
            if ($probeExitCode -ne 0) { continue }
            $version = [version]($versionText | Select-Object -First 1).ToString().Trim()
            if ($version -ge [version]"3.10") {
                return @{ Exe = $exe; Prefix = $prefix; Version = $version }
            }
            Write-Host "Skipping $exe (Python $version found, 3.10+ required)."
        } catch {
            continue
        }
    }
    return $null
}

$repoDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
if (-not (Test-Path (Join-Path $repoDir "pyproject.toml"))) {
    throw "pyproject.toml not found in $repoDir. Run install.ps1 from the repository's scripts directory."
}

$python = Find-Python -ExplicitPath $PythonPath
if (-not $python) {
    throw "Python 3.10 or newer was not found. Install Python from https://www.python.org/ or pass -PythonPath."
}
Write-Host "Using Python $($python.Version): $($python.Exe)"

$installRoot = Join-Path $env:LOCALAPPDATA "opencode-provider-sync"
$venvDir = Join-Path $installRoot "venv"
$venvPython = Join-Path $venvDir "Scripts\python.exe"
$binDir = Join-Path $installRoot "bin"
$wrapper = Join-Path $binDir "opencode-provider-sync.cmd"

New-Item -ItemType Directory -Force -Path $installRoot | Out-Null
New-Item -ItemType Directory -Force -Path $binDir | Out-Null

if (-not (Test-Path $venvPython)) {
    Write-Host "Creating virtual environment: $venvDir"
    & $python.Exe @($python.Prefix) -m venv $venvDir
    if ($LASTEXITCODE -ne 0) { throw "Failed to create virtual environment." }
}

Write-Host "Installing opencode-provider-sync..."
& $venvPython -m pip install --disable-pip-version-check --upgrade $repoDir
if ($LASTEXITCODE -ne 0) { throw "pip install failed." }

$wrapperContent = @(
    "@echo off",
    "set `"PYTHONUTF8=1`"",
    "`"%~dp0..\venv\Scripts\python.exe`" -m opencode_provider_sync %*"
) -join "`r`n"
Set-Content -LiteralPath $wrapper -Value $wrapperContent -Encoding Ascii

if (-not $NoPath) {
    $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
    if ($null -eq $userPath) { $userPath = "" }
    $parts = @($userPath -split ";" | Where-Object { $_ -ne "" })
    if ($parts -notcontains $binDir) {
        $newPath = (($parts + $binDir) -join ";")
        [Environment]::SetEnvironmentVariable("Path", $newPath, "User")
        Write-Host "Added to user PATH: $binDir"
    } else {
        Write-Host "Already on user PATH: $binDir"
    }
} else {
    Write-Host "Skipped user PATH update (-NoPath)."
}
$env:Path = "$env:Path;$binDir"

Write-Host ""
Write-Host "Installed CLI: $wrapper"
& $wrapper --version

$installSchedule = $false
if ($WithSchedule) {
    $installSchedule = $true
} elseif (-not $NoSchedule -and [Environment]::UserInteractive) {
    $answer = Read-Host "Install optional daily scheduled update at $ScheduleTime local time? [y/N]"
    if ($answer -match "^(y|yes)$") { $installSchedule = $true }
}

if ($installSchedule) {
    Write-Host "Registering optional daily scheduled task (current user, no admin required)..."
    & $wrapper install-schedule --yes --time $ScheduleTime
    if ($LASTEXITCODE -ne 0) {
        Write-Warning "Scheduled task was not installed. You can retry later with: opencode-provider-sync install-schedule"
    }
} else {
    Write-Host "No scheduled task was installed (automatic updates are optional)."
}

Write-Host ""
Write-Host "Done. OpenCode configuration was not modified."
Write-Host "Next steps:"
Write-Host "  1. Inspect available configuration files:  opencode-provider-sync discover"
Write-Host "  2. Preview changes safely:                 opencode-provider-sync update --dry-run --diff"
Write-Host "  3. Apply after review:                     opencode-provider-sync update"
Write-Host "Open a new terminal if the 'opencode-provider-sync' command is not recognized yet."
