param(
    [string]$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path,
    [string]$Python = "python"
)
$ErrorActionPreference = "Continue"
Set-Location $ProjectRoot

$logDir = Join-Path $ProjectRoot "logs\ops"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$log = Join-Path $logDir ("daily-" + (Get-Date -Format "yyyyMMdd-HHmmss") + ".log")

& $Python -m src.main cron tick   *>> $log
& $Python -m src.main daily       *>> $log
# 第 2 步周报：上一完整周（滚动刷新）+ 当前周（部分周）
& $Python -m src.main weekly --week last *>> $log
& $Python -m src.main weekly      *>> $log
& $Python -m src.main backup --out backups --keep 14 *>> $log

# health gate last: its exit code is the task result (0 pass / 1 blocked / 2 error)
& $Python -m src.main health --fail-on error *>> $log
$code = $LASTEXITCODE

# keep 30 days of ops logs
Get-ChildItem $logDir -Filter "daily-*.log" -ErrorAction SilentlyContinue |
    Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-30) } |
    Remove-Item -Force -ErrorAction SilentlyContinue

exit $code
