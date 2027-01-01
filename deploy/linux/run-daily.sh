#!/usr/bin/env bash
# 每日任务：tick -> 日报 -> 周报 -> 备份 -> 巡检门禁（与 Windows run-daily.ps1 同口径）
set -uo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$ROOT"
PY="${PYTHON:-python3}"
mkdir -p logs/ops
LOG="logs/ops/daily-$(date +%Y%m%d-%H%M%S).log"

"$PY" -m src.main cron tick   >> "$LOG" 2>&1
"$PY" -m src.main daily       >> "$LOG" 2>&1
# 第 2 步周报：上一完整周（滚动刷新，周日后定型）+ 当前周（部分周，报告内标注）
"$PY" -m src.main weekly --week last >> "$LOG" 2>&1
"$PY" -m src.main weekly      >> "$LOG" 2>&1
"$PY" -m src.main backup --out backups --keep 14 >> "$LOG" 2>&1

# 退出码即门禁结论：0 通过 / 1 命中 / 2 参数或环境错误
"$PY" -m src.main health --fail-on error >> "$LOG" 2>&1
CODE=$?

# 只保留 30 天的运维日志
find logs/ops -name 'daily-*.log' -mtime +30 -delete 2>/dev/null || true
exit "$CODE"
