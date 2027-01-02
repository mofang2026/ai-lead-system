"""运营与账号：auth（账号管理）/ notify / followup / verify / platform / model / selftest。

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



