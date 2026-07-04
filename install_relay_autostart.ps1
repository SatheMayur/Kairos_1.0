# =====================================================================
#  Kairos - install the Naukri Relay to start automatically at logon.
#  Registers a Windows Scheduled Task "KairosNaukriRelay" (via the Task
#  Scheduler COM API, so we can use StopExisting) that runs
#  relay_service.bat in your interactive session (Chrome visible),
#  restarts on failure, never times out, and replaces any stale instance.
#
#  Run once:   powershell -ExecutionPolicy Bypass -File install_relay_autostart.ps1
#  Remove:     powershell -ExecutionPolicy Bypass -File install_relay_autostart.ps1 -Uninstall
# =====================================================================
param([switch]$Uninstall)

$ErrorActionPreference = "Stop"
$taskName = "KairosNaukriRelay"
$dir = Split-Path -Parent $MyInvocation.MyCommand.Definition
$bat = Join-Path $dir "relay_service.bat"
$userId = "$env:USERDOMAIN\$env:USERNAME"

$svc = New-Object -ComObject Schedule.Service
$svc.Connect()
$root = $svc.GetFolder("\")

if ($Uninstall) {
    try { $root.DeleteTask($taskName, 0); Write-Host "Removed scheduled task '$taskName'." }
    catch { Write-Host "Task '$taskName' not found (nothing to remove)." }
    return
}

if (-not (Test-Path $bat)) { throw "relay_service.bat not found next to this script ($bat)." }

$td = $svc.NewTask(0)
$td.RegistrationInfo.Description = "Kairos Naukri relay - serves Resdex searches to Kairos. Auto-starts at logon."
$td.RegistrationInfo.Author      = "Kairos"

# Settings
$td.Settings.MultipleInstances       = 3          # 3 = StopExisting (kill stale, start fresh)
$td.Settings.DisallowStartIfOnBatteries = $false
$td.Settings.StopIfGoingOnBatteries  = $false
$td.Settings.AllowHardTerminate      = $true
$td.Settings.StartWhenAvailable      = $true
$td.Settings.ExecutionTimeLimit      = "PT0S"      # no time limit
$td.Settings.RestartCount            = 999
$td.Settings.RestartInterval         = "PT1M"      # (fires only if the action process exits)
$td.Settings.Enabled                 = $true

# Trigger: at THIS user's logon (type 9 = TASK_TRIGGER_LOGON)
$trig = $td.Triggers.Create(9)
$trig.UserId = $userId

# Action: run the supervisor .bat via cmd.exe (type 0 = TASK_ACTION_EXEC)
$act = $td.Actions.Create(0)
$act.Path             = "cmd.exe"
$act.Arguments        = "/c `"$bat`""
$act.WorkingDirectory = $dir

# Principal: interactive session (Chrome must be visible), limited privileges
$td.Principal.LogonType = 3   # TASK_LOGON_INTERACTIVE_TOKEN
$td.Principal.RunLevel  = 0   # TASK_RUNLEVEL_LUA (limited)

# Register (6 = TASK_CREATE_OR_UPDATE; logon type 3 = interactive token)
$root.RegisterTaskDefinition($taskName, $td, 6, $userId, $null, 3) | Out-Null

Write-Host "Installed scheduled task '$taskName' (MultipleInstances=StopExisting)."
Write-Host "It starts the Naukri relay automatically every time you log in."
Write-Host ""
Write-Host "Start now:   Start-ScheduledTask -TaskName $taskName"
Write-Host "Status:      Get-ScheduledTask -TaskName $taskName | Get-ScheduledTaskInfo"
Write-Host "Stop:        Stop-ScheduledTask  -TaskName $taskName"
Write-Host "Remove:      powershell -ExecutionPolicy Bypass -File install_relay_autostart.ps1 -Uninstall"
