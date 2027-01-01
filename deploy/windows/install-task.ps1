param(
    [string]$Time = "09:05",
    [string]$TaskName = "ai-lead-daily"
)
$ErrorActionPreference = "Stop"
$script = Join-Path $PSScriptRoot "run-daily.ps1"

$action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$script`""
$trigger = New-ScheduledTaskTrigger -Daily -At $Time
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -DontStopOnIdleEnd

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
    -Settings $settings -Force `
    -Description "ai-lead-system daily: cron tick -> daily report -> weekly report -> backup -> health gate" | Out-Null

Write-Output "scheduled task '$TaskName' daily at $Time"
Write-Output "run now:  Start-ScheduledTask -TaskName $TaskName"
Write-Output "inspect:  Get-ScheduledTaskInfo -TaskName $TaskName"
