"""联络与草稿：contact（send/advance 链路）与 draft（generate/list/review/preview）。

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

def cmd_contact(args: argparse.Namespace) -> int:
    """预览 → 授权且内容一致 → 提交 → 回执落盘；L2 通道额外经过会话闸门。

    W6 增加 `contact advance`：受控推进（真实回执驱动或显式确认），不绕过 guard。
    """
    if getattr(args, "action", "send") == "advance":
        _, reg = build(args.db)
        params: dict[str, Any] = {
            "request_id": args.request_id, "state": args.state,
            "user_confirmed": bool(args.confirm),
        }
        if args.reply_id:
            params["reply_id"] = args.reply_id
        if args.operator:
            params["operator"] = args.operator
        if args.note:
            params["note"] = args.note
        result = reg.call("contact.advance", params)
        print(result.to_json())
        return 0 if result.ok else 1
    _, reg = build(args.db, channel_outcome=args.outcome, log_root=args.log_dir,
                   platform_adapter=args.platform_adapter,
                   platform_outcome=args.platform_outcome,
                   platform_missing=args.platform_missing)
    params: dict[str, Any] = {
        "platform": args.platform, "account_id": args.account_id,
        "target_id": args.target_id, "channel": args.channel,
        "content": args.content, "target_type": args.target_type,
        "authorized": True,
    }
    if args.draft_id:
        params["draft_id"] = args.draft_id
    if args.authorized_by:
        params["authorized_by"] = args.authorized_by
    preview = reg.call("contact.preview", params)
    if not preview.ok:
        print(preview.to_json())
        return 1
    key = {"request_id": preview.data["request_id"]}
    confirm = reg.call("contact.confirm", dict(key, content_hash=preview.data["content_hash"]))
    status = reg.call("contact.status", key)
    print(json.dumps({"preview": preview.to_dict(), "confirm": confirm.to_dict(),
                      "status": status.to_dict()}, ensure_ascii=False, indent=2))
    return 0 if confirm.ok else 1




def cmd_draft(args: argparse.Namespace) -> int:
    """W4：生成待审草稿 / 查询 / 审核 / 停在授权闸门的预览（绝不自动 confirm）。"""
    generator = make_draft_generator(model=args.llm_model, endpoint=args.llm_endpoint,
                                     timeout=args.llm_timeout)
    dao, reg = build(args.db, draft_generator=generator)

    if args.action == "generate":
        params: dict[str, Any] = {"lead_id": args.lead_id}
        if args.topic:
            params["topic"] = args.topic
        if args.operator:
            params["created_by"] = args.operator
        result = reg.call("draft.generate", params)
    elif args.action == "list":
        params = {}
        if args.lead_id is not None:
            params["lead_id"] = args.lead_id
        if args.review_state:
            params["review_state"] = args.review_state
        result = reg.call("draft.list", params)
    elif args.action == "review":
        params = {"draft_id": args.draft_id, "state": args.state}
        if args.operator:
            params["operator"] = args.operator
        if args.note:
            params["note"] = args.note
        result = reg.call("draft.review", params)
    else:  # preview：只到授权闸门，不调用 contact.confirm
        if not args.draft_id:
            print(Result.failure(errors.INVALID_PARAMS,
                                 "preview 动作须给 --draft-id").to_json())
            return 1
        draft = dao.get_draft(args.draft_id)
        if draft is None:
            print(Result.failure(errors.DRAFT_REVIEW_REQUIRED,
                                 f"草稿不存在：{args.draft_id}").to_json())
            return 1
        lead = dao.get_lead(draft["lead_id"])
        params = {
            "platform": args.platform or (lead or {}).get("platform", "fake"),
            "account_id": args.account_id,
            "target_id": args.target_id or (lead or {}).get("creator_id"),
            "target_type": args.target_type,
            "channel": args.channel,
            "content": args.content or draft["content"],
            "draft_id": args.draft_id,
            "authorized": bool(args.authorized),
        }
        if args.authorized_by:
            params["authorized_by"] = args.authorized_by
        result = reg.call("contact.preview", params)
        if result.ok:
            result.data["gate"] = "停在授权闸门；未调用 contact.confirm，不产生任何发送"
    print(result.to_json())
    return 0 if result.ok else 1



