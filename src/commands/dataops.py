"""数据治理：prune（保留期清理）/ forget（主体删除）/ backup / restore。

从 src/main.py 拆出（工程化收尾）；main.py 通过 src.commands 重导出保持导入兼容。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

from src import backup, errors, evaluation, guard, health, metrics, notify, privacy, router
from src import auth as auth_module
from src.adapters.email import EmailChannel
from src.adapters.fake import FakeReadAdapter
from src.adapters.imap_inbox import ImapInboxAdapter
from src.adapters.llm import OllamaClient, ollama_from_env
from src.adapters.platform_write import FakePlatformAdapter, RelayPlatformAdapter
from src.adapters.rss import RssReadAdapter
from src.adapters.verification import FakeVerificationAdapter, TycCliAdapter
from src.dao import DAO
from src.drafting import DraftGenerator
from src.inbox import FakeInboxAdapter, FileInboxAdapter
from src.llm_judge import FallbackJudge, LLMJudge
from src.registry import Registry, build_registry
from src.result import Result
from src.scheduler import Scheduler
from src.workflows import lead_hunting as hunting
from src.workflows.interaction import Interaction
from src.workflows.platform_write import PlatformWrite
from src.workflows.reply_flow import ConversionWorkflow, ReplyWorkflow
from src.workflows.review import DraftWorkflow
from src.workflows.verification import Verification

from src.commands._stack import (
    DEFAULT_DB, PROJECT_ROOT, SAMPLE_CREATOR, build, build_stack,
    make_draft_generator, make_inbox_adapter, make_judge, make_read_adapter,
)

def cmd_prune(args: argparse.Namespace) -> int:
    """第 1 步：保留期清理。默认 dry-run，只删派生文件；--apply 才真正删除并写审计。"""
    root = Path(args.root).resolve() if args.root else PROJECT_ROOT
    selected = {"reports": bool(args.reports), "logs": bool(args.logs),
                "backups": bool(args.backups), "audit": bool(args.audit),
                "replies": bool(args.replies)}
    if not any(selected.values()):
        selected = {key: True for key in selected}
    apply = bool(args.apply and not args.dry_run)
    try:
        plan = privacy.prune(
            root, db_path=args.db, keep_days=args.keep_days, apply=apply,
            reports=selected["reports"], logs=selected["logs"],
            backups=selected["backups"], audit=selected["audit"],
            replies=selected["replies"],
            operator=args.operator or "prune")
    except Exception as exc:
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"},
                         ensure_ascii=False))
        return 2
    if args.json:
        print(json.dumps(plan, ensure_ascii=False, indent=2))
    else:
        mode = "DRY-RUN（不改任何文件；加 --apply 实删）" if plan["dry_run"] else "已执行删除"
        print(f"保留期清理 · {mode} · keep-days={plan['keep_days']} · cutoff={plan['cutoff']}")
        for key, label in (("reports", "报告"), ("logs", "日志/回执"),
                           ("backups", "旧备份")):
            sec = plan[key]
            print(f"  {label}: 候选 {sec['count']} · 已删 {sec['removed']}")
        audit_plan = plan["audit"]
        print(f"  审计日志: 超期 {audit_plan['rows']} 行 · 按月 {audit_plan['months'] or '{}'}"
              f" · {'已归档并删除' if audit_plan['archived'] else '未动'}")
        if audit_plan.get("error"):
            print(f"  审计日志处理失败: {audit_plan['error']}")
        reply_plan = plan.get("replies") or {}
        print(f"  回复正文: 超期 {reply_plan.get('rows', 0)} 行 · 已抹为 [已删除] "
              f"{reply_plan.get('scrubbed', 0)} 行")
        if reply_plan.get("error"):
            print(f"  回复正文处理失败: {reply_plan['error']}")
        hints = plan["hints"]
        if hints["count"]:
            shown = ", ".join(hints["test_dbs"][:8])
            more = " …" if hints["count"] > 8 else ""
            print(f"  提示: data/ 下有 {hints['count']} 个测试残留库（不在自动删除范围）：{shown}{more}")
    return 0 if plan.get("ok") else 1




def cmd_forget(args: argparse.Namespace) -> int:
    """第 1 步：数据主体删除（走注册表，strict 模式下需 admin 权限）。"""
    _, reg = build(args.db)
    params: dict[str, Any] = {"lead_id": args.lead_id, "confirm": bool(args.confirm)}
    if args.operator:
        params["operator"] = args.operator
    if args.reason:
        params["reason"] = args.reason
    result = reg.call("lead.forget", params)
    print(result.to_json())
    return 0 if result.ok else 1




def cmd_backup(args: argparse.Namespace) -> int:
    """在线备份 + 校验 + 保留策略；不做任何写业务库的操作。"""
    try:
        info = backup.create_backup(Path(args.db), Path(args.out), keep=args.keep)
    except backup.BackupError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 2
    if args.json:
        print(json.dumps({"ok": True, **info}, ensure_ascii=False, indent=2))
    else:
        print(f"备份完成：{info['path']}")
        print(f"  user_version={info['user_version']} · 表 {info['tables']} · "
              f"{info['size'] / 1024:.1f} KB · sha256={info['sha256'][:12]}…")
        if info["pruned"]:
            print(f"  已清理旧备份：{', '.join(info['pruned'])}")
    return 0




def cmd_restore(args: argparse.Namespace) -> int:
    """从备份恢复：先校验 sha256/完整性，目标存在须 --force。"""
    try:
        info = backup.restore(Path(args.source), Path(args.db), force=args.force)
    except backup.BackupError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 2
    if args.json:
        print(json.dumps({"ok": True, **info}, ensure_ascii=False, indent=2))
    else:
        print(f"恢复完成：{info['restored_to']}（来自 {info['from']}）")
        print(f"  user_version={info['user_version']} · 表 {info['tables']} · "
              f"integrity={info['integrity']}")
    return 0



