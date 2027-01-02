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
from src.inbox import FakeInboxAdapter, FileInboxAdapter
from src.result import Result
from src.scheduler import Scheduler
from src.workflows import lead_hunting as hunting
from src.workflows.interaction import Interaction
from src.workflows.platform_write import PlatformWrite
from src.workflows.reply_flow import ConversionWorkflow, ReplyWorkflow
from src.workflows.review import DraftWorkflow
from src.workflows.verification import Verification

# ---- 门面重导出（工程化收尾：实现已按域拆到 src/commands/）-------------------
# 外部（测试 / demo/server.py）从 src.main 导入 build / build_stack / make_* /
# SAMPLE_CREATOR / main；这里原样转出，导入路径零改动。
from src.commands._stack import (  # noqa: F401
    DEFAULT_DB, PROJECT_ROOT, SAMPLE_CREATOR, build, build_stack,
    make_draft_generator, make_inbox_adapter, make_judge, make_read_adapter,
)
from src.commands import (  # noqa: F401
    cmd_auth, cmd_backup, cmd_call, cmd_contact, cmd_conversion, cmd_cron,
    cmd_daily, cmd_discover, cmd_draft, cmd_eval, cmd_forget, cmd_followup,
    cmd_health, cmd_init_db, cmd_model, cmd_notify, cmd_platform, cmd_prune,
    cmd_reply, cmd_restore, cmd_route, cmd_selftest, cmd_tools, cmd_verify,
    cmd_weekly,
)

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
    parser.add_argument("--rss-proxy", default=os.environ.get("RSS_PROXY"),
                        help="RSS 拉取使用的 HTTP 代理（如 http://127.0.0.1:7897）；"
                             "缺省沿用系统代理环境变量，也可用 RSS_PROXY 设置")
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
    if args.rss_proxy:
        os.environ["RSS_PROXY"] = args.rss_proxy
    os.environ["LEAD_AUTH"] = args.auth
    if args.auth_token:
        os.environ["LEAD_AUTH_TOKEN"] = args.auth_token
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
