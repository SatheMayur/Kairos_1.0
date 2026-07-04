# =====================================================================
#  Kairos - install the SERVER and WHATSAPP BRIDGE to start at logon.
#  Registers Windows Scheduled Tasks "KairosServer" and
#  "KairosWhatsAppBridge" (same pattern as install_relay_autostart.ps1:
#  interactive session, restart-on-fail, StopExisting).
#
#  Run once:   powershell -ExecutionPolicy Bypass -File install_autostart.ps1
#  Remove:     powershell -ExecutionPolicy Bypass -File install_autostart.ps1 -Uninstall
# =====================================================================
param([switch]$Uninstall)

$ErrorActionPreference = "Stop"
$dir = Split-Path -Parent $MyInvocation.MyCommand.Definition
$userId = "$env:USERDOMAIN\$env:USERNAME"

$tasks = @(
    @{ Name = "KairosServer";         Bat = Join-Path $dir "server_service.bat";
       Desc = "Kairos server (uvicorn :8000) - auto-starts at logon, restarts on crash." },
    @{ Name = "KairosWhatsAppBridge"; Bat = Join-Path $dir "bridge_service.bat";
       Desc = "Kairos WhatsApp bridge (bridge.js) - auto-starts at logon, restarts on crash." }
)

$svc = New-Object -ComObject Schedule.Service
$svc.Connect()
$root = $svc.GetFolder("\")

if ($Uninstall) {
    foreach ($t in $tasks) {
        try { $root.DeleteTask($t.Name, 0); Write-Host "Removed scheduled task '$($t.Name)'." }
        catch { Write-Host "Task '$($t.Name)' not found (nothing to remove)." }
    }
    return
}

foreach ($t in $tasks) {
    if (-not (Test-Path $t.Bat)) { throw "$($t.Bat) not found." }

    $td = $svc.NewTask(0)
    $td.RegistrationInfo.Description = $t.Desc
    $td.RegistrationInfo.Author      = "Kairos"

    $td.Settings.MultipleInstances          = 3       # StopExisting
    $td.Settings.DisallowStartIfOnBatteries = $false
    $td.Settings.StopIfGoingOnBatteries     = $false
    $td.Settings.AllowHardTerminate         = $true
    $td.Settings.StartWhenAvailable         = $true
    $td.Settings.ExecutionTimeLimit         = "PT0S"  # no time limit
    $td.Settings.RestartCount               = 999
    $td.Settings.RestartInterval            = "PT1M"
    $td.Settings.Enabled                    = $true

    $trig = $td.Triggers.Create(9)   # at this user's logon
    $trig.UserId = $userId

    $act = $td.Actions.Create(0)
    $act.Path             = "cmd.exe"
    $act.Arguments        = "/c `"$($t.Bat)`""
    $act.WorkingDirectory = $dir

    $td.Principal.LogonType = 3   # interactive token (windows visible)
    $td.Principal.RunLevel  = 0

    $root.RegisterTaskDefinition($t.Name, $td, 6, $userId, $null, 3) | Out-Null
    Write-Host "Installed scheduled task '$($t.Name)'."
}

Write-Host ""
Write-Host "Both start automatically at every logon. Manual controls:"
Write-Host "  Start-ScheduledTask -TaskName KairosServer"
Write-Host "  Start-ScheduledTask -TaskName KairosWhatsAppBridge"
