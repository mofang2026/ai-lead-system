"""CLI 基础：init-db / tools / call / route（注册表面向调用方）。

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

def cmd_init_db(args: argparse.Namespace) -> int:
    dao, _ = build(args.db)
    print(json.dumps({"ok": True, "db": str(dao.db_path)}, ensure_ascii=False))
    return 0




def cmd_tools(args: argparse.Namespace) -> int:
    _, reg = build(args.db)
    print(json.dumps({"count": len(reg.names), "descriptions": reg.descriptions()},
                     ensure_ascii=False, indent=2))
    return 0




def cmd_call(args: argparse.Namespace) -> int:
    _, reg = build(args.db, fail_with=args.fail_with)
    try:
        params = json.loads(args.params)
    except json.JSONDecodeError as exc:
        print(f"--params 不是合法 JSON: {exc}", file=sys.stderr)
        return 2
    if not isinstance(params, dict):
        print("--params 必须是 JSON 对象", file=sys.stderr)
        return 2
    result = reg.call(args.name, params)
    print(result.to_json())
    return 0 if result.ok else 1




def cmd_route(args: argparse.Namespace) -> int:
    hit = router.route(args.task)
    print(json.dumps({"route": hit, "pack_loaded": hit["pack"] is not None},
                     ensure_ascii=False, indent=2))
    if hit["pack"]:
        print("\n--- 按需加载的能力包全文 ---\n")
        print(router.load_pack(hit["pack"]))
    return 0



