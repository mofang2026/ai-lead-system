: <<'CMD_BLOCK'
@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8

python --version >nul 2>nul
if errorlevel 1 (
  echo [ERROR] Python 3.12+ not found in PATH.
  echo Install Python and retry, or run: python demo\server.py --no-browser
  pause
  exit /b 1
)

echo Starting ai-lead-system demo panel...
python demo\server.py %*
if errorlevel 1 (
  echo [ERROR] Panel stopped with an error. See the message above.
  pause
  exit /b 1
)
exit /b 0
CMD_BLOCK

set -euo pipefail
cd "$(dirname "$0")"
if ! command -v python >/dev/null 2>&1; then
  echo "[ERROR] Python 3.12+ not found in PATH" >&2
  exit 1
fi
export PYTHONIOENCODING=utf-8
exec python demo/server.py "$@"
