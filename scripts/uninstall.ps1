#Requires -Version 5.1
<#
.SYNOPSIS
    Uninstall opencode-provider-sync for the current user.

.DESCRIPTION
    Removes the scheduled task (if present), the CLI wrapper and the wrapper directory from
    the user PATH. OpenCode configuration files are never touched.

    Tool data (virtual environment, backups, cache, ownership state) is kept by default
    because backups may be needed later. Use -RemoveData (or confirm the separate prompt)
    to delete it. No administrator rights are required.
#>
[CmdletBinding()]
param(
    [switch]$RemoveData,
    [switch]$Yes
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$installRoot = Join-Path $env:LOCALAPPDATA "opencode-provider-sync"
$venvPython = Join-Path $installRoot "venv\Scripts\python.exe"
$binDir = Join-Path $installRoot "bin"
$wrapper = Join-Path $binDir "opencode-provider-sync.cmd"
$taskName = "OpenCodeProviderSync"

# Remove the scheduled task created by this tool, if it exists.
$taskQuery = & schtasks.exe /Query /TN $taskName 2>$null
if ($LASTEXITCODE -eq 0) {
    & schtasks.exe /Delete /TN $taskName /F | Out-Null
    Write-Host "Removed scheduled task: $taskName"
} else {
    Write-Host "Scheduled task not installed: $taskName"
}

if (Test-Path $wrapper) {
    Remove-Item -LiteralPath $wrapper -Force
    Write-Host "Removed CLI wrapper: $wrapper"
}

# Remove only our bin directory from the user PATH.
$userPath = [Environment]::GetEnvironmentVariable("Path", "User")
if ($userPath) {
    $parts = @($userPath -split ";" | Where-Object { $_ -ne "" -and $_ -ne $binDir })
    if (($parts -join ";") -ne $userPath) {
        [Environment]::SetEnvironmentVariable("Path", ($parts -join ";"), "User")
        Write-Host "Removed from user PATH: $binDir"
    }
}

if (-not (Test-Path $installRoot)) {
    Write-Host "Nothing else to remove."
    exit 0
}

$remove = [bool]$RemoveData
if (-not $remove -and -not $Yes -and [Environment]::UserInteractive) {
    $answer = Read-Host "Also remove tool data (venv, backups, cache, ownership state)? OpenCode config is NOT touched. [y/N]"
    if ($answer -match "^(y|yes)$") { $remove = $true }
}

if ($remove) {
    Remove-Item -LiteralPath $installRoot -Recurse -Force
    Write-Host "Removed tool data directory: $installRoot"
} else {
    Write-Host "Kept tool data (including backups): $installRoot"
    Write-Host "To remove it later: run uninstall.ps1 -RemoveData, or delete that directory manually."
}
Write-Host "OpenCode configuration files were not modified."
