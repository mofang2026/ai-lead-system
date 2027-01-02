"""回复与转化：reply（收件箱轮询）与 conversion（登记/列表/校准反馈）。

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

def cmd_reply(args: argparse.Namespace) -> int:
    """W6 / 第 3 步：收件箱回执轮询（真实回复驱动状态推进）与只读查询。

    第 3 步支持 `--inbox imap`（只读 IMAP，凭据只读环境变量）；IMAP 入口按
    `contact_requests` 里 email 通道的目标过滤发件人，避免把无关邮件当回复入库。
    """
    adapter = None
    if args.action == "poll":
        kind = (args.inbox or os.environ.get("INBOX_ADAPTER") or "").strip().lower()
        senders = None
        if kind == "imap":
            dao = DAO(args.db)
            dao.init_db()
            senders = dao.reply_targets()
        adapter = make_inbox_adapter(args.inbox, file=args.inbox_file,
                                     fail_with=args.fail_with, senders=senders)
    _, reg = build(args.db, inbox_adapter=adapter)
    if args.action == "poll":
        params: dict[str, Any] = {"limit": args.limit}
        if args.operator:
            params["operator"] = args.operator
        result = reg.call("reply.poll", params)
    else:
        params = {}
        for key in ("request_id", "match_status", "intent"):
            value = getattr(args, key, None)
            if value:
                params[key] = value
        result = reg.call("reply.list", params)
    print(result.to_json())
    return 0 if result.ok else 1




def cmd_conversion(args: argparse.Namespace) -> int:
    """W6：转化结果登记 / 查询 / 回流校准报告。"""
    _, reg = build(args.db, report_root=args.report_dir)
    if args.action == "record":
        params: dict[str, Any] = {"outcome": args.outcome, "operator": args.operator}
        if args.lead_id is not None:
            params["lead_id"] = args.lead_id
        for key, attr in (("request_id", "request_id"), ("reply_id", "reply_id"),
                          ("currency", "currency"), ("note", "note"),
                          ("evidence_ref", "evidence_ref"),
                          ("occurred_at", "occurred_at")):
            value = getattr(args, attr, None)
            if value:
                params[key] = value
        if args.amount is not None:
            params["amount"] = args.amount
        result = reg.call("conversion.record", params)
    elif args.action == "list":
        params = {}
        for key in ("lead_id", "outcome", "request_id"):
            value = getattr(args, key, None)
            if value is not None:
                params[key] = value
        result = reg.call("conversion.list", params)
    else:
        result = reg.call("conversion.feedback", {})
    print(result.to_json())
    return 0 if result.ok else 1



