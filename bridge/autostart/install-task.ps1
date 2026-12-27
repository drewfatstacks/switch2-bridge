# Switch2Bridge autostart installer: registers the bridge to run at
# logon (current user) and restart on failure (3x, 1 min apart).
#
#   powershell -File bridge\autostart\install-task.ps1            # install
#   powershell -File bridge\autostart\install-task.ps1 -DryRun    # print only
#
# Optional overrides: -Python, -Port, -TaskName. The action runs
#   <Python> -m bridge --port <Port> with the working directory set to
# the repo root (this script's parent's parent), so `python -m bridge`
# resolves the bridge/ package and web/ regardless of where the task
# starts from.
#
# Test seam: with BRIDGE_TASK_EXEC set to a file path, the registration
# command is appended to that file instead of executed - tests
# (tests/bridge/test_main.py) prove the command without ever touching
# Task Scheduler.

param(
    [string]$Python,
    [int]$Port = 8765,
    [string]$TaskName = 'Switch2Bridge',
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
if (-not $Python) { $Python = Join-Path $RepoRoot '.venv\Scripts\python.exe' }
$Owner = "$env:USERDOMAIN\$env:USERNAME"

# The exact registration this script performs, as one command string.
# -DryRun prints it; the BRIDGE_TASK_EXEC seam logs it. Proven by tests.
$Command = "Register-ScheduledTask -TaskName '$TaskName' -Action " +
    "(New-ScheduledTaskAction -Execute '$Python' " +
    "-Argument '-m bridge --port $Port' " +
    "-WorkingDirectory '$RepoRoot') " +
    "-Trigger (New-ScheduledTaskTrigger -AtLogOn -User " +
    "'$env:USERNAME') " +
    "-Settings (New-ScheduledTaskSettingsSet -RestartCount 3 " +
    "-RestartInterval (New-TimeSpan -Minutes 1) " +
    "-ExecutionTimeLimit ([TimeSpan]::Zero)) " +
    "-Principal (New-ScheduledTaskPrincipal -UserId '$Owner' " +
    "-LogonType Interactive)"

if ($DryRun) {
    Write-Output $Command
    exit 0
}

if ($env:BRIDGE_TASK_EXEC) {
    [IO.File]::AppendAllText($env:BRIDGE_TASK_EXEC, $Command + "`r`n")
    Write-Output "logged to BRIDGE_TASK_EXEC (no registration performed)"
    exit 0
}

$Python = (Resolve-Path -LiteralPath $Python).Path
$Action = New-ScheduledTaskAction -Execute $Python `
    -Argument "-m bridge --port $Port" -WorkingDirectory $RepoRoot
$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$Settings = New-ScheduledTaskSettingsSet -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero)
$Principal = New-ScheduledTaskPrincipal -UserId $Owner `
    -LogonType Interactive

Register-ScheduledTask -TaskName $TaskName -Action $Action `
    -Trigger $Trigger -Settings $Settings -Principal $Principal | Out-Null
Write-Output ("Installed scheduled task '$TaskName' (bridge at logon, " +
    "restart on failure 3x / 1 min). Manage: Get-ScheduledTask " +
    "-TaskName $TaskName")
