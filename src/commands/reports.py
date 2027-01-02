"""报告与巡检：cron / daily / weekly（周报指标）与 health（一致性门禁）。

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

def cmd_cron(args: argparse.Namespace) -> int:
    """P3：两类 cron 任务的登记、触发与查看。"""
    judge = make_judge(args.judge, model=args.llm_model, endpoint=args.llm_endpoint,
                       timeout=args.llm_timeout)
    _, reg, sched = build_stack(args.db, fail_with=args.fail_with,
                                report_root=args.report_dir, log_root=args.log_dir,
                                judge=judge)
    if args.action == "register":
        scope: dict[str, Any] = {}
        for key, value in (("strategy", args.strategy), ("keyword", args.keyword),
                           ("post_url", args.post_url), ("limit", args.limit)):
            if value is not None:
                scope[key] = value
        params: dict[str, Any] = {
            "task_type": args.task_type, "scope": scope,
            "user_confirmed": args.confirm,
        }
        if args.cron is not None:  # 缺省交给 scheduler 用默认 cron，不传 None 触发类型校验
            params["cron_expr"] = args.cron
        result = reg.call("schedule.register", params)
    elif args.action == "tick":
        result = sched.tick(args.at)
    elif args.action == "run":
        result = reg.call("schedule.run", {"schedule_id": args.id})
    elif args.action == "status":
        result = reg.call("schedule.status", {})
    else:  # crontab
        print(sched.render_crontab(), end="")
        return 0
    print(result.to_json())
    return 0 if result.ok else 1




def cmd_daily(args: argparse.Namespace) -> int:
    """P3：显式生成运营日报（不是第三类 cron 任务）。"""
    _, reg = build(args.db, report_root=args.report_dir)
    params = {"date": args.date} if args.date else {}
    result = reg.call("report.daily", params)
    print(result.to_json())
    return 0 if result.ok else 1




def cmd_weekly(args: argparse.Namespace) -> int:
    """第 2 步：按 ISO 周聚合本地事实生成周报（reports/weekly/）。"""
    _, reg = build(args.db, report_root=args.report_dir)
    params = {"week": args.week} if args.week else {}
    result = reg.call("report.weekly", params)
    if args.json or not result.ok:
        print(result.to_json())
        return 0 if result.ok else 1
    snap = result.data["snapshot"]
    lead, contacts, replies, conv = (snap["leads"], snap["contacts"],
                                     snap["replies"], snap["conversions"])
    rate, a_grade, first = replies["rate"], conv["a_grade"], contacts["first_contact"]
    print(f"周报 {result.data['week']}（{result.data['start']} ~ {result.data['end']}）"
          + (" · 部分周" if result.data.get("partial") else ""))
    print(f"  文件：{result.data['md_path']}")
    median = lead["score_median_week"]
    avg = first["avg_hours"]
    print(f"  线索：新增 {lead['new']} · 合格 {lead['qualified_new']} · 本周评分 "
          f"{lead['scored_in_week']} · 评分中位数 "
          + ("无样本" if median is None else f"{median:g}")
          + f" · 合格未评分 {lead['unscored_qualified']}")
    print("  首次联络：平均 " + ("无样本" if avg is None else f"{avg:g} 小时")
          + f"（样本 {first['samples']} 条）")
    print(f"  回复率：{rate['numerator']}/{rate['denominator']} = "
          + ("无样本" if rate["rate"] is None else f"{rate['rate'] * 100:.1f}%"))
    print(f"  A 档转化率（本周登记）：{a_grade['won']}/{a_grade['total']} = "
          + ("无样本" if a_grade["rate"] is None else f"{a_grade['rate'] * 100:.1f}%"))
    return 0




def cmd_health(args: argparse.Namespace) -> int:
    """只读一致性巡检：不写库、不调外部平台，退出码即门禁结论。

    退出码：0 = 通过（或 --fail-on none）；1 = 命中门禁；2 = 参数/环境错误。
    """
    dao = DAO(args.db)
    now = None
    if args.now:
        try:
            now = datetime.fromisoformat(args.now)
        except ValueError:
            print(json.dumps({"ok": False, "error": f"--now 不是合法时间：{args.now}"},
                             ensure_ascii=False))
            return 2
    try:
        dao.init_db()
        checks = health.run_checks(dao, report_root=args.reports_dir, now=now)
    except Exception as exc:  # 门禁自身出问题要能被区分，不能混成"数据不健康"
        print(json.dumps({"ok": False,
                          "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
        return 2
    failed = health.gate_failed(checks, args.fail_on)
    if args.json:
        print(json.dumps(health.as_dict(checks, fail_on=args.fail_on, failed=failed),
                         ensure_ascii=False, indent=2))
    else:
        print(health.render(checks, db=str(dao.db_path), fail_on=args.fail_on,
                            failed=failed, now=now))
    return 1 if failed else 0



