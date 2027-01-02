"""线索发现与评测：discover（策略 A/B）与 eval（规则/本地 Ollama/云端判定）。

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

def cmd_discover(args: argparse.Namespace) -> int:
    """P1：跑一轮线索发现并落盘报告。"""
    judge = make_judge(args.judge, model=args.llm_model, endpoint=args.llm_endpoint,
                       timeout=args.llm_timeout)
    dao, reg = build(args.db, fail_with=args.fail_with, report_root=args.report_dir,
                     judge=judge)
    real = args.read_adapter == "rss"
    scope = hunting.Scope(
        platform="rss" if real else "fake",
        strategy=args.strategy,
        keyword=args.keyword,
        # post_url 一律透传：rss 契约不含评论读取，适配器会显式报
        # CAPABILITY_MISSING；此前 rss 模式下硬置 None，导致用户明明传了
        # --post-url 却收到误导性的「缺少 post_url」。
        post_url=args.post_url,
        max_explore=args.max_explore,
    )
    if args.match_terms:
        scope = replace(scope, match_terms=tuple(t for t in args.match_terms.split(",") if t))
    if args.exclude_terms:
        scope = replace(scope, exclude_terms=tuple(t for t in args.exclude_terms.split(",") if t))
    result = hunting.run(scope, dao, reg, judge=judge, report_root=args.report_dir)
    print(result.to_json())
    return 0 if result.ok else 1


def _eval_scope(args: argparse.Namespace) -> hunting.Scope:
    scope = hunting.Scope(keyword="品牌设计")
    if args.match_terms:
        scope = replace(scope, match_terms=tuple(t for t in args.match_terms.split(",") if t))
    if args.exclude_terms:
        scope = replace(scope, exclude_terms=tuple(t for t in args.exclude_terms.split(",") if t))
    return scope


def _eval_one(args: argparse.Namespace, set_path: str | Path | None,
              scope: hunting.Scope) -> dict[str, Any]:
    """单集评测：每集用独立判定器实例，避免 stats 跨集合累计。"""
    meta, cases = evaluation.load_set(set_path)
    judge = make_judge(args.judge, model=args.llm_model, endpoint=args.llm_endpoint,
                       timeout=args.llm_timeout)
    return evaluation.evaluate(judge, cases, scope, judge_name=args.judge, meta=meta)




def cmd_eval(args: argparse.Namespace) -> int:
    """W2/W2c：在固定标注集上评测判定器（rule / llm），落盘 MD + JSON 报告。

    `--compare` 时用同一 Scope 依次跑冻结的 v1 与扩充的 v2，并落盘一张对比报告。
    不初始化数据库、不调用 Registry、不写线索、不发消息。
    """
    scope = _eval_scope(args)
    if args.compare:
        sets = (evaluation.DEFAULT_SET, evaluation.DEFAULT_SET_V2)
        try:
            payloads = [_eval_one(args, p, scope) for p in sets]
        except Exception as exc:  # 加载阶段任何异常都转成结构化错误，不抛 traceback
            print(Result.failure("EVAL_SET_INVALID", str(exc),
                                 evidence={"set_paths": [str(p) for p in sets]}).to_json())
            return 1
        written = evaluation.write_compare_report(payloads, root=args.report_dir)
        print(Result.success(
            {"compare": True, "judge": args.judge, "sets": written.data["sets"],
             "md_path": written.data["md_path"], "json_path": written.data["json_path"]},
            evidence={"source": "eval.compare", "set_paths": [str(p) for p in sets]}).to_json())
        return 0
    try:
        payload = _eval_one(args, args.set, scope)
    except Exception as exc:  # 加载阶段任何异常都转成结构化错误，不抛 traceback
        print(Result.failure("EVAL_SET_INVALID", str(exc),
                             evidence={"set": str(args.set or evaluation.DEFAULT_SET)}).to_json())
        return 1
    written = evaluation.write_eval_report(payload, root=args.report_dir)
    m = payload["metrics"]
    data: dict[str, Any] = {
        "set_id": payload["set_id"], "judge": payload["judge"],
        "metrics": m, "mismatches": len(payload["mismatches"]),
        "evidence_integrity": payload["evidence_integrity"]["passed"],
        "md_path": written.data["md_path"], "json_path": written.data["json_path"],
    }
    if "judge_stats" in payload:
        data["judge_stats"] = payload["judge_stats"]
    print(Result.success(
        data,
        evidence={"source": "eval.judge", "set_path": payload["set_path"]}).to_json())
    return 0



