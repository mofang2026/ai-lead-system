param(
    [int]$Port = 8765,
    [string]$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path,
    [string]$Python = "python"
)
$ErrorActionPreference = "Stop"
Set-Location $ProjectRoot

$logDir = Join-Path $ProjectRoot "logs\ops"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$out = Join-Path $logDir ("panel-" + (Get-Date -Format "yyyyMMdd") + ".log")
$err = "$out.err"

Start-Process -FilePath $Python `
    -ArgumentList @("demo/server.py", "--port", "$Port", "--no-browser") `
    -WorkingDirectory $ProjectRoot `
    -RedirectStandardOutput $out `
    -RedirectStandardError $err `
    -WindowStyle Hidden

Write-Output "panel started: http://127.0.0.1:$Port  (log: $out)"
