"""CLI 入口（P0–P3）。

python -m src.main init-db
python -m src.main tools
python -m src.main call <tool> --params '<json>'
python -m src.main route "<任务描述>"
python -m src.main discover --strategy AB
python -m src.main contact --target-id ops@example.com
python -m src.main cron status
python -m src.main daily --date 2026-12-28
python -m src.main weekly --week 2027-W01   # 第 2 步：周报（评分中位数/A 档转化率/回复率/首次联络时长）
python -m src.main followup list
python -m src.main eval --judge rule          # 规则判定基线
python -m src.main eval --judge llm           # W2b：本地 Ollama 判定（失败降级到规则并上报）
python -m src.main eval --judge cloud         # 0.6.0：云端模型判定（读设置页配置，失败同样降级）
python -m src.main model settings             # 0.6.0：只读查看云端模型脱敏配置
python -m src.main model test                 # 0.6.0：发起一次真实云端连通性探测
python -m src.main eval --compare --judge llm # W2c：v1(冻结) + v2(40 条/留出集) 双集对比
python -m src.main draft generate --lead-id 1  # W4：生成待审草稿
python -m src.main draft review --draft-id <id> --state approved --operator alice
python -m src.main draft preview --draft-id <id>  # W4：停在授权闸门，不发送
python -m src.main reply poll --inbox-file <json> # W6：收件箱回执轮询（真实回执驱动）
python -m src.main reply poll --inbox imap      # 第 3 步：只读 IMAP 轮询（凭据只读环境变量）
python -m src.main contact advance --request-id <id> --state user_confirmed --operator alice --confirm
python -m src.main conversion record --lead-id 1 --outcome won --operator alice
python -m src.main conversion feedback           # W6：转化回流校准报告与候选样本
python -m src.main health --fail-on error        # 只读一致性巡检（CI 门禁：异常即退出 1）
python -m src.main prune --keep-days 30 --dry-run # 第 1 步：保留期清理（默认 dry-run，--apply 实删）
python -m src.main forget --lead-id 1 --confirm   # 第 1 步：数据主体删除（需 admin）
python -m src.main selftest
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
from src.llm_judge import FallbackJudge, LLMJudge
from src.registry import Registry, build_registry
from src.replies import FakeInboxAdapter, FileInboxAdapter
from src.result import Result
from src.scheduler import Scheduler
from src.workflows import lead_hunting as hunting
from src.workflows.interaction import Interaction
from src.workflows.platform_write import PlatformWrite
from src.workflows.reply_conversion import ConversionWorkflow, ReplyWorkflow
from src.workflows.review import DraftWorkflow
from src.workflows.verification import Verification

DEFAULT_DB = Path(__file__).resolve().parent.parent / "data" / "lead.db"
PROJECT_ROOT = Path(__file__).resolve().parent.parent

SAMPLE_CREATOR: dict[str, Any] = {
    "platform": "fake",
    "creator_id": "10001",
    "homepage_url": "https://fake.example.com/u/10001",
    "strategy": "A",
    "nickname": "设计工作室阿岚",
    "qualified": 1,
    "evidence": "品牌视觉设计，接中小企业单",
    "source_url": "https://fake.example.com/p/7001",
    "source_id": "p-7001",
    "notes": "定位与需求匹配；缺项为预算区间",
}


def make_read_adapter(name: str | None = None, *, fail_with: str | None = None,
                      rss_feeds: list[str] | None = None,
                      rss_file: str | Path | None = None,
                      rss_timeout: float = 8.0) -> Any:
    """W1：按名称装配读适配器；缺省 fake，保持 171 项验收基线不变。

    未显式传 name 时读环境变量 READ_ADAPTER（CLI --read-adapter 会写入本进程环境），
    使所有已有 build/build_stack 调用点无需改动即可切换真实来源。
    """
    name = name or os.environ.get("READ_ADAPTER", "fake")
    if name == "rss":
        feeds = rss_feeds or [u for u in os.environ.get("RSS_FEEDS", "").split(",") if u]
        if not feeds and os.environ.get("RSS_FEED"):
            feeds = [os.environ["RSS_FEED"]]
        return RssReadAdapter(
            feeds=feeds or None,
            feed_file=rss_file or os.environ.get("RSS_FILE"),
            timeout=float(os.environ.get("RSS_TIMEOUT", rss_timeout)),
            fail_with=fail_with,
        )
    return FakeReadAdapter(fail_with=fail_with)


def make_judge(name: str | None = None, *, model: str | None = None,
               endpoint: str | None = None, timeout: float | None = None) -> Any:
    """W2b：按名称装配判定器。

    缺省 rule（验收基线不变）；llm 走本地 Ollama，外面包一层 FallbackJudge：
    模型超时 / 不可达 / 输出不合规时降级到规则判定，并显式记录降级次数与错误分类。
    """
    name = (name or os.environ.get("LEAD_JUDGE", "rule")).strip().lower()
    if name == "cloud":
        # 0.6.0：云端模型（DeepSeek / 硅基流动 / 自定义）挂到同一套 LLMJudge +
        # FallbackJudge，降级与错误分类口径与本地 Ollama 完全一致。
        from src import model_settings
        from src.adapters.cloud_llm import from_config
        conf = model_settings.client_config(model_settings.load_settings(PROJECT_ROOT))
        if model is not None:
            conf["model"] = model
        if timeout is not None:
            conf["timeout"] = float(timeout)
        client = from_config(conf)
        primary = LLMJudge(client)
        return FallbackJudge(primary, label=primary.label, model=client.model,
                             prompt_version=primary.prompt_version)
    if name == "llm":
        base = ollama_from_env()
        client = OllamaClient(
            model=model or base.model,
            endpoint=endpoint or base.endpoint,
            timeout=float(timeout) if timeout is not None else base.timeout,
        )
        primary = LLMJudge(client)
        return FallbackJudge(primary, label=primary.label, model=client.model,
                             prompt_version=primary.prompt_version)
    if name != "rule":
        raise ValueError(f"judge 只能是 rule / llm / cloud，收到 {name}")
    return hunting.RuleBasedJudge()


def make_draft_generator(*, model: str | None = None, endpoint: str | None = None,
                         timeout: float | None = None) -> DraftGenerator:
    """W4：装配草稿生成器（与判定器共用同一套本地 Ollama 客户端参数）。

    只在显式调用 `draft.generate` 时才真正发请求；装配期不触网、不冷加载模型。
    """
    base = ollama_from_env()
    client = OllamaClient(
        model=model or base.model,
        endpoint=endpoint or base.endpoint,
        timeout=float(timeout) if timeout is not None else base.timeout,
    )
    return DraftGenerator(client)


def make_inbox_adapter(name: str | None = None, *, file: str | Path | None = None,
                       fail_with: str | None = None,
                       senders: Any = None) -> Any:
    """W6 / 第 3 步：装配收件箱读取适配器（只读，不发送、不自动回复）。

    - fake（缺省）：验收基线，不触网；
    - file：读外部导出的本地 JSON 收件箱快照（离线可复现）；
    - imap：只读 IMAP（`src/adapters/imap_inbox.py`），凭据只读环境变量；
      `senders` 为已知联络目标集合（缺省不过滤，生产入口由 DAO 传入）。
    """
    resolved = (name or os.environ.get("INBOX_ADAPTER", "")).strip().lower()
    path = file or os.environ.get("INBOX_FILE")
    if resolved == "imap":
        return ImapInboxAdapter(fail_with=fail_with, senders=senders)
    if resolved == "file" or (not resolved and path):
        if resolved == "file" and not path:
            raise ValueError("inbox 适配器为 file 时必须给 --inbox-file 或 INBOX_FILE")
        return FileInboxAdapter(path, fail_with=fail_with)
    return FakeInboxAdapter(fail_with=fail_with)


def build_stack(db_path: str | Path, fail_with: str | None = None,
                report_root: str | Path | None = None, *,
                read_adapter: Any = None,
                channel_outcome: str = "accepted",
                log_root: str | Path | None = None,
                verify_adapter: str = "fake",
                verify_installed: bool = False,
                verify_outcome: str = "ok",
                platform_adapter: str = "fake",
                platform_outcome: str = "accepted",
                platform_missing: str | None = None,
                judge: Any = None,
                draft_generator: Any = None,
                inbox_adapter: Any = None,
                auth_mode: str | None = None,
                auth_token: str | None = None) -> tuple[DAO, Registry, Scheduler]:
    """共用同一实例装配：注册表中的 schedule.* 与 CLI 调度器指向同一个 Scheduler；
    verify.* 与 CLI 核验工作流指向同一个 Verification；L2 门面同时挂到
    Interaction.channels 的 dm/comment 与 platform.* 工具；judge 传给调度器的线索发现；
    W6 的 reply.* 与 conversion.* 共用同一 DAO / 收件箱适配器 / 报告目录。

    B 档：`auth_mode` 缺省读 LEAD_AUTH（off / strict），`auth_token` 缺省读
    LEAD_AUTH_TOKEN；令牌解析失败不抛异常，而是记到 `reg.auth_error`，
    让写动作显式返回 AUTH_EXPIRED 而不是「参数错误」。
    """
    dao = DAO(db_path)
    dao.init_db()
    if platform_adapter == "relay":
        padapter: Any = RelayPlatformAdapter(
            receipt_root=log_root,
            raw_root=(Path(log_root) / "platform" / "raw") if log_root else None)
    else:
        padapter = FakePlatformAdapter(
            outcome=platform_outcome, missing=platform_missing,
            receipt_root=log_root)
    platform_write = PlatformWrite(dao, padapter, log_root=log_root)
    interaction = Interaction(
        dao, {"email": EmailChannel(receipt_root=log_root, outcome=channel_outcome),
              "dm": platform_write, "comment": platform_write},
        log_root=log_root,
    )
    scheduler = Scheduler(dao, report_root=report_root, log_root=log_root, judge=judge)
    if verify_adapter == "cli":
        vadapter = TycCliAdapter(raw_root=(Path(log_root) / "verification" / "raw")
                                 if log_root else None)
    else:
        vadapter = FakeVerificationAdapter(installed=verify_installed, outcome=verify_outcome)
    verification = Verification(dao, vadapter, log_root=log_root)
    adapter = read_adapter or make_read_adapter(fail_with=fail_with)
    draft_workflow = DraftWorkflow(dao, draft_generator)
    reply_workflow = ReplyWorkflow(dao, inbox_adapter)
    conversion_workflow = ConversionWorkflow(dao, report_root=report_root)
    auth_store = auth_module.AuthStore(
        dao.db_path, strict=(auth_mode or auth_module.mode_from_env()) == "strict")
    reg = build_registry(dao, adapter,
                         report_root=report_root, interaction=interaction,
                         scheduler=scheduler, verification=verification,
                         platform_write=platform_write,
                         draft_workflow=draft_workflow,
                         reply_workflow=reply_workflow,
                         conversion_workflow=conversion_workflow, auth=auth_store)
    token = (auth_token if auth_token is not None
             else auth_module.token_from_env()).strip()
    if token and auth_store is not None:
        try:
            reg.actor = auth_store.resolve(token)
        except auth_module.AuthError as exc:
            # 令牌失效不抛栈：让写动作显式返回 AUTH_EXPIRED，读动作也一并被拦
            reg.auth_error = f"{exc.code}: {exc.message}"
    scheduler.reg = reg
    return dao, reg, scheduler


def build(db_path: str | Path, fail_with: str | None = None,
          report_root: str | Path | None = None, *,
          read_adapter: Any = None,
          channel_outcome: str = "accepted",
          log_root: str | Path | None = None,
          verify_adapter: str = "fake",
          verify_installed: bool = False,
          verify_outcome: str = "ok",
          platform_adapter: str = "fake",
          platform_outcome: str = "accepted",
          platform_missing: str | None = None,
          judge: Any = None,
          draft_generator: Any = None,
          inbox_adapter: Any = None,
          auth_mode: str | None = None,
          auth_token: str | None = None) -> tuple[DAO, Registry]:
    dao, reg, _ = build_stack(db_path, fail_with, report_root,
                              read_adapter=read_adapter,
                              channel_outcome=channel_outcome, log_root=log_root,
                              verify_adapter=verify_adapter,
                              verify_installed=verify_installed,
                              verify_outcome=verify_outcome,
                              platform_adapter=platform_adapter,
                              platform_outcome=platform_outcome,
                              platform_missing=platform_missing,
                              judge=judge, draft_generator=draft_generator,
                              inbox_adapter=inbox_adapter,
                              auth_mode=auth_mode, auth_token=auth_token)
    return dao, reg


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


def cmd_auth(args: argparse.Namespace) -> int:
    """B 档：账号 / 会话 / 审计的唯一管理入口（不触碰业务表、不发任何网络请求）。

    口令来源优先级：`--password` > `LEAD_AUTH_PASSWORD` > 随机生成。
    随机生成与重置的口令**只在本次输出里回显一次**；已有口令与令牌原文都不落盘、
    不进日志，审计里也只记账号名与动作。
    """
    DAO(args.db).init_db()
    store = auth_module.AuthStore(args.db)
    action = args.auth_action
    plain = args.password or os.environ.get("LEAD_AUTH_PASSWORD") or None

    def emit(payload: dict, lines: list[str]) -> int:
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print("\n".join(lines))
        return 0 if payload.get("ok") else 1

    def fail(code: str, message: str) -> int:
        return emit({"ok": False, "error": {"code": code, "message": message}},
                    [f"失败：{message}（{code}）"])

    try:
        if action in ("init", "add"):
            account, shown = store.create(args.name, args.role, password=plain,
                                          display_name=args.display_name or "")
            store.audit(f"auth.{action}", operator=account.name, role=account.role,
                        target=f"name={account.name}",
                        detail={"role": account.role})
            return emit(
                {"ok": True, "operator": account.to_dict(), "password": shown,
                 "shown_once": True},
                [f"已创建账号 {account.name}（{account.role}）",
                 f"  一次性口令：{shown}",
                 "  请立刻转交并让本人用 auth passwd 改掉；此口令不会再显示"])
        if action == "list":
            items = store.list_operators()
            lines = [f"共 {len(items)} 个账号"] + [
                f"  {i['name']:<16} {i['role']:<9} {i['status']:<9} "
                f"最近登录 {i['last_seen_at'] or '从未'}" for i in items]
            return emit({"ok": True, "count": len(items), "operators": items}, lines)
        if action == "passwd":
            account, shown = store.set_password(args.name, plain)
            store.audit("auth.passwd", operator=account.name, role=account.role,
                        target=f"name={account.name}")
            return emit(
                {"ok": True, "operator": account.to_dict(), "password": shown,
                 "shown_once": True, "sessions_revoked": True},
                [f"已重置 {account.name} 的口令（该账号所有会话已吊销）",
                 f"  新口令：{shown}", "  只会显示这一次"])
        if action in ("disable", "enable"):
            status = "disabled" if action == "disable" else "active"
            account = store.set_status(args.name, status)
            store.audit(f"auth.{action}", operator=account.name, role=account.role,
                        target=f"name={account.name}")
            return emit({"ok": True, "operator": account.to_dict()},
                        [f"{account.name} 已{'停用' if status == 'disabled' else '启用'}"])
        if action == "login":
            account = store.authenticate(args.name, plain or "")
            token, expires = store.issue_token(account.name, hours=args.hours,
                                               note="cli login")
            store.audit("auth.login", operator=account.name, role=account.role,
                        target=f"name={account.name}", detail={"via": "password"})
            return emit(
                {"ok": True, "token": token, "expires_at": expires,
                 "operator": account.to_dict(), "shown_once": True},
                [f"登录成功：{account.name}（{account.role}），{expires} 过期",
                 f"  会话令牌：{token}",
                 "  用法：set LEAD_AUTH_TOKEN=<令牌>，或 --auth-token <令牌>",
                 "  令牌等价于本人身份，勿贴到聊天/工单/日志"])
        if action == "logout":
            token = (args.token or auth_module.token_from_env()).strip()
            if not token:
                return fail(errors.AUTH_MISSING, "需要 --token 或 LEAD_AUTH_TOKEN")
            revoked = store.revoke(token)
            return emit({"ok": True, "revoked": revoked},
                        ["会话已吊销" if revoked else "该令牌不存在或已失效"])
        if action == "whoami":
            token = (args.token or auth_module.token_from_env()).strip()
            if not token:
                return fail(errors.AUTH_MISSING, "需要 --token 或 LEAD_AUTH_TOKEN")
            account = store.resolve(token)
            return emit({"ok": True, "operator": account.to_dict(),
                         "auth_mode": auth_module.mode_from_env()},
                        [f"{account.name}（{account.role}·{account.status}）"
                         f" 口令鉴权模式 {auth_module.mode_from_env()}"])
        if action == "audit":
            items = store.list_audit(limit=args.limit, operator=args.operator,
                                     action=args.action, outcome=args.outcome)
            lines = [f"共 {len(items)} 条审计（倒序）"] + [
                f"  {i['at']} {i['operator'] or '-':<12} {i['role'] or '-':<9} "
                f"{i['action']:<22} {i['outcome']:<7} {i['target']}"
                f"{'' if not i['error_code'] else '  ' + i['error_code']}"
                for i in items]
            return emit({"ok": True, "count": len(items), "items": items}, lines)
        return fail(errors.INVALID_PARAMS, f"未知 auth 子命令：{action}")
    except auth_module.AuthError as exc:
        if action == "login":
            store.audit("auth.login", operator=args.name or "", target=f"name={args.name}",
                        outcome="denied", code=exc.code,
                        detail={"reason": exc.message[:120]})
        return fail(exc.code, exc.message)


def cmd_notify(args: argparse.Namespace) -> int:
    """把当前巡检待办推到邮件 / IM；默认 dry-run，只打印不发送。

    这是**唯一**会出网的命令，且只在显式调用或 `NOTIFY_CHANNEL` 配置后生效；
    面板不暴露它（面板仍保持零外部请求）。
    """
    from src import notifications

    settings = notify.from_env()
    if args.channel:
        settings = replace(settings, channel=args.channel)
    elif settings.channel == "none":
        settings = replace(settings, channel="dry-run")   # 手动执行时不静默
    problem = notify.validate(settings)
    if problem:
        print(json.dumps({"ok": False, "error": problem}, ensure_ascii=False))
        return 2

    log_root = Path(args.log_root) if args.log_root else PROJECT_ROOT / "logs"

    if args.flush:
        preview = settings.channel == "dry-run"
        result = notify.flush_queue(settings, log_root, at=datetime.now(), limit=None,
                                    apply=not preview, stop_on_failure=True)
        ok = result["failed"] == 0
        if args.json:
            print(json.dumps({"ok": ok, **result}, ensure_ascii=False, indent=2))
        elif not result["results"]:
            print("队列为空，无需重投。")
        else:
            print(f"重投{'预览' if preview else ''}：成功 {result['delivered']} · "
                  f"失败 {result['failed']} · 过期 {result['expired']} · "
                  f"剩余 {result['remaining']}")
            for row in result["results"]:
                line = f"  - [{row['status']}] {row['subject']}"
                if row.get("error"):
                    line += f" · {row['error']}"
                print(line)
            if preview:
                print("（dry-run 预览，未改动队列；用 --channel webhook|email 真正重投）")
        return 0 if ok else 1

    inbox = notifications.load_open(log_root)
    summary = {
        "opened": 0,
        "updated": len(inbox["items"]),
        "resolved": len(inbox.get("resolved") or []),
        "items": inbox["items"],
        "report": (inbox["items"][0].get("report") if inbox["items"] else None),
        "weekly": metrics.latest_weekly(args.reports_dir),
    }
    at = datetime.now()
    subject, text = notify.compose(summary, at=at)
    entry = notify.dispatch(settings, subject, text, log_root=log_root, at=at,
                            meta={"opened": 0, "updated": summary["updated"],
                                  "resolved": summary["resolved"],
                                  "open": len(inbox["items"]),
                                  "run_id": inbox.get("run_id")})
    ok = entry["status"] in ("ok", "dry-run")
    if args.json:
        print(json.dumps({"ok": ok, "entry": entry, "subject": subject, "text": text},
                         ensure_ascii=False, indent=2))
    else:
        print(subject)
        print()
        print(text)
        print()
        print(f"投递：{entry['channel']} · {entry['status']} · {entry['latency_ms']}ms"
              + (f" · {entry['error']}" if entry.get("error") else ""))
    return 0 if ok else 1


def cmd_followup(args: argparse.Namespace) -> int:
    """P3：跟进表工具入口（登记 / 查询 / 显式结案）。"""
    _, reg = build(args.db)
    if args.action == "add":
        result = reg.call("followup.add", {
            "target_id": args.target_id, "due_at": args.due_at, "reason": args.reason,
            **({"request_id": args.request_id} if args.request_id else {}),
        })
    elif args.action == "list":
        params: dict[str, Any] = {}
        if args.state is not None:
            params["state"] = args.state
        if args.due_before is not None:
            params["due_before"] = args.due_before
        result = reg.call("followup.list", params)
    else:  # resolve
        result = reg.call("followup.resolve", {"id": args.id, "state": args.state})
    print(result.to_json())
    return 0 if result.ok else 1


def cmd_verify(args: argparse.Namespace) -> int:
    """#9 企业核验：quote → install → login → query → status。"""
    _, reg = build(args.db, log_root=args.log_dir, verify_adapter=args.adapter,
                   verify_installed=args.verify_installed,
                   verify_outcome=args.verify_outcome)
    if args.action == "quote":
        result = reg.call("verify.quote", {})
    elif args.action == "install":
        result = reg.call("verify.install", {"user_confirmed": args.confirm})
    elif args.action == "login":
        result = reg.call("verify.login", {"resume": args.resume})
    elif args.action == "query":
        result = reg.call("verify.query", {
            "company": args.company, "dimension": args.dimension, "head": args.head,
        })
    else:  # status
        result = reg.call("verify.status", {})
    print(result.to_json())
    return 0 if result.ok else 1


def cmd_platform(args: argparse.Namespace) -> int:
    """L2：能力矩阵 / 会话引用状态 / 用户确认后登记会话与签名材料引用。"""
    _, reg = build(args.db, log_root=args.log_dir, platform_adapter=args.adapter,
                   platform_outcome=args.outcome, platform_missing=args.missing)
    if args.action == "capabilities":
        result = reg.call("platform.capabilities", {})
    elif args.action == "status":
        result = reg.call("platform.status", {})
    else:  # prepare
        # 缺省的可选引用不传 None，避免参数校验掩盖未确认闸门
        params: dict[str, Any] = {
            "platform": args.platform, "channel": args.channel,
            "session_ref": args.session_ref, "user_confirmed": args.confirm,
        }
        for key in ("signing_ref", "ticket_guard_ref", "ofb_key_ref"):
            if getattr(args, key) is not None:
                params[key] = getattr(args, key)
        result = reg.call("platform.prepare", params)
    print(result.to_json())
    return 0 if result.ok else 1


def cmd_model(args: argparse.Namespace) -> int:
    """0.6.0：云端模型设置查看与连通性探测（唯一出网动作是 `model test`）。

    配置的写入统一走面板设置页（角色 + 审计）；CLI 只读查看与探测，避免第二套
    写入口。密钥可由环境变量提供，故 CI / 无面板场景也能 `model test`。
    """
    from src import model_settings
    from src.adapters.cloud_llm import from_config, test_connection
    cfg = model_settings.load_settings(args.root or PROJECT_ROOT)
    if args.model_action == "settings":
        print(json.dumps({"ok": True, "settings": model_settings.public_view(cfg),
                          "providers": model_settings.provider_list()},
                         ensure_ascii=False, indent=2))
        return 0
    ready, reason = model_settings.ready(cfg)
    if not ready:
        print(json.dumps({"ok": False, "error": reason,
                          "settings": model_settings.public_view(cfg)},
                         ensure_ascii=False, indent=2))
        return 1
    conf = model_settings.client_config(cfg)
    conf["timeout"] = min(conf["timeout"], float(args.timeout) if args.timeout else 30.0)
    result = test_connection(from_config(conf))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1


def cmd_selftest(args: argparse.Namespace) -> int:
    """P0 + P1 + P2 + P3 验收清单（实现见 `src/selftest.py::run`）。"""
    from src import selftest
    return selftest.run(args)


def _add_ollama_args(p: argparse.ArgumentParser) -> None:
    """W2b / W4：共用本地 Ollama 客户端参数（判定器与草稿生成器同源）。"""
    p.add_argument("--llm-model", default=None,
                   help="模型名（缺省 LEAD_LLM_MODEL 或 qwen3.5:4b）")
    p.add_argument("--llm-endpoint", default=None,
                   help="Ollama 地址（缺省 LEAD_LLM_ENDPOINT 或 http://127.0.0.1:11434）；"
                        "--judge cloud 时端点取自设置页，此参数不生效")
    p.add_argument("--llm-timeout", type=float, default=None,
                   help="单次模型调用超时秒数（缺省 LEAD_LLM_TIMEOUT 或 60）")


def _add_llm_args(p: argparse.ArgumentParser) -> None:
    """W2b：discover / eval / cron 共用的判定器与本地模型参数。"""
    _add_ollama_args(p)
    p.add_argument("--judge", default=os.environ.get("LEAD_JUDGE", "rule"),
                   choices=["rule", "llm", "cloud"],
                   help="判定器：rule 规则基线；llm 本地 Ollama；cloud 云端模型"
                        "（读设置页配置，失败降级到规则并显式上报）")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ai-lead-system", description="方案 A / P0–P3")
    parser.add_argument("--db", default=os.environ.get("LEAD_DB_PATH", str(DEFAULT_DB)),
                        help="SQLite 路径（默认 data/lead.db，可用 LEAD_DB_PATH 覆盖）")
    parser.add_argument("--read-adapter", default=os.environ.get("READ_ADAPTER", "fake"),
                        choices=["fake", "rss"],
                        help="读适配器：fake 为验收基线，rss 为 W1 真实公开订阅源")
    parser.add_argument("--rss-feed", action="append", default=None,
                        help="RSS/Atom 源 URL，可重复；缺省用内置公开源")
    parser.add_argument("--rss-file", default=os.environ.get("RSS_FILE"),
                        help="本地 RSS/Atom 快照文件，用于离线复现与抽检")
    parser.add_argument("--rss-timeout", type=float, default=8.0,
                        help="单次拉取超时秒数")
    parser.add_argument("--auth", default=os.environ.get("LEAD_AUTH", "off"),
                        choices=["off", "strict"],
                        help="账号鉴权模式：off（默认，只记审计）/ strict（写动作须登录账号）")
    parser.add_argument("--auth-token", default=os.environ.get("LEAD_AUTH_TOKEN"),
                        help="会话令牌；缺省读 LEAD_AUTH_TOKEN（命令行参数会出现在进程列表里）")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init-db", help="初始化 / 幂等升级 schema").set_defaults(func=cmd_init_db)
    sub.add_parser("tools", help="列出系统提示常驻的工具描述").set_defaults(func=cmd_tools)
    sub.add_parser("selftest", help="跑 P0 + P1 + P2 + P3 验收清单").set_defaults(func=cmd_selftest)

    p_call = sub.add_parser("call", help="按 name + params 调用工具（零路径拼接）")
    p_call.add_argument("name")
    p_call.add_argument("--params", default="{}")
    p_call.add_argument("--fail-with", default=None,
                        help="让假适配器注入指定错误码，如 RATE_LIMITED")
    p_call.set_defaults(func=cmd_call)

    p_route = sub.add_parser("route", help="演示薄路由与能力包按需加载")
    p_route.add_argument("task")
    p_route.set_defaults(func=cmd_route)

    p_discover = sub.add_parser("discover", help="P1：跑一轮线索发现并落盘报告")
    p_discover.add_argument("--strategy", default="A", choices=["A", "B", "AB"])
    p_discover.add_argument("--keyword", default="品牌设计")
    p_discover.add_argument("--post-url", default="https://fake.example.com/p/7001")
    p_discover.add_argument("--max-explore", type=int, default=10)
    p_discover.add_argument("--report-dir", default=None)
    p_discover.add_argument("--fail-with", default=None)
    p_discover.add_argument("--match-terms", default=None,
                            help="逗号分隔，覆盖判定器默认匹配词表（W1 真实语料）")
    p_discover.add_argument("--exclude-terms", default=None,
                            help="逗号分隔，覆盖判定器默认排除词表")
    _add_llm_args(p_discover)
    p_discover.set_defaults(func=cmd_discover)

    p_eval = sub.add_parser("eval", help="W2：在标注评测集上评测判定器并落盘报告")
    _add_llm_args(p_eval)
    p_eval.add_argument("--set", default=None, help="标注集 JSON 路径，缺省用内置 evals/lead_judge_v1.json")
    p_eval.add_argument("--compare", action="store_true",
                        help="W2c：同一 Scope 依次跑冻结的 v1 与扩充的 v2，落盘双集对比报告（忽略 --set）")
    p_eval.add_argument("--match-terms", default=None, help="覆盖 Scope.match_terms，逗号分隔")
    p_eval.add_argument("--exclude-terms", default=None, help="覆盖 Scope.exclude_terms，逗号分隔")
    p_eval.add_argument("--report-dir", default=None, help="评测报告目录，缺省 reports/eval/")
    p_eval.set_defaults(func=cmd_eval)

    p_contact = sub.add_parser("contact", help="端到端联络并留痕（L1 邮件 / L2 私信评论）")
    p_contact.add_argument("action", nargs="?", default="send",
                           choices=["send", "advance"],
                           help="send 为原联络链路；advance 为 W6 受控推进")
    p_contact.add_argument("--request-id", default=None,
                           help="advance 动作的请求编号")
    p_contact.add_argument("--reply-id", default=None,
                           help="advance 到 business_response 时须给已匹配的真实回复 ID")
    p_contact.add_argument("--state", default="user_confirmed",
                           choices=["business_response", "user_confirmed"],
                           help="advance 的目标状态")
    p_contact.add_argument("--operator", default=None,
                           help="advance 到 user_confirmed 的操作人（必填）")
    p_contact.add_argument("--note", default=None, help="advance 备注（单行，限 200 字）")
    p_contact.add_argument("--confirm", action="store_true",
                           help="显式用户确认（advance 到 user_confirmed 必填）")
    p_contact.add_argument("--target-id", default="ops@example.com")
    p_contact.add_argument("--account-id", default="me@example.com")
    p_contact.add_argument("--content", default="您好，看到您在找品牌视觉设计服务，想介绍我们的方案。")
    p_contact.add_argument("--log-dir", default=None)
    p_contact.add_argument("--outcome", default="accepted",
                           choices=["accepted", "unknown", "rejected", "captcha", "rate_limited"])
    p_contact.add_argument("--channel", default="email", choices=["email", "dm", "comment"])
    p_contact.add_argument("--platform", default="fake")
    p_contact.add_argument("--target-type", default="email",
                           choices=["creator", "comment", "conversation", "email"])
    p_contact.add_argument("--platform-adapter", default="fake", choices=["fake", "relay"])
    p_contact.add_argument("--platform-outcome", default="accepted",
                           choices=sorted(guard.PLATFORM_SEND_OUTCOMES))
    p_contact.add_argument("--platform-missing", default=None,
                           choices=["session", "signing", "ticket_guard", "ofb_key"])
    p_contact.add_argument("--draft-id", default=None,
                           help="W4：绑定已审核草稿，走审核闸门（缺省为手工内容旧路径）")
    p_contact.add_argument("--authorized-by", default=None,
                           help="W4：绑定草稿时的授权操作人")
    p_contact.set_defaults(func=cmd_contact)

    p_draft = sub.add_parser("draft", help="W4：生成待审草稿 / 审核 / 停在授权闸门的预览")
    p_draft.add_argument("action", choices=["generate", "list", "review", "preview"])
    p_draft.add_argument("--lead-id", type=int, default=None)
    p_draft.add_argument("--draft-id", default=None)
    p_draft.add_argument("--state", default=None, choices=["approved", "rejected"])
    p_draft.add_argument("--operator", default=None,
                         help="审核操作人 / 生成发起人；审核必填")
    p_draft.add_argument("--note", default=None, help="审核备注（单行，限 200 字）")
    p_draft.add_argument("--review-state", default=None,
                         choices=["pending", "approved", "rejected"],
                         help="list 动作按审核状态过滤")
    p_draft.add_argument("--topic", default=None, help="生成时的建议话题")
    p_draft.add_argument("--content", default=None,
                         help="preview 动作的正文；缺省取已审核草稿正文")
    p_draft.add_argument("--target-id", default=None,
                         help="preview 目标；缺省取草稿绑定线索的真实 creator_id")
    p_draft.add_argument("--account-id", default="me@example.com")
    p_draft.add_argument("--channel", default="email", choices=["email", "dm", "comment"])
    p_draft.add_argument("--platform", default=None,
                         help="preview 平台；缺省取草稿绑定线索的 platform")
    p_draft.add_argument("--target-type", default="creator",
                         choices=["creator", "comment", "conversation", "email"])
    p_draft.add_argument("--authorized", action="store_true",
                         help="显式授权；绑定草稿时须同时给 --authorized-by")
    p_draft.add_argument("--authorized-by", default=None)
    _add_ollama_args(p_draft)
    p_draft.set_defaults(func=cmd_draft)

    p_reply = sub.add_parser("reply", help="W6：收件箱回执轮询 / 回复检测记录")
    p_reply.add_argument("action", choices=["poll", "list"])
    p_reply.add_argument("--inbox", default=None, choices=["fake", "file", "imap"],
                         help="收件箱适配器：fake（缺省）/ file / imap（第 3 步只读 IMAP）")
    p_reply.add_argument("--inbox-file", default=None,
                         help="本地收件箱 JSON 快照（真实回执）；缺省用 fake 空收件箱")
    p_reply.add_argument("--limit", type=int, default=50)
    p_reply.add_argument("--operator", default=None, help="轮询操作人标签，缺省 reply.poll")
    p_reply.add_argument("--fail-with", default=None,
                         help="注入收件箱读取失败错误码（验收/演练用）")
    p_reply.add_argument("--request-id", default=None, help="list 按请求过滤")
    p_reply.add_argument("--match-status", default=None,
                         choices=["matched", "unmatched", "ambiguous"],
                         help="list 按匹配状态过滤")
    p_reply.add_argument("--intent", default=None,
                         choices=["positive", "neutral", "negative",
                                  "unsubscribe", "auto_reply", "unknown"],
                         help="list 按意图过滤")
    p_reply.set_defaults(func=cmd_reply)

    p_conversion = sub.add_parser("conversion", help="W6：成交/流失登记与回流校准报告")
    p_conversion.add_argument("action", choices=["record", "list", "feedback"])
    p_conversion.add_argument("--lead-id", type=int, default=None)
    p_conversion.add_argument("--request-id", default=None)
    p_conversion.add_argument("--reply-id", default=None)
    p_conversion.add_argument("--outcome", default=None,
                              choices=["opportunity", "won", "lost"])
    p_conversion.add_argument("--amount", type=float, default=None)
    p_conversion.add_argument("--currency", default=None)
    p_conversion.add_argument("--note", default=None)
    p_conversion.add_argument("--operator", default=None,
                              help="record 必填：登记操作人")
    p_conversion.add_argument("--evidence-ref", default=None)
    p_conversion.add_argument("--occurred-at", default=None)
    p_conversion.add_argument("--report-dir", default=None,
                              help="feedback 报告根目录，缺省 reports/")
    p_conversion.set_defaults(func=cmd_conversion)

    p_cron = sub.add_parser("cron", help="P3：两类 cron 任务的登记、触发与查看")
    p_cron.add_argument("action", choices=["register", "tick", "run", "status", "crontab"])
    p_cron.add_argument("--task-type", default="discover", choices=["discover", "follow_up"])
    p_cron.add_argument("--strategy", default=None, choices=["A", "B", "AB"])
    p_cron.add_argument("--keyword", default=None)
    p_cron.add_argument("--post-url", default=None)
    p_cron.add_argument("--limit", type=int, default=None)
    p_cron.add_argument("--cron", default=None)
    p_cron.add_argument("--confirm", action="store_true", help="用户确认：新增调度必填")
    p_cron.add_argument("--at", default=None, help="tick 模拟时间，如 '2026-12-28 09:00'")
    p_cron.add_argument("--id", type=int, default=None)
    p_cron.add_argument("--report-dir", default=None)
    p_cron.add_argument("--log-dir", default=None)
    p_cron.add_argument("--fail-with", default=None)
    _add_llm_args(p_cron)
    p_cron.set_defaults(func=cmd_cron)

    p_daily = sub.add_parser("daily", help="P3：生成运营日报（显式调用，不是调度任务）")
    p_daily.add_argument("--date", default=None, help="YYYY-MM-DD，缺省为当天")
    p_daily.add_argument("--report-dir", default=None)
    p_daily.set_defaults(func=cmd_daily)

    p_weekly = sub.add_parser("weekly", help="第 2 步：按 ISO 周聚合指标生成周报（显式调用，不是调度任务）")
    p_weekly.add_argument("--week", default=None,
                          help="YYYY-Www / YYYY-MM-DD / last，缺省为当前周")
    p_weekly.add_argument("--report-dir", default=None)
    p_weekly.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    p_weekly.set_defaults(func=cmd_weekly)

    p_health = sub.add_parser("health", help="只读一致性巡检；--fail-on error 可直接当门禁")
    p_health.add_argument("--fail-on", choices=["error", "warn", "none"], default="error",
                          help="哪一级算失败：error（默认）/ warn / none")
    p_health.add_argument("--json", action="store_true", help="输出机器可读 JSON（CI 用）")
    p_health.add_argument("--reports-dir", default=None, help="报告目录，缺省 reports/")
    p_health.add_argument("--now", default=None, help="覆盖当前时间（ISO，离线复现用）")
    p_health.set_defaults(func=cmd_health)

    p_notify = sub.add_parser("notify", help="把巡检待办推到邮件 / IM（唯一出网命令，默认 dry-run）")
    p_notify.add_argument("--channel", choices=notify.CHANNELS, default=None,
                          help="缺省取 NOTIFY_CHANNEL；未配置时按 dry-run 预览")
    p_notify.add_argument("--log-root", default=None, help="收件箱根目录，缺省 logs/")
    p_notify.add_argument("--reports-dir", default=None, help="报告根目录（摘要引用周报用），缺省 reports/")
    p_notify.add_argument("--flush", action="store_true",
                          help="全量重投发送队列（遇失败即停；dry-run 时只预览不改队列）")
    p_notify.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    p_notify.set_defaults(func=cmd_notify)

    p_prune = sub.add_parser(
        "prune", help="第 1 步：保留期清理（默认 dry-run，只删派生文件；不自动执行）")
    p_prune.add_argument("--keep-days", type=int, default=privacy.DEFAULT_KEEP_DAYS,
                         help=f"保留天数，缺省 {privacy.DEFAULT_KEEP_DAYS}")
    p_prune.add_argument("--dry-run", action="store_true",
                         help="只列计划不改任何文件（默认行为）")
    p_prune.add_argument("--apply", action="store_true",
                         help="真正删除超期派生文件并归档/清理审计行（写审计）")
    p_prune.add_argument("--reports", action="store_true", help="处理 reports/（未指定任何范围时默认全选）")
    p_prune.add_argument("--logs", action="store_true",
                         help="处理 logs/（跳过 notifications/open.json 与 logs/audit/）")
    p_prune.add_argument("--backups", action="store_true", help="处理 backups/ 旧备份目录")
    p_prune.add_argument("--audit", action="store_true",
                         help="audit_log 按月归档到 logs/audit/ 后再删库中行")
    p_prune.add_argument("--replies", action="store_true",
                         help="inbound_replies 超期行正文抹为 [已删除]（保留 body_hash）")
    p_prune.add_argument("--root", default=None, help="项目根目录，缺省自动定位")
    p_prune.add_argument("--operator", default=None, help="审计操作人，缺省 prune")
    p_prune.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    p_prune.set_defaults(func=cmd_prune)

    p_forget = sub.add_parser(
        "forget", help="第 1 步：数据主体删除（抹原文留锚点；需 --confirm 与 admin 权限）")
    p_forget.add_argument("--lead-id", type=int, required=True)
    p_forget.add_argument("--confirm", action="store_true", help="显式确认执行删除")
    p_forget.add_argument("--operator", default=None)
    p_forget.add_argument("--reason", default=None, help="单行原因，限 200 字")
    p_forget.set_defaults(func=cmd_forget)

    p_backup = sub.add_parser("backup", help="在线备份库（sha256 校验 + 保留策略）")
    p_backup.add_argument("--out", default="backups", help="备份根目录，缺省 backups/")
    p_backup.add_argument("--keep", type=int, default=backup.BACKUP_KEEP,
                          help=f"保留份数，缺省 {backup.BACKUP_KEEP}")
    p_backup.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    p_backup.set_defaults(func=cmd_backup)

    p_restore = sub.add_parser("restore", help="从备份恢复（校验 sha256，覆盖需 --force）")
    p_restore.add_argument("--from", dest="source", required=True, help="备份目录（含 manifest.json）")
    p_restore.add_argument("--force", action="store_true", help="目标已存在时显式覆盖")
    p_restore.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    p_restore.set_defaults(func=cmd_restore)

    p_auth = sub.add_parser("auth", help="B 档：账号 / 会话 / 审计（口令派生 + 角色 + 审计）")
    p_auth.add_argument("auth_action",
                        choices=["init", "add", "list", "passwd", "disable", "enable",
                                 "login", "logout", "whoami", "audit"])
    p_auth.add_argument("--name", default=None, help="账号名（2–40 位字母数字 . _ @ -）")
    p_auth.add_argument("--role", default="reviewer",
                        choices=list(auth_module.ROLES), help="角色，缺省 reviewer")
    p_auth.add_argument("--display-name", default=None)
    p_auth.add_argument("--password", default=None,
                        help="口令（≥8 位）；缺省用 LEAD_AUTH_PASSWORD，再缺省随机生成")
    p_auth.add_argument("--token", default=None,
                        help="会话令牌；缺省读 LEAD_AUTH_TOKEN")
    p_auth.add_argument("--hours", type=float, default=auth_module.SESSION_HOURS,
                        help=f"会话有效期小时数，缺省 {auth_module.SESSION_HOURS}")
    p_auth.add_argument("--limit", type=int, default=auth_module.AUDIT_KEEP_DEFAULT,
                        help="audit 返回条数，缺省 50")
    p_auth.add_argument("--operator", default=None, help="audit 按账号过滤")
    p_auth.add_argument("--action", default=None, help="audit 按动作（工具名）过滤")
    p_auth.add_argument("--outcome", default=None,
                        choices=["ok", "failed", "denied"], help="audit 按结果过滤")
    p_auth.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    p_auth.set_defaults(func=cmd_auth)

    p_fup = sub.add_parser("followup", help="P3：跟进表登记 / 查询 / 结案")
    p_fup.add_argument("action", choices=["add", "list", "resolve"])
    p_fup.add_argument("--target-id", default=None)
    p_fup.add_argument("--due-at", default=None, help="'YYYY-MM-DD HH:MM' 或 'YYYY-MM-DD'")
    p_fup.add_argument("--reason", default=None)
    p_fup.add_argument("--request-id", default=None)
    p_fup.add_argument("--state", default=None, choices=["pending", "done", "cancelled"])
    p_fup.add_argument("--due-before", default=None)
    p_fup.add_argument("--id", type=int, default=None)
    p_fup.set_defaults(func=cmd_followup)

    p_verify = sub.add_parser("verify", help="#9 企业核验：额度展示 / 安装同意 / 登录 / 查询")
    p_verify.add_argument("action", choices=["quote", "install", "login", "query", "status"])
    p_verify.add_argument("--company", default=None, help="已确认企业全称或统一社会信用代码")
    p_verify.add_argument("--dimension", default="registration", choices=["registration", "risk"])
    p_verify.add_argument("--head", type=int, default=80)
    p_verify.add_argument("--confirm", action="store_true", help="用户明确同意安装")
    p_verify.add_argument("--resume", action="store_true", help="网页授权后执行 tyc login --resume")
    p_verify.add_argument("--adapter", default="fake", choices=["fake", "cli"],
                          help="默认 fake 零外部动作；cli 显式启用真实 tyc-cli")
    p_verify.add_argument("--verify-installed", action="store_true",
                          help="让 fake 适配器模拟本机已安装 tyc（跳过额度与安装问询）")
    p_verify.add_argument("--verify-outcome", default="ok",
                          choices=["ok", "login_required", "no_permission",
                                   "quota_exhausted", "no_data"])
    p_verify.add_argument("--log-dir", default=None)
    p_verify.set_defaults(func=cmd_verify)

    p_platform = sub.add_parser("platform", help="L2：能力矩阵 / 会话引用 / 闸门登记")
    p_platform.add_argument("action", choices=["capabilities", "status", "prepare"])
    p_platform.add_argument("--platform", default="douyin")
    p_platform.add_argument("--channel", default="dm", choices=["dm", "comment"])
    p_platform.add_argument("--session-ref", default=None, help="登录会话引用名，不是会话内容")
    p_platform.add_argument("--signing-ref", default=None, help="Relay 签名材料引用名")
    p_platform.add_argument("--ticket-guard-ref", default=None)
    p_platform.add_argument("--ofb-key-ref", default=None, help="中转凭证引用名，不填值")
    p_platform.add_argument("--confirm", action="store_true", help="用户明确确认登记")
    p_platform.add_argument("--adapter", default="fake", choices=["fake", "relay"])
    p_platform.add_argument("--outcome", default="accepted",
                            choices=sorted(guard.PLATFORM_SEND_OUTCOMES))
    p_platform.add_argument("--missing", default=None,
                            choices=["session", "signing", "ticket_guard", "ofb_key"])
    p_platform.add_argument("--log-dir", default=None)
    p_platform.set_defaults(func=cmd_platform)

    p_model = sub.add_parser("model", help="0.6.0：云端模型设置查看与连通性探测")
    p_model.add_argument("model_action", choices=["settings", "test"],
                         help="settings 只读查看；test 发起一次真实云端 JSON 往返")
    p_model.add_argument("--root", default=None, help="配置根目录，缺省项目根")
    p_model.add_argument("--timeout", type=float, default=None,
                         help="探测超时上限秒数（缺省 30，不超过配置里的超时）")
    p_model.set_defaults(func=cmd_model)

    args = parser.parse_args(argv)
    # 全局开关写入本进程环境，使所有既有 build/build_stack 调用点无需改动即可切换
    os.environ["READ_ADAPTER"] = args.read_adapter
    os.environ["RSS_FEEDS"] = ",".join(args.rss_feed or [])
    os.environ["RSS_FILE"] = args.rss_file or ""
    os.environ["RSS_TIMEOUT"] = str(args.rss_timeout)
    os.environ["LEAD_AUTH"] = args.auth
    if args.auth_token:
        os.environ["LEAD_AUTH_TOKEN"] = args.auth_token
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
