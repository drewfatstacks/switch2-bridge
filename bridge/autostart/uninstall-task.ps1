# Switch2Bridge autostart uninstaller: removes the bridge's scheduled
# task for the current user. Idempotent - a missing task is not an
# error (SilentlyContinue), so running it twice or before install is
# safe.
#
#   powershell -File bridge\autostart\uninstall-task.ps1            # remove
#   powershell -File bridge\autostart\uninstall-task.ps1 -DryRun    # print only
#
# Test seam: with BRIDGE_TASK_EXEC set to a file path, the unregister
# command is appended to that file instead of executed - tests prove
# the command without touching Task Scheduler.

param(
    [string]$TaskName = 'Switch2Bridge',
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'

# The exact removal this script performs (non-interactive, idempotent).
$Command = "Unregister-ScheduledTask -TaskName '$TaskName' " +
    "-Confirm:`$false -ErrorAction SilentlyContinue"

if ($DryRun) {
    Write-Output $Command
    exit 0
}

if ($env:BRIDGE_TASK_EXEC) {
    [IO.File]::AppendAllText($env:BRIDGE_TASK_EXEC, $Command + "`r`n")
    Write-Output "logged to BRIDGE_TASK_EXEC (no task removal performed)"
    exit 0
}

# -Confirm:$false keeps the removal non-interactive; SilentlyContinue
# makes a missing task a no-op.
Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false `
    -ErrorAction SilentlyContinue
Write-Output ("Removed scheduled task '$TaskName' (if it was present). " +
    "A running bridge keeps serving until its window/process is stopped.")
