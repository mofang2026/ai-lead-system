"""可选的数据重建：把演示链路固化成一条命令，供 ``server.py --reseed`` 调用。

零外部平台调用；只重建 ``data/demo-run.db`` 与本地报告/回执/日志。
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def build_steps(date_str: str) -> list[tuple[str, list[str]]]:
    from datetime import date, timedelta
    due_date = (date.fromisoformat(date_str) + timedelta(days=1)).isoformat()
    return [
        ("初始化 / 幂等迁移", ["init-db"]),
        ("AB 线索发现", ["discover", "--strategy", "AB", "--keyword", "品牌设计"]),
        ("L1 邮件端到端", ["contact", "--target-id", "ops@example.com"]),
        ("登记 discover 调度", ["cron", "register", "--task-type", "discover",
                             "--strategy", "A", "--cron", "0 9 * * *", "--confirm"]),
        ("登记 follow_up 调度", ["cron", "register", "--task-type", "follow_up", "--confirm"]),
        ("触发 09:00 tick", ["cron", "tick", "--at", f"{date_str} 09:00"]),
        ("生成运营日报", ["daily", "--date", date_str]),
        ("登记跟进", ["followup", "add", "--target-id", "lead-20001",
                    "--due-at", f"{due_date} 09:00", "--reason", "客户说明天再买"]),
        ("企业核验 quote", ["verify", "quote"]),
        ("企业核验 install", ["verify", "install", "--confirm"]),
        ("企业核验 query", ["verify", "query", "--company", "某某科技有限公司"]),
        ("L2 会话引用登记", ["platform", "prepare", "--platform", "douyin", "--channel", "dm",
                          "--session-ref", "douyin-main-01", "--signing-ref", "relay-sign-01",
                          "--ofb-key-ref", "ofb-ref-01", "--confirm"]),
        ("L2 私信端到端", ["contact", "--platform", "douyin", "--channel", "dm",
                        "--target-type", "creator", "--target-id", "12345678901"]),
        ("重生成运营日报", ["daily", "--date", date_str]),
    ]


def reseed(db: Path, date_str: str) -> str:
    if db.exists():
        try:
            db.unlink()
        except OSError as exc:
            raise RuntimeError(f"演示库被占用（面板可能还在运行），无法重建：{exc}") from exc
    steps = build_steps(date_str)
    for i, (label, tail) in enumerate(steps, 1):
        env = dict(os.environ, READ_ADAPTER="fake", RSS_FILE="", RSS_FEEDS="")
        proc = subprocess.run([sys.executable, "-m", "src.main", "--db", str(db), *tail],
                              cwd=ROOT, env=env, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=120)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[:400]
            raise RuntimeError(f"第 {i} 步「{label}」失败：{detail}")
        print(f"  [{i:02d}/{len(steps)}] {label}", flush=True)
    return f"{len(steps)} 步完整链路"


if __name__ == "__main__":
    from datetime import date
    print(reseed(ROOT / "data" / "demo-run.db", date.today().isoformat()))
