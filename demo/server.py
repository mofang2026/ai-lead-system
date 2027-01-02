"""本地演示面板服务（一键启动入口）。

只读展示工程的真实运行态，并把一组白名单 CLI 命令暴露给浏览器点击调用。

W5：面板从只读扩到「审核台」。新增的写动作仍**统一走**
``python -m src.main call <tool> --params <json>`` → 注册表参数校验 → 工作流 →
DAO → guard，面板自身不写库、不直接改状态；`contact.confirm`（提交/发送）不在白名单。
不做常驻守护、不自动安装 crontab、不发起任何外部平台请求。

第 4 步：登录失败计数落 `audit_log`（重启不归零、多进程共享）→ 429 `AUTH_THROTTLED`；
`/api/snapshot` 按 `limit`/`cursor` 服务端分页并带 `page` 与 `aggregates`（全量计数）；
草稿 / 回复列表只给摘要 `excerpt`，正文按需 `GET /api/draft/<id>` / `/api/reply/<id>`
（默认脱敏，`?raw=1` 仅 admin 并写 `privacy.view_raw` 审计）。

双击 start-demo.bat / 运行 start-demo.sh，或：
    python demo/server.py                 # 默认 127.0.0.1:8765，自动打开浏览器
    python demo/server.py --port 9000 --no-browser
    python demo/server.py --reseed        # 重建演示库并跑完整链路后再启动
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import secrets
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

ROOT = Path(__file__).resolve().parent.parent
DEMO = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

DB = ROOT / "data" / "demo-run.db"
PANEL_ACCOUNT = "me@example.com"   # 与 main.py 的 --account-id 默认值一致
MAX_BATCH = 20                     # 单次批量审核上限；逐条过 guard
MAX_BODY = 16 * 1024
DEFAULT_PAGE_LIMIT = 100           # 第 4 步：快照集合字段默认每页条数
MAX_PAGE_LIMIT = 500               # 单次 ?limit= 上限
PAGED_FIELDS = ("leads", "priority", "lead_events", "drafts", "contactable",
                "replies", "contact_events", "conversions", "conversion_trace",
                "contact_requests", "follow_ups")
_UNITTEST_CACHE: dict[str, str | None] = {"value": None}

# ---- 面板安全边界（P0：CSRF + 最小鉴权）------------------------------
# 1. 令牌：进程启动即生成，注入 index.html 的 <meta>，前端所有 /api/* 请求回传
#    `X-Panel-Token`。跨站页面既拿不到令牌（同源策略），也无法在 <img>/简单请求里带
#    自定义头，因此即便被 CSRF 触发也会被 403 拦下。
# 2. Origin：浏览器发出 POST 时带 Origin，必须与 Host 完全一致（本机直连）。
# 3. Content-Type：写接口只收 application/json，直接拒绝跨站可发的 text/plain 简单请求。
# 4. Host：只接受 127.0.0.1 / localhost / ::1，阻断 DNS rebinding（恶意域名解析到本机）。
SECURITY: dict[str, str] = {"token": secrets.token_urlsafe(24)}
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
JSON_CTYPE = "application/json"

# ---- B 档：账号 / 角色 / 审计 ---------------------------------------
# `--auth auto`（默认）：库里存在启用账号就自动进严格模式，否则保持原样（演示/单人）。
# 严格模式下 /api/snapshot 与 /api/* 写动作都要求先登录，读也不再匿名，
# 子进程用 LEAD_AUTH_TOKEN 继承同一身份，注册表在进程内再做一次角色校验。
AUTH: dict[str, object] = {"mode": "off", "strict": False}
# 登录限速（第 4 步）：计数与阈值在 src/auth.py（LOGIN_WINDOW_MINUTES / LOGIN_MAX_FAILS），
# 事实来自 audit_log 的 auth.login / denied 行——重启不归零、多进程共享。
# 口径由这一处派生：启动横幅与快照 panel.version 共用，避免两处各写各的
# 工程化清单：与 pyproject.toml 的 version（0.6.1）对齐，不再用阶段名
PANEL_VERSION = "0.6.1 · 密钥来源策略"
# 云端模型设置：配置根目录可注入（测试换临时目录），明文密钥只在服务端进程内
SETTINGS_ROOT = ROOT
MODEL_TEST_TIMEOUT = 30.0          # 面板探测单次上限，避免长时间占住线程
SETTINGS_PATHS = ("/api/settings/model", "/api/settings/model/test")

CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; "
       "style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; "
       "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


def host_allowed(host_header: str | None) -> bool:
    """只接受回环地址（含端口）；域名解析到 127.0.0.1 的 rebinding 请求 Host 不是回环名。"""
    if not isinstance(host_header, str) or not host_header.strip():
        return False
    host = host_header.strip().lower()
    if host.startswith("["):                      # [::1]:8765
        name = host.split("]")[0].lstrip("[")
    elif host.count(":") == 1:                    # 127.0.0.1:8765
        name = host.split(":")[0]
    else:
        name = host
    return name in LOOPBACK_HOSTS


def token_ok(value: str | None) -> bool:
    return isinstance(value, str) and bool(value) and secrets.compare_digest(
        value, SECURITY["token"])


def auth_store():
    """面板侧的账号存储（只读会话校验 + 登录签发）；每次新建连接，避免跨线程共享。"""
    from src import auth as auth_module
    return auth_module.AuthStore(DB, strict=bool(AUTH["strict"]))


def detect_auth_mode(requested: str) -> str:
    """auto：有启用账号就 strict；没有就 off（演示库保持零门槛）。"""
    if requested in ("strict", "off"):
        return requested
    try:
        from src import auth as auth_module
        if not auth_module.audit_ready(auth_store()):
            return "off"
        return "strict" if auth_store().count_active() > 0 else "off"
    except Exception:
        return "off"


def _resolve_operator(token: str | None):
    """每个请求都回 auth_store 查一次：不缓存身份，停用 / 吊销 / 过期即时生效。

    曾用进程内字典缓存 `token -> Account`，结果 `auth disable` 或登出后旧令牌
    在重启或缓存淘汰前仍能读取快照与 whoami——鉴权状态不能靠缓存兜。
    """
    if not isinstance(token, str) or not token.strip():
        return None
    try:
        return auth_store().resolve(token.strip())
    except Exception:
        return None


def index_html() -> str:
    """把一次性令牌注入首页；页面脚本从 <meta> 读取，不落盘、不进日志。"""
    text = (DEMO / "index.html").read_text(encoding="utf-8")
    meta = f'<meta name="panel-token" content="{SECURITY["token"]}">'
    if "<head>" in text:
        return text.replace("<head>", "<head>\n" + meta, 1)
    return meta + text


def _active_date() -> str:
    """面板展示最近一份有报告的日期；没有则取今天。跨天重启自动切换。"""
    names: list[str] = []
    reports = ROOT / "reports"
    if reports.is_dir():
        for p in reports.iterdir():
            if not p.is_dir():
                continue
            try:
                date.fromisoformat(p.name)
            except ValueError:
                continue
            names.append(p.name)
    return max(names) if names else date.today().isoformat()


DATE = _active_date()

# 只暴露零外部动作、可重复执行的命令；不暴露 relay / smtp / tyc-cli 真实适配器
COMMANDS: dict[str, list[str]] = {
    "tools": ["tools"],
    "route": ["route", "帮我找客户的线索"],
    "discover": ["discover", "--strategy", "A", "--keyword", "品牌设计"],
    "discover_software": ["discover", "--strategy", "A", "--keyword", "软件开发"],
    "contact_status": ["call", "contact.status"],  # --params 由 _run 取库内最新 request_id
    "cron_status": ["cron", "status"],
    "daily": ["daily", "--date", DATE],
    "weekly": ["weekly"],  # 第 2 步：周报（只读本地事实聚合，写 reports/weekly/）
    "followup_list": ["followup", "list"],
    "verify_status": ["verify", "status"],
    "platform_capabilities": ["platform", "capabilities"],
    "platform_status": ["platform", "status"],
    "eval_baseline": ["eval"],  # W2：离线评测，不碰数据库、不发消息
    "selftest": ["selftest"],
    # W5 审核台：三条只读视图命令，便于在控制台对照界面数据
    "lead_priority": ["call", "lead.priority", "--params", "{}"],
    "lead_events": ["call", "lead.events", "--params", "{}"],
    "draft_list": ["call", "draft.list", "--params", "{}"],
    # W6 回复检测与转化回流：只读视图
    "reply_list": ["call", "reply.list", "--params", "{}"],
    "conversion_list": ["call", "conversion.list", "--params", "{}"],
}


# 控制台唯一允许界面传入的参数：线索发现的关键词。
# 白名单命令仍由服务端硬编码，界面只能覆盖 --keyword，不能注入其它 CLI 选项；
# argv 走 subprocess 参数列表（不拼 shell），keyword 以 - 开头会被 argparse
# 误判成选项，故显式拒绝，并限制长度与控制字符。
RUN_KEYWORD_COMMANDS = frozenset({"discover", "discover_software"})
MAX_RUN_KEYWORD_CHARS = 60


def validate_run_keyword(value: object) -> tuple[str | None, str | None]:
    """返回 (关键词, 错误)；None 表示界面未填，沿用命令自带关键词。"""
    if value is None:
        return None, None
    if not isinstance(value, str):
        return None, "关键词必须是字符串"
    kw = value.strip()
    if not kw:
        return None, None
    if len(kw) > MAX_RUN_KEYWORD_CHARS:
        return None, f"关键词最长 {MAX_RUN_KEYWORD_CHARS} 字"
    if kw.startswith("-"):
        return None, "关键词不能以 - 开头"
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in kw):
        return None, "关键词不能含控制字符"
    return kw, None


# ---- W5：界面可发起的写动作白名单 ----------------------------------------
# 设计口径（差距报告 C1 / W5 验收）：
#   1. 只登记工具名 + 允许字段，参数先由 validate_action 严格校验，再交给注册表；
#   2. 批量审核展开成逐条 draft.review 调用，每条独立过 guard.assert_draft_review；
#   3. contact.preview 的目标/正文由服务端从草稿绑定的真实线索推导，界面不猜 ID、
#      不传正文；授权动作必须显式给 authorized_by；
#   4. 不含 contact.confirm / 任何发送类工具——预览 ≠ 提交，受理 ≠ 送达。
def _field(type_: str, required: bool = False, max_: int | None = None,
           choices: tuple[str, ...] | None = None, single_line: bool = False,
           default: object = None) -> dict:
    return {"type": type_, "required": required, "max": max_,
            "choices": choices, "single_line": single_line, "default": default}


ACTION_SPECS: dict[str, dict] = {
    "draft.review": {
        "tool": "draft.review", "label": "人工审核草稿",
        "fields": {
            "draft_id": _field("string", True, 160),
            "state": _field("string", True, choices=("approved", "rejected")),
            "operator": _field("string", True, 60),
            "note": _field("string", max_=200, single_line=True),
        },
    },
    "draft.review_batch": {
        "tool": "draft.review", "label": "批量审核（逐条过 guard）",
        "batch": "draft_ids",
        "fields": {
            "state": _field("string", True, choices=("approved", "rejected")),
            "operator": _field("string", True, 60),
            "note": _field("string", max_=200, single_line=True),
        },
    },
    "draft.generate": {
        "tool": "draft.generate", "label": "按线索生成待审草稿",
        "fields": {
            "lead_id": _field("integer", True),
            "created_by": _field("string", max_=60),
            "topic": _field("string", max_=120),
        },
    },
    "contact.preview": {
        "tool": "contact.preview", "label": "生成预览并显式授权",
        "build": "preview_from_draft",
        "fields": {
            "draft_id": _field("string", True, 160),
            "authorized_by": _field("string", True, 60),
            "authorized": _field("boolean", default=True),
        },
    },
}


def _check_fields(spec: dict, params: dict) -> tuple[dict | None, str | None]:
    fields = spec["fields"]
    unknown = sorted(set(params) - set(fields))
    if unknown:
        return None, f"未知参数：{unknown}"
    out: dict = {}
    for key, rule in fields.items():
        if key not in params:
            if rule["required"]:
                return None, f"缺少必填参数：{key}"
            if rule["default"] is not None:
                out[key] = rule["default"]
            continue
        value = params[key]
        kind = rule["type"]
        valid = {
            "string": lambda v: isinstance(v, str),
            "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
            "boolean": lambda v: isinstance(v, bool),
            "array": lambda v: isinstance(v, list),
        }[kind](value)
        if not valid:
            return None, f"{key} 必须是 {kind}"
        if isinstance(value, str):
            if rule["required"] and not value.strip():
                return None, f"{key} 不能为空"
            if rule["max"] is not None and len(value) > rule["max"]:
                return None, f"{key} 长度上限 {rule['max']}"
            if rule["single_line"] and ("\n" in value or "\r" in value):
                return None, f"{key} 必须是单行"
        if rule["choices"] is not None and value not in rule["choices"]:
            return None, f"{key} 只能取 {list(rule['choices'])}"
        out[key] = value
    return out, None


def validate_action(name: str, params: object) -> tuple[list[tuple[str, dict]] | None, str | None]:
    """纯函数：把界面动作展开成若干 (tool, params) 调用，或返回拒绝原因。

    不碰数据库、不执行命令；由 Handler 统一交给 `_call_tool` 走注册表。
    """
    if not isinstance(name, str):
        return None, "action 必须是字符串"
    spec = ACTION_SPECS.get(name)
    if spec is None:
        return None, "动作不在白名单内"
    if not isinstance(params, dict):
        return None, "params 必须是对象"
    batch_key = spec.get("batch")
    if batch_key:
        ids = params.get(batch_key)
        if not isinstance(ids, list) or not ids:
            return None, f"{batch_key} 必须是非空数组"
        if len(ids) > MAX_BATCH:
            return None, f"单次批量上限 {MAX_BATCH} 条"
        if any(not isinstance(x, str) or not x.strip() or len(x) > 160 for x in ids):
            return None, f"{batch_key} 元素必须是非空且不超过 160 字的字符串"
        checked, err = _check_fields(spec, {k: v for k, v in params.items() if k != batch_key})
        if err:
            return None, err
        return [(spec["tool"], dict(checked, draft_id=draft_id)) for draft_id in ids], None
    checked, err = _check_fields(spec, params)
    if err:
        return None, err
    if spec.get("build") == "preview_from_draft":
        # 标记由服务端补齐真实目标与正文，界面不传 content / target_id
        return [(spec["tool"], {"_build": "preview_from_draft", **checked})], None
    return [(spec["tool"], checked)], None


def preview_params(db: Path, checked: dict) -> tuple[dict | None, str | None]:
    """从草稿绑定的真实线索推导预览参数；不猜 ID、不伪造来源、不改写正文。"""
    from src.dao import DAO
    dao = DAO(db)
    draft = dao.get_draft(checked["draft_id"])
    if draft is None:
        return None, f"草稿不存在：{checked['draft_id']}"
    lead = dao.get_lead(draft["lead_id"])
    if lead is None:
        return None, "草稿绑定的线索已不存在"
    return {
        "platform": lead["platform"], "account_id": PANEL_ACCOUNT,
        "target_id": lead["creator_id"], "target_type": "creator",
        "channel": "email", "content": draft["content"],
        "draft_id": checked["draft_id"],
        "authorized": bool(checked.get("authorized", True)),
        "authorized_by": checked["authorized_by"],
    }, None


def _json_list(text: str | None) -> list:
    try:
        value = json.loads(text or "[]")
    except (TypeError, ValueError):
        return []
    return value if isinstance(value, list) else []


def _recent(root: Path, pattern: str, limit: int = 8) -> list[dict[str, str]]:
    if not root.exists():
        return []
    files = sorted(root.rglob(pattern), key=lambda p: p.stat().st_mtime, reverse=True)[:limit]
    return [{"name": p.name, "rel": str(p.relative_to(ROOT)).replace("\\", "/"),
             "size": p.stat().st_size,
             "mtime": time.strftime("%Y-%m-%d %H:%M:%S",
                                    time.localtime(p.stat().st_mtime))}
            for p in files]


def _eval_baseline() -> dict | None:
    """读最近一份评测报告的指标，供面板展示；不重跑评测、不改动任何数据。"""
    files = sorted((ROOT / "reports" / "eval").glob("eval-*.json"),
                   key=lambda p: p.stat().st_mtime, reverse=True)
    if not files:
        return None
    payload = json.loads(files[0].read_text(encoding="utf-8"))
    return {
        "judge": payload.get("judge"),
        "set_id": payload.get("set_id"),
        "generated_at": payload.get("generated_at"),
        "metrics": payload.get("metrics", {}),
        "by_tag": payload.get("by_tag", {}),
        "by_strategy": payload.get("by_strategy", {}),
        "by_origin": payload.get("by_origin", {}),
        "integrity": bool(payload.get("evidence_integrity", {}).get("passed")),
        "mismatches": [r["id"] for r in payload.get("mismatches", [])],
        "report": str(files[0].with_suffix(".md").relative_to(ROOT)).replace("\\", "/"),
    }


def _eval_v2() -> dict | None:
    """W2c：最近一份 v2 评测的留出集指标与判定器运行统计（只读报告文件）。"""
    files = sorted((ROOT / "reports" / "eval-llm").glob("eval-*.json"),
                   key=lambda p: p.stat().st_mtime, reverse=True)
    if not files:
        return None
    payload = json.loads(files[0].read_text(encoding="utf-8"))
    return {
        "set_id": payload.get("set_id"), "judge": payload.get("judge"),
        "generated_at": payload.get("generated_at"),
        "metrics": payload.get("metrics", {}),
        "by_split": payload.get("by_split", {}),
        "timing": payload.get("timing", {}),
        "judge_stats": payload.get("judge_stats", {}),
        "integrity": bool(payload.get("evidence_integrity", {}).get("passed")),
        "mismatches": [r["id"] for r in payload.get("mismatches", [])],
        "report": str(files[0].with_suffix(".md").relative_to(ROOT)).replace("\\", "/"),
    }


def _eval_compare() -> dict | None:
    """W2c：最近一份双集对比报告的摘要（只读报告文件）。"""
    files = sorted((ROOT / "reports" / "eval-compare").glob("eval-compare-*.json"),
                   key=lambda p: p.stat().st_mtime, reverse=True)
    if not files:
        return None
    payload = json.loads(files[0].read_text(encoding="utf-8"))
    sets = []
    for item in payload.get("sets", []):
        if not isinstance(item, dict):
            continue
        m = item.get("metrics") or {}
        sets.append({"set_id": item.get("set_id"), "judge": item.get("judge"),
                     "total": m.get("total"), "accuracy": m.get("accuracy"),
                     "report": item.get("report")})
    return {"generated_at": payload.get("generated_at"), "judge": payload.get("judge"),
            "sets": sets,
            "report": str(files[0].with_suffix(".md").relative_to(ROOT)).replace("\\", "/")}


def _excerpt(text: str, limit: int = 80) -> str:
    """列表摘要：只放脱敏后的正文前缀，永远不含完整原文（原文仅详情接口按需返回）。"""
    from src import privacy
    if not text:
        return ""
    return privacy.mask_text(text)[:limit]


def _draft_item(dao, r: dict) -> dict:
    """单条草稿的列表摘要（不含正文；正文走 /api/draft/<id> 按需取）。"""
    lead = dao.get_lead(r["lead_id"]) or {}
    content = r.get("content") or ""
    return {
        "draft_id": r["draft_id"], "lead_id": r["lead_id"],
        "nickname": lead.get("nickname"), "creator_id": lead.get("creator_id"),
        "platform": lead.get("platform"), "score": lead.get("score"),
        "grade": lead.get("grade"),
        "has_content": bool(content), "excerpt": _excerpt(content),
        "content_chars": len(content),
        "content_hash": r["content_hash"],
        "basis": _json_list(r["basis"]), "checks": _json_list(r["checks"]),
        "evidence_hash": r["evidence_hash"], "model": r["model"],
        "prompt_version": r["prompt_version"], "degraded": r["degraded"],
        "review_state": r["review_state"], "reviewed_by": r["reviewed_by"],
        "reviewed_at": r["reviewed_at"], "review_note": r["review_note"],
        "created_by": r["created_by"], "created_at": r["created_at"],
    }


def _draft_view(dao) -> list[dict]:
    """W5 审核台列表：摘要 + basis/checks + 审核留痕 + 绑定线索摘要（正文按需）。"""
    return [_draft_item(dao, r) for r in dao.list_drafts()[::-1]]


def _reply_item(r: dict) -> dict:
    """W6 回复列表摘要（不含正文；正文走 /api/reply/<id> 按需取）。"""
    body = r.get("body") or ""
    item = {k: v for k, v in r.items() if k != "body"}
    item.update({"has_body": bool(body), "excerpt": _excerpt(body),
                 "body_chars": len(body)})
    return item


def _reply_view(dao) -> list[dict]:
    return [_reply_item(r) for r in dao.list_replies()[::-1]]


def draft_detail(draft_id: str, *, raw: bool = False) -> dict | None:
    """单条草稿详情：摘要字段 + 正文；默认脱敏，raw 只给 admin（审计在 Handler）。"""
    from src import privacy
    from src.dao import DAO
    dao = DAO(DB)
    with dao.connect() as conn:
        row = conn.execute("SELECT * FROM contact_drafts WHERE draft_id = ?",
                           (str(draft_id),)).fetchone()
    if row is None:
        return None
    item = _draft_item(dao, dict(row))
    item["content"] = row["content"]
    return item if raw else privacy.mask_payload(item)


def reply_detail(reply_id: str, *, raw: bool = False) -> dict | None:
    """单条回复详情：摘要字段 + 正文；默认脱敏，raw 只给 admin（审计在 Handler）。"""
    from src import privacy
    from src.dao import DAO
    dao = DAO(DB)
    with dao.connect() as conn:
        row = conn.execute("SELECT * FROM inbound_replies WHERE reply_id = ?",
                           (str(reply_id),)).fetchone()
    if row is None:
        return None
    item = _reply_item(dict(row))
    item["body"] = row["body"]
    return item if raw else privacy.mask_payload(item)


def _aggregates(dao) -> dict:
    """服务端聚合口径（只计数、不含名单）：列表分页后 KPI / 漏斗 / 导航仍按全量算。"""
    def grouped(sql: str) -> dict[str, int]:
        with dao.connect() as conn:
            return {str(r["k"]): int(r["n"]) for r in conn.execute(sql) if r["k"] is not None}

    def scalar(sql: str) -> float:
        with dao.connect() as conn:
            return conn.execute(sql).fetchone()[0] or 0

    return {
        "leads": {
            "total": int(scalar("SELECT COUNT(*) FROM lead_creators")),
            "scored": int(scalar("SELECT COUNT(*) FROM lead_creators "
                                 "WHERE scored_at IS NOT NULL AND scored_at != ''")),
            "by_grade": grouped("SELECT grade AS k, COUNT(*) AS n "
                                "FROM lead_creators GROUP BY grade"),
            "by_stage": grouped("SELECT COALESCE(NULLIF(stage, ''), 'new') AS k, COUNT(*) AS n "
                                "FROM lead_creators GROUP BY 1"),
        },
        "drafts": {
            "total": int(scalar("SELECT COUNT(*) FROM contact_drafts")),
            "by_state": grouped("SELECT review_state AS k, COUNT(*) AS n "
                                "FROM contact_drafts GROUP BY review_state"),
        },
        "contact_requests": {
            "total": int(scalar("SELECT COUNT(*) FROM contact_requests")),
            "authorized": int(scalar("SELECT COUNT(*) FROM contact_requests "
                                     "WHERE authorized_at IS NOT NULL AND authorized_at != ''")),
            "by_state": grouped("SELECT state AS k, COUNT(*) AS n "
                                "FROM contact_requests GROUP BY state"),
        },
        "replies": {
            "total": int(scalar("SELECT COUNT(*) FROM inbound_replies")),
            "by_match": grouped("SELECT match_status AS k, COUNT(*) AS n "
                                "FROM inbound_replies GROUP BY match_status"),
        },
        "conversions": {
            "total": int(scalar("SELECT COUNT(*) FROM conversions")),
            "by_outcome": grouped("SELECT outcome AS k, COUNT(*) AS n "
                                  "FROM conversions GROUP BY outcome"),
            "won_amount": round(float(scalar(
                "SELECT COALESCE(SUM(amount), 0) FROM conversions WHERE outcome = 'won'")), 2),
        },
    }


def encode_cursor(offset: int) -> str:
    """游标只是偏移量（base64url 编码，不藏其它字段、不签名）。"""
    return base64.urlsafe_b64encode(f"o:{max(0, int(offset))}".encode()).decode().rstrip("=")


def decode_cursor(cursor: str | None) -> int:
    """解码游标；空 = 第一页，非法值抛 ValueError（不静默当成第一页）。"""
    if cursor in (None, ""):
        return 0
    text = str(cursor).strip()
    if not text or len(text) > 64:
        raise ValueError("cursor 非法")
    try:
        raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)).decode("utf-8")
    except Exception as exc:  # noqa: BLE001 - 任何解码错误都归为参数非法
        raise ValueError("cursor 无法解码") from exc
    prefix, sep, num = raw.partition(":")
    if prefix != "o" or not sep or not num.isdigit():
        raise ValueError("cursor 格式不正确")
    return int(num)


def _parse_limit(raw: str | None) -> int:
    if raw in (None, ""):
        return DEFAULT_PAGE_LIMIT
    try:
        value = int(str(raw))
    except (TypeError, ValueError):
        raise ValueError("limit 必须是正整数")
    if value <= 0:
        raise ValueError("limit 必须是正整数")
    return min(value, MAX_PAGE_LIMIT)


def paginate(data: dict, *, limit: int | None = None, cursor: str | None = None) -> dict:
    """对快照里的集合字段做统一分页：返回窗口 + next 游标 + 各字段全量条数。"""
    size = DEFAULT_PAGE_LIMIT if limit is None else max(1, min(int(limit), MAX_PAGE_LIMIT))
    offset = decode_cursor(cursor)
    totals: dict[str, int] = {}
    truncated = False
    for field in PAGED_FIELDS:
        items = data.get(field)
        if not isinstance(items, list):
            continue
        totals[field] = len(items)
        data[field] = items[offset: offset + size]
        if len(items) > offset + size:
            truncated = True
    data["page"] = {
        "limit": size,
        "offset": offset,
        "next": encode_cursor(offset + size) if truncated else None,
        "truncated": truncated,
        "totals": totals,
        "max_limit": MAX_PAGE_LIMIT,
    }
    return data


def _unittest_count() -> str:
    """用例数是静态事实：只在首次调用时扫描 tests/，之后走缓存。

    `unittest.TestLoader.discover()` 会导入全部测试模块，每次刷新快照都跑一遍会让
    面板「刷新」明显变慢（约 0.3–0.6s）——这里缓存结果，刷新不再付这笔开销。
    """
    if _UNITTEST_CACHE["value"] is not None:
        return _UNITTEST_CACHE["value"]
    try:
        import unittest
        count = str(unittest.TestLoader().discover(str(ROOT / "tests")).countTestCases())
    except Exception:
        count = "—"
    _UNITTEST_CACHE["value"] = count
    return count


def _trend(limit: int = 10) -> list[dict]:
    """最近 N 个有报告的日期，按天汇总线索发现的四项计数（只读报告文件）。"""
    reports = ROOT / "reports"
    if not reports.is_dir():
        return []
    days: list[str] = []
    for p in reports.iterdir():
        if not p.is_dir():
            continue
        try:
            date.fromisoformat(p.name)
        except ValueError:
            continue
        days.append(p.name)
    out: list[dict] = []
    for name in sorted(days)[-limit:]:
        totals = {"explored": 0, "matched": 0, "skipped": 0, "unverifiable": 0, "reports": 0}
        for f in sorted((reports / name).glob("leads-*.json")):
            try:
                counts = json.loads(f.read_text(encoding="utf-8")).get("counts") or {}
            except (ValueError, OSError):
                continue
            totals["reports"] += 1
            for key in ("explored", "matched", "skipped", "unverifiable"):
                totals[key] += int(counts.get(key) or 0)
        out.append({"date": name, **totals})
    return out


def _notifications() -> dict:
    """巡检通知收件箱 + 最近一次投递状态；缺失或损坏都退化为空。"""
    try:
        from src import notifications, notify
        payload = notifications.load_open(ROOT / "logs")
        payload["delivery"] = notify.last_delivery(ROOT / "logs")
        return payload
    except Exception:
        return {"updated_at": None, "run_id": None, "items": [], "resolved": [],
                "delivery": None}


def _auth_view(account) -> dict:
    """账号面板数据：登录后可见自己的身份；reviewer/admin 才看得到账号表与审计。"""
    from src import auth as auth_module
    view = {
        "mode": AUTH["mode"],
        "strict": bool(AUTH["strict"]),
        "operator": account.to_dict() if account else None,
        "roles": [{"role": r, "label": auth_module.ROLE_LABEL[r],
                   "level": auth_module.ROLE_LEVEL[r]} for r in auth_module.ROLES],
        "session_hours": auth_module.SESSION_HOURS,
        "operators": [],
        "audit": [],
        "denied_24h": 0,
    }
    if account is None or account.role not in ("reviewer", "admin"):
        return view
    store = auth_store()
    view["operators"] = store.list_operators()
    view["audit"] = store.list_audit(limit=20)
    view["denied_24h"] = len(store.denied_since(
        (datetime.now() - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")))
    return view


# ---- 0.6.0：云端模型设置（DeepSeek / 硅基流动 / 自定义 OpenAI 兼容）----
# 前端 CSP 是 connect-src 'self'，不允许浏览器直连外部；所有云端调用由面板进程代理，
# 明文 API Key 只在本进程内存 / config/model_settings.json，绝不回传浏览器与审计。
def _settings_root() -> Path:
    return SETTINGS_ROOT


def _settings_cfg():
    from src import model_settings
    return model_settings.load_settings(_settings_root())


def _settings_can_edit(account) -> bool:
    """配置密钥等同最高权限：strict 下仅 admin；off 演示模式与既有写动作口径一致。"""
    if not AUTH["strict"]:
        return True
    return account is not None and getattr(account, "role", None) == "admin"


def _settings_audit(action: str, account, *, outcome: str = "ok",
                    detail: object = None) -> None:
    """审计只记 provider / model / 结果，不记密钥与模型输出。"""
    try:
        auth_store().audit(action, operator=account.name if account else "",
                           role=account.role if account else "",
                           target="config/model_settings.json", outcome=outcome,
                           detail=detail)
    except Exception:
        pass


def _settings_payload(account=None) -> dict:
    from src import model_settings
    return {
        "ok": True,
        "settings": model_settings.public_view(_settings_cfg()),
        "providers": model_settings.provider_list(),
        "can_edit": _settings_can_edit(account),
        "test_timeout": MODEL_TEST_TIMEOUT,
    }


def _merge_temporary_cfg(patch: object) -> tuple[dict | None, str | None]:
    """测试连接用：把界面当前表单合并成一份临时配置，不写盘。"""
    from src import model_settings
    clean, err = model_settings.validate_patch(patch)
    if err:
        return None, err
    cfg = model_settings.normalize({**_settings_cfg(), **clean})
    if "provider" in clean:
        defaults = model_settings.preset_defaults(clean["provider"])
        for key in ("endpoint", "chat_path", "model", "json_mode"):
            if key not in clean:
                cfg[key] = defaults[key]
    return cfg, None


def snapshot(account=None, *, raw: bool = False, limit: int | None = None,
             cursor: str | None = None) -> dict:
    """工作台快照。

    第 4 步口径：
    - 集合字段（`PAGED_FIELDS`）统一按 `limit`（默认 100、上限 500）与 `cursor` 分页，
      响应带 `page`（limit / offset / next / truncated / totals / max_limit）；
    - `KPI` 等全量口径走服务端 `aggregates`（只计数、不含名单），前端不靠「已加载的列表」推算；
    - 草稿与回复只下发摘要（`excerpt` + 长度/哈希），正文按需 `/api/draft/<id>`、`/api/reply/<id>`。
    """
    from src import privacy
    from src.adapters.fake import FakeReadAdapter
    from src.dao import DAO
    from src.main import build

    # 面板只看本地运行态；显式固定 fake，避免外部 READ_ADAPTER 环境变量串味
    dao, reg = build(DB, read_adapter=FakeReadAdapter())
    with dao.connect() as conn:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        tables = {}
        for name in ("lead_creators", "comment_posts", "collection_runs",
                     "contact_requests", "schedules", "schedule_runs", "todos",
                     "follow_ups", "verification_records", "verification_events",
                     "platform_sessions", "platform_write_events", "lead_events",
                     "contact_drafts", "inbound_replies", "contact_events",
                     "conversions", "operators", "operator_sessions", "audit_log",
                     "privacy_requests", "schema_migrations"):
            tables[name] = conn.execute(f"SELECT COUNT(*) AS n FROM {name}").fetchone()["n"]
        # 工程化第 2 批：迁移台账（version / 文件名 / checksum / 登记时间 / 来源）
        migrations = [dict(r) for r in conn.execute(
            "SELECT version, name, checksum, applied_at, source "
            "FROM schema_migrations ORDER BY version")]
        contacts = [dict(r) for r in conn.execute(
            "SELECT c.request_id, c.channel, c.target_id, c.state, c.evidence_level, "
            "c.error_code, c.draft_id, c.authorized_by, c.authorized_at, c.content_hash, "
            "c.created_at, l.id AS lead_id, l.nickname "
            "FROM contact_requests c LEFT JOIN lead_creators l "
            "ON l.platform = c.platform AND l.creator_id = c.target_id ORDER BY c.id").fetchall()]
    report_files = sorted((ROOT / "reports" / DATE).glob("leads-*.json"),
                          key=lambda p: p.stat().st_mtime, reverse=True)
    parsed = [(p.name, json.loads(p.read_text(encoding="utf-8"))) for p in report_files]
    # 面板展示当日信息量最大的一份（匹配量优先，其次探索量），而非机械取最后一份
    name, latest = max(parsed, key=lambda x: (x[1].get("counts", {}).get("matched", 0),
                                              x[1].get("counts", {}).get("explored", 0))) if parsed else ("", {})
    data = {
        "report_file": name,
        "python": sys.version.split()[0],
        "root": str(ROOT),
        "db": str(DB),
        "date": DATE,
        "tools": len(reg.names),
        "user_version": version,
        "tables": tables,
        "migrations": migrations,
        "aggregates": _aggregates(dao),
        "retention": privacy.overdue_summary(ROOT, db_path=DB),
        # 0.6.0：云端模型设置摘要（脱敏视图，绝不含 api_key 明文）
        "model_settings": _settings_payload(account),
        "daily": dao.daily_snapshot(DATE),
        "report_counts": latest.get("counts", {}),
        "scoring": latest.get("scoring", {}),
        "eval_baseline": _eval_baseline(),
        "eval_v2": _eval_v2(),
        "eval_compare": _eval_compare(),
        "unittest": _unittest_count(),
        "panel": {
            "version": PANEL_VERSION,
            "ui": "workbench-v2",
            "write_actions": [
                {"name": k, "label": v["label"], "tool": v["tool"],
                 "batch": bool(v.get("batch"))} for k, v in ACTION_SPECS.items()
            ],
            "max_batch": MAX_BATCH,
            "submit_exposed": False,
        },
        # ---- 工作台可视化：全量线索池 + 多日趋势 ----
        "leads": dao.list_leads(limit=500),
        "trend": _trend(10),
        # ---- W3 评分与优先级 / W5 审核台 ----
        "priority": dao.lead_priority(limit=200),
        "lead_events": dao.list_lead_events()[::-1],
        "drafts": _draft_view(dao),
        "contactable": dao.contactable(),
        # ---- W6 回复检测与转化回流（列表只给摘要，正文按需 /api/reply/<id>）----
        "replies": _reply_view(dao),
        "contact_events": dao.list_contact_events()[::-1],
        "conversions": dao.list_conversions()[::-1],
        "conversion_trace": dao.conversion_trace(),
        "by_strategy": latest.get("by_strategy", {}),
        "collection_status": latest.get("collection_status", []),
        "schedules": dao.list_schedules(),
        "runs": dao.list_runs(),
        "follow_ups": dao.list_follow_ups(),
        "contact_requests": contacts,
        "platform_sessions": dao.list_platform_sessions(),
        "reports": _recent(ROOT / "reports", "*.md", 10),
        "receipts": _recent(ROOT / "logs" / "receipts", "*.json", 6),
        "verification_logs": _recent(ROOT / "logs" / "verification", "*.md", 4),
        "notifications": _notifications(),
        "notification_logs": _recent(ROOT / "logs" / "notifications", "*.md", 4),
        # ---- B 档：账号 / 角色 / 审计（严格模式下只有登录后才看得到）----
        "auth": _auth_view(account),
        "commands": [
            {"key": k, "label": label, "cmd": "python -m src.main --db data/demo-run.db "
             + ("call contact.status --params '{\"request_id\":\"<最新>\"}'"
                if k == "contact_status" else
                " ".join(v if not any(ch.isspace() or ch in "\"'" for ch in v)
                         else f'"{v}"' for v in COMMANDS[k]))}
            for k, label in (
                ("tools", f"{len(reg.names)} 个工具注册表"),
                ("route", "薄路由 + 能力包按需加载"),
                ("discover", "跑一轮线索发现 A"),
                ("discover_software", "跑一轮线索发现 A · 软件开发"),
                ("contact_status", "查 L1 联络状态"),
                ("lead_priority", "W3 优先级视图"),
                ("lead_events", "W3 评分留痕"),
                ("draft_list", "W4 草稿列表"),
                ("reply_list", "W6 回复检测记录"),
                ("conversion_list", "W6 转化登记"),
                ("cron_status", "查两类调度"),
                ("daily", "生成运营日报"),
                ("weekly", "生成周报（第 2 步）"),
                ("followup_list", "查跟进表"),
                ("verify_status", "查企业核验闸门"),
                ("platform_capabilities", "查 L2 能力矩阵"),
                ("platform_status", "查会话引用与事件"),
                ("eval_baseline", "跑判定器评测基线"),
                ("selftest", "跑全量 171 项验收"),
            )
        ],
    }
    paginate(data, limit=limit, cursor=cursor)
    if raw:
        if account is None or getattr(account, "role", None) != "admin":
            raise PermissionError("未脱敏读取只允许 admin 角色")
        try:
            auth_store().audit("privacy.view_raw", operator=account.name,
                               role=account.role, target="snapshot",
                               detail={"via": "panel"})
        except Exception:
            pass
        data["raw_view"] = True
        return data
    data["raw_view"] = False
    return privacy.mask_payload(data)


class Handler(BaseHTTPRequestHandler):
    server_version = "ai-lead-demo/1.0"

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write("[demo] " + (fmt % args) + "\n")

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", CSP)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8"),
                   "application/json; charset=utf-8")

    # ---- 安全闸门 --------------------------------------------------
    def _drain_body(self) -> None:
        """拒绝写请求前先把请求体读掉，否则客户端可能收到 RST 而不是 403/415。

        Windows 上实测会出现 `ConnectionAbortedError: WinError 10053`：服务端提前
        `close` 且未读 body，客户端还在 write。只在小体积内排空，超限直接放弃。
        """
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            return
        if 0 < length <= MAX_BODY:
            try:
                self.rfile.read(length)
            except OSError:
                pass

    def _deny(self, code: int, message: str) -> bool:
        self._drain_body()
        self._json({"ok": False, "error": message}, code)
        return True

    def _reject_unsafe(self, *, write: bool) -> bool:
        """Host / 令牌 / Origin / Content-Type 四道检查；返回 True 表示已拒绝并回包。"""
        if not host_allowed(self.headers.get("Host")):
            return self._deny(403, "只接受 127.0.0.1 / localhost 的请求")
        if not token_ok(self.headers.get("X-Panel-Token")):
            return self._deny(403, "缺少或错误的面板令牌：请通过启动时打印的地址打开面板")
        origin = self.headers.get("Origin")
        if origin:
            expected = f"http://{self.headers.get('Host')}"
            if origin.rstrip("/") != expected:
                return self._deny(403, f"Origin 不被允许：{origin}")
        if write:
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != JSON_CTYPE:
                return self._deny(415, "写接口只接受 application/json（拒绝跨站简单请求）")
        return False

    def do_GET(self) -> None:  # noqa: N802
        url = urlparse(self.path)
        q = parse_qs(url.query)
        try:
            if not host_allowed(self.headers.get("Host")):
                self._deny(403, "只接受 127.0.0.1 / localhost 的请求")
                return
            if url.path in ("/", "/index.html"):
                self._send(200, index_html().encode("utf-8"), "text/html; charset=utf-8")
            elif url.path == "/api/health":      # 仅用于「面板是否已在运行」探测，不返回数据
                self._json({"ok": True, "panel": "ai-lead-demo",
                            "auth": AUTH["mode"]})
            elif url.path == "/api/auth/whoami":
                account = self._operator()
                if account is None:
                    self._json({"ok": False, "code": "AUTH_REQUIRED",
                                "auth": AUTH["mode"], "error": "未登录"}, 401)
                else:
                    self._json({"ok": True, "auth": AUTH["mode"],
                                "operator": account.to_dict()})
            elif url.path == "/api/run":
                self._json({"ok": False, "error": "命令请用 POST /api/run（避免 GET 带副作用）"}, 405)
            elif url.path == "/api/settings/model/test":
                self._json({"ok": False, "error": "云端模型探测请用 POST（会产生外部调用）"}, 405)
            elif (url.path in ("/api/snapshot", "/api/file", "/api/settings/model")
                  or url.path.startswith("/api/draft/")
                  or url.path.startswith("/api/reply/")):
                if self._reject_unsafe(write=False):
                    return
                account = self._operator()
                if AUTH["strict"] and account is None:
                    self._json({"ok": False, "code": "AUTH_REQUIRED", "auth": AUTH["mode"],
                                "error": "需要登录：面板已启用账号鉴权"}, 401)
                    return
                raw = str(q.get("raw", ["0"])[0]).lower() in ("1", "true", "yes")
                if url.path == "/api/settings/model":
                    self._json(_settings_payload(account))
                elif url.path == "/api/snapshot":
                    try:
                        page = snapshot(account=account, raw=raw,
                                        limit=_parse_limit(q.get("limit", [None])[0]),
                                        cursor=q.get("cursor", [None])[0])
                    except ValueError as exc:
                        self._json({"ok": False, "error": str(exc)}, 400)
                        return
                    except PermissionError as exc:
                        self._json({"ok": False, "code": "AUTH_DENIED",
                                    "error": str(exc)}, 403)
                        return
                    self._json(page)
                elif url.path == "/api/file":
                    self._file(q.get("path", [""])[0], account=account, raw=raw)
                elif url.path.startswith("/api/draft/"):
                    self._detail("draft", unquote(url.path[len("/api/draft/"):]),
                                 account, raw=raw)
                else:
                    self._detail("reply", unquote(url.path[len("/api/reply/"):]),
                                 account, raw=raw)
            else:
                self._json({"ok": False, "error": "not found"}, 404)
        except Exception as exc:  # 面板只读，出错直接回报，不静默
            self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 500)

    def do_HEAD(self) -> None:  # noqa: N802
        """HEAD 探活：只回头不带 body（与 GET 同状态码），避免默认 501 噪音。

        仅覆盖 `/`、`/index.html` 与 `/api/health`；其余路径回 404 头。
        """
        url = urlparse(self.path)
        try:
            if not host_allowed(self.headers.get("Host")):
                self._head_only(403, "application/json; charset=utf-8",
                                '{"ok": false, "error": "只接受 127.0.0.1 / localhost 的请求"}'
                                .encode("utf-8"))
                return
            if url.path in ("/", "/index.html"):
                body = index_html().encode("utf-8")
                self._head_only(200, "text/html; charset=utf-8", body)
            elif url.path == "/api/health":
                body = json.dumps({"ok": True, "panel": "ai-lead-demo",
                                   "auth": AUTH["mode"]}).encode("utf-8")
                self._head_only(200, "application/json; charset=utf-8", body)
            else:
                self._head_only(404, "application/json; charset=utf-8",
                                b'{"ok": false, "error": "not found"}')
        except Exception as exc:  # 探活路径不应抛；兜底回 500 头
            self._head_only(500, "application/json; charset=utf-8",
                            f'{{"ok": false, "error": "{type(exc).__name__}: {exc}"}}'.encode())

    def _head_only(self, code: int, ctype: str, body: bytes) -> None:
        """HEAD 专用：回与 GET 一致的状态码与 Content-Length，但不写 body。"""
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", CSP)
        self.end_headers()

    def _operator(self):
        return _resolve_operator(self.headers.get("X-Operator-Token"))

    def do_POST(self) -> None:  # noqa: N802
        """唯一的写入路径：/api/action（白名单写动作）与 /api/run（白名单 CLI）。

        两者都要求面板令牌 + 同源 Origin + application/json；GET /api/run 一律 405，
        避免 `<img src>` 之类的跨站触发造成写库副作用。严格模式下还要先登录，
        身份随 `X-Operator-Token` 头传入，子进程用 LEAD_AUTH_TOKEN 继承。
        """
        path = urlparse(self.path).path
        if path not in ("/api/action", "/api/run", "/api/auth/login", "/api/auth/logout",
                        *SETTINGS_PATHS):
            self._drain_body()
            self._json({"ok": False, "error": "not found"}, 404)
            return
        if self._reject_unsafe(write=True):
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > MAX_BODY:
                self._json({"ok": False, "error": "请求体为空或超过上限"}, 400)
                return
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(payload, dict):
                self._json({"ok": False, "error": "请求体必须是 JSON 对象"}, 400)
                return
            if path == "/api/auth/login":
                self._login(payload)
                return
            if path == "/api/auth/logout":
                self._logout(payload)
                return
            if path in SETTINGS_PATHS:
                account = self._operator()
                if AUTH["strict"] and account is None:
                    self._json({"ok": False, "code": "AUTH_REQUIRED",
                                "error": "需要登录后再操作"}, 401)
                    return
                if path.endswith("/test"):
                    self._test_settings(payload, account)
                else:
                    self._save_settings(payload, account)
                return
            account = self._operator()
            if AUTH["strict"] and account is None:
                self._json({"ok": False, "code": "AUTH_REQUIRED",
                            "error": "需要登录后再操作"}, 401)
                return
            if path == "/api/run":
                name = payload.get("name")
                if not isinstance(name, str) or name not in COMMANDS:
                    self._json({"ok": False, "error": "命令不在白名单内"}, 400)
                    return
                keyword, kw_err = validate_run_keyword(payload.get("keyword"))
                if kw_err:
                    self._json({"ok": False, "error": kw_err}, 400)
                    return
                if keyword is not None and name not in RUN_KEYWORD_COMMANDS:
                    self._json({"ok": False, "error": "该命令不支持自定义关键词"}, 400)
                    return
                if AUTH["strict"] and account is not None and account.level < 2:
                    self._json({"ok": False, "code": "AUTH_DENIED",
                                "error": "运行命令需要 operator 及以上角色"}, 403)
                    return
                self._run(name, keyword, account)
                return
            self._action(payload, account)
        except (ValueError, UnicodeDecodeError) as exc:
            self._json({"ok": False, "error": f"请求体不是合法 JSON：{exc}"}, 400)
        except Exception as exc:
            self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 500)

    def _login(self, payload: dict) -> None:
        name = payload.get("name")
        password = payload.get("password")
        if not isinstance(name, str) or not name.strip() or not isinstance(password, str):
            self._json({"ok": False, "error": "name / password 必填"}, 400)
            return
        store = auth_store()
        try:
            throttled = store.login_throttled()
        except Exception:
            throttled = False
        if throttled:
            self._json({"ok": False, "code": "AUTH_THROTTLED",
                        "error": "登录失败次数过多，请 10 分钟后再试"}, 429)
            return
        try:
            account = store.authenticate(name.strip(), password)
        except Exception as exc:
            code = getattr(exc, "code", "AUTH_DENIED")
            store.audit("auth.login", operator=name.strip(), outcome="denied", code=code,
                        detail={"via": "panel"})
            self._json({"ok": False, "code": code,
                        "error": getattr(exc, "message", str(exc))}, 401)
            return
        token, expires = store.issue_token(account.name, note="panel login")
        store.audit("auth.login", operator=account.name, role=account.role,
                    target=f"name={account.name}", detail={"via": "panel"})
        self._json({"ok": True, "token": token, "expires_at": expires,
                    "operator": account.to_dict(), "auth": AUTH["mode"]})

    def _logout(self, payload: dict) -> None:
        token = payload.get("token") or self.headers.get("X-Operator-Token")
        account = self._operator()
        try:
            revoked = auth_store().revoke(str(token or ""))
        except Exception:
            revoked = False
        auth_store().audit("auth.logout", operator=account.name if account else "",
                           role=account.role if account else "",
                           outcome="ok" if revoked else "failed")
        self._json({"ok": True, "revoked": revoked})

    def _save_settings(self, payload: dict, account=None) -> None:
        """保存云端模型配置：严格校验在落盘前，响应只回脱敏视图。"""
        from src import model_settings
        if not _settings_can_edit(account):
            _settings_audit("settings.model.save", account, outcome="denied")
            self._json({"ok": False, "code": "AUTH_DENIED",
                        "error": "云端模型设置需要 admin 角色"}, 403)
            return
        cfg, err = model_settings.save_settings(
            _settings_root(), payload.get("settings"),
            operator=account.name if account else "")
        if err:
            self._json({"ok": False, "error": err}, 400)
            return
        _settings_audit("settings.model.save", account,
                        detail={"provider": cfg["provider"], "model": cfg["model"],
                                "enabled": bool(cfg["enabled"])})
        self._json({"ok": True, "settings": model_settings.public_view(cfg),
                    "providers": model_settings.provider_list(), "can_edit": True})

    def _test_settings(self, payload: dict, account=None) -> None:
        """真实云端调用探测：可用当前已存配置，或带表单临时配置（不落盘）。"""
        from src import model_settings
        from src.adapters.cloud_llm import from_config, test_connection
        if not _settings_can_edit(account):
            _settings_audit("settings.model.test", account, outcome="denied")
            self._json({"ok": False, "code": "AUTH_DENIED",
                        "error": "云端模型探测需要 admin 角色"}, 403)
            return
        patch = payload.get("settings")
        if patch is None:
            cfg = _settings_cfg()
        else:
            cfg, err = _merge_temporary_cfg(patch)
            if err:
                self._json({"ok": False, "error": err}, 400)
                return
        ready, reason = model_settings.ready(cfg)
        if not ready:
            _settings_audit("settings.model.test", account, outcome="denied",
                            detail={"reason": reason})
            self._json({"ok": False, "error": reason,
                        "settings": model_settings.public_view(cfg)}, 400)
            return
        conf = model_settings.client_config(cfg)
        conf["timeout"] = min(conf["timeout"], MODEL_TEST_TIMEOUT)
        result = test_connection(from_config(conf))
        _settings_audit("settings.model.test", account,
                        outcome="ok" if result["ok"] else "failed",
                        detail={"provider": cfg["provider"], "model": cfg["model"],
                                "kind": result.get("kind"),
                                "latency_ms": result["latency_ms"]})
        self._json({"ok": result["ok"], "result": result,
                    "settings": model_settings.public_view(cfg)})

    def _action(self, payload: dict, account=None) -> None:
        name = payload.get("action")
        params = payload.get("params", {})
        if AUTH["strict"] and account is not None and isinstance(params, dict):
            # 身份受控：严格模式下面板不接受自由文本操作人，一律用登录账号覆盖
            spec = ACTION_SPECS.get(name) or {}
            fields = spec.get("fields", {})
            params = dict(params)
            for key in ("operator", "created_by", "authorized_by"):
                if key in fields:
                    params[key] = account.name
        calls, err = validate_action(name, params)
        if err:
            self._json({"ok": False, "error": err}, 400)
            return
        token = self.headers.get("X-Operator-Token")
        results = []
        for tool, params in calls:
            if "_build" in params:
                built, build_err = preview_params(DB, params)
                if build_err:
                    self._json({"ok": False, "error": build_err}, 400)
                    return
                params = built
            result, meta = _call_tool(DB, tool, params, token)
            results.append(dict(meta, tool=tool,
                                params=_safe_params(params), result=result))
        self._json({"ok": all(c["result"].get("ok") for c in results),
                    "action": name, "count": len(results),
                    "operator": account.name if account else None, "calls": results})

    def _run(self, key: str, keyword: str | None = None, account=None) -> None:
        tail = list(COMMANDS[key])
        if keyword is not None and "--keyword" in tail:
            tail[tail.index("--keyword") + 1] = keyword
        if key == "contact_status":
            from src.dao import DAO
            with DAO(DB).connect() as conn:
                row = conn.execute(
                    "SELECT request_id FROM contact_requests ORDER BY id DESC LIMIT 1").fetchone()
            tail += ["--params", json.dumps({"request_id": row["request_id"] if row else ""})]
        env = _cli_env(self.headers.get("X-Operator-Token"))
        argv = [sys.executable, "-m", "src.main", "--db", str(DB), *tail]
        started = time.time()
        proc = subprocess.run(argv, cwd=ROOT, env=env, capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=120)
        out = proc.stdout or ""
        if key == "selftest" and out:
            lines = out.rstrip().splitlines()
            out = "\n".join(lines[-6:]) + f"\n（共 {len(lines)} 行，已折叠）"
        # 审计只记动作 / 对象 / 结果，不记关键词正文（与 settings 审计口径一致）
        if account is not None and AUTH["strict"]:
            try:
                auth_store().audit("console.run", operator=account.name,
                                   role=account.role, target=key,
                                   outcome="ok" if proc.returncode == 0 else "error")
            except Exception:
                pass
        self._json({"ok": proc.returncode == 0, "name": key,
                    "cmd": " ".join(argv[3:]), "elapsed_ms": int((time.time() - started) * 1000),
                    "exit_code": proc.returncode,
                    "stdout": out, "stderr": proc.stderr or ""})

    def _file(self, rel: str, account=None, *, raw: bool = False) -> None:
        from src import privacy
        target = (ROOT / rel).resolve()
        allowed = ((ROOT / "reports").resolve(), (ROOT / "logs").resolve())
        if not any(target == a or a in target.parents for a in allowed):
            self._json({"ok": False, "error": "只允许读取 reports/ 与 logs/ 下的文件"}, 403)
            return
        if not target.is_file():
            self._json({"ok": False, "error": "文件不存在"}, 404)
            return
        if raw:
            if account is None or getattr(account, "role", None) != "admin":
                self._json({"ok": False, "code": "AUTH_DENIED",
                            "error": "未脱敏读取只允许 admin 角色"}, 403)
                return
            try:
                auth_store().audit("privacy.view_raw", operator=account.name,
                                   role=account.role, target=("file:" + rel)[:120],
                                   detail={"via": "panel"})
            except Exception:
                pass
            self._send(200, target.read_bytes(), "text/plain; charset=utf-8")
            return
        text = target.read_text(encoding="utf-8", errors="replace")
        text = privacy.mask_file_text(text, suffix=target.suffix, names=_known_names())
        self._send(200, text.encode("utf-8"), "text/plain; charset=utf-8")

    def _detail(self, kind: str, key: str, account=None, *, raw: bool = False) -> None:
        """按需正文：`/api/draft/<id>` 与 `/api/reply/<id>`（默认脱敏，raw 仅 admin 并审计）。"""
        key = (key or "").strip()
        label = "草稿" if kind == "draft" else "回复"
        if not key or len(key) > 200:
            self._json({"ok": False, "error": f"{label} ID 为空或过长"}, 400)
            return
        if raw:
            if account is None or getattr(account, "role", None) != "admin":
                self._json({"ok": False, "code": "AUTH_DENIED",
                            "error": "未脱敏读取只允许 admin 角色"}, 403)
                return
            try:
                auth_store().audit("privacy.view_raw", operator=account.name,
                                   role=account.role, target=f"{kind}:{key}"[:120],
                                   detail={"via": "panel", "kind": kind})
            except Exception:
                pass
        item = (draft_detail if kind == "draft" else reply_detail)(key, raw=raw)
        if item is None:
            self._json({"ok": False, "error": f"{label}不存在"}, 404)
            return
        self._json({"ok": True, "raw_view": bool(raw), kind: item})


def _known_names() -> list[str]:
    """读出口兜底脱敏用的已知昵称（只用于把文本里的昵称替换成 `张*`，不返回给前端）。"""
    try:
        from src.dao import DAO
        with DAO(DB).connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT nickname FROM lead_creators "
                "WHERE nickname IS NOT NULL AND nickname <> ''").fetchall()
        return [r["nickname"] for r in rows]
    except Exception:
        return []


def _cli_env(token: str | None = None) -> dict[str, str]:
    """子进程环境：把面板的鉴权模式与会话令牌传下去（令牌走环境变量，不进命令行）。"""
    env = dict(os.environ, PYTHONIOENCODING="utf-8",
               READ_ADAPTER="fake", RSS_FILE="", RSS_FEEDS="")
    env["LEAD_AUTH"] = "strict" if AUTH["strict"] else "off"
    env.pop("LEAD_AUTH_TOKEN", None)
    if token:
        env["LEAD_AUTH_TOKEN"] = str(token)
    return env


def _safe_params(params: dict) -> dict:
    """响应里不回显草稿正文全文；只留长度与哈希供核对。"""
    out = {k: v for k, v in params.items() if k != "content"}
    if "content" in params:
        out["content_len"] = len(params["content"])
    return out


def _call_tool(db: Path, tool: str, params: dict,
               token: str | None = None) -> tuple[dict, dict]:
    """统一经注册表调用；解析 Result JSON 原样回报，不吞错误码。"""
    argv = [sys.executable, "-m", "src.main", "--db", str(db), "call", tool,
            "--params", json.dumps(params, ensure_ascii=False)]
    started = time.time()
    try:
        proc = subprocess.run(argv, cwd=ROOT, env=_cli_env(token), capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=120)
    except subprocess.TimeoutExpired:
        return ({"ok": False, "data": {}, "evidence": {},
                 "error": {"code": "TIMEOUT", "message": "工具调用超时（120s）"}},
                {"cmd": " ".join(argv[3:]), "elapsed_ms": int((time.time() - started) * 1000),
                 "exit_code": -1})
    try:
        result = json.loads(proc.stdout or "{}")
        if not isinstance(result, dict):
            raise ValueError("stdout 不是 JSON 对象")
    except (ValueError, json.JSONDecodeError):
        result = {"ok": False, "data": {}, "evidence": {},
                  "error": {"code": "BAD_OUTPUT",
                            "message": (proc.stdout or proc.stderr or "无输出")[:400]}}
    # 不把 params（含草稿正文）拼进响应里的命令回显；明细由 _safe_params 给出
    return result, {"cmd": f"{' '.join(argv[3:6])} {tool} --params <json>",
                    "elapsed_ms": int((time.time() - started) * 1000),
                    "exit_code": proc.returncode}


def _already_running(port: int) -> bool:
    """端口上若已是本面板，就不重复启动，直接打开浏览器。

    探测走无需令牌的 `/api/health`（只回 panel 名，不含任何数据），
    避免为了探活给 `/api/snapshot` 开一个免鉴权口子。
    """
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=1.5) as r:
            return r.status == 200 and "ai-lead-demo" in r.read(200).decode("utf-8", "replace")
    except Exception:
        return False


def _open_browser(url: str) -> None:
    try:
        webbrowser.open(url)
    except Exception as exc:
        print(f"  自动打开浏览器失败（{exc}），请手动访问 {url}", flush=True)


def _banner(url: str, port: int, reseeded: str | None) -> None:
    print("=" * 62, flush=True)
    print(f"  ai-lead-system · {PANEL_VERSION}", flush=True)
    print(f"  访问地址   {url}", flush=True)
    print(f"  演示库     {DB}", flush=True)
    print(f"  数据日期   {DATE}（自动取最近有报告的一天）", flush=True)
    print(f"  监听       127.0.0.1:{port}（仅本机）", flush=True)
    if reseeded:
        print(f"  数据重建   {reseeded}", flush=True)
    print("  停止       在本窗口按 Ctrl+C，或直接关闭窗口", flush=True)
    print(f"  只读命令   {len(COMMANDS)} 条白名单 CLI；零外部平台调用", flush=True)
    print(f"  写动作     {len(ACTION_SPECS)} 条，统一走注册表/guard；不含提交与发送", flush=True)
    print("  云端模型   设置页可配 DeepSeek / 硅基流动 / 自定义（OpenAI 兼容）", flush=True)
    print("             由面板代理调用；明文 API Key 不回显、不进审计", flush=True)
    print("  安全       一次性面板令牌 + 同源 Origin + JSON Content-Type + 回环 Host", flush=True)
    print("             令牌随页面下发，不打印、不落盘；换端口或重启即失效", flush=True)
    if AUTH["strict"]:
        print("  账号鉴权   已启用（strict）：进入面板需登录，写动作按角色放行", flush=True)
        print("             首个管理员：python -m src.main auth init --name admin --role admin",
              flush=True)
        print("             自助登录：面板登录框 → 会话令牌只存在浏览器 sessionStorage", flush=True)
    else:
        print("  账号鉴权   未启用（off）：写动作仍记审计，operator 为自由文本", flush=True)
        print("             启用方式：python -m src.main auth init ... 后重启面板（auto 自动升级）",
              flush=True)
    print("=" * 62, flush=True)


def main() -> int:
    ap = argparse.ArgumentParser(description="ai-lead-system 运行面板一键启动")
    ap.add_argument("port_pos", nargs="?", type=int, help="端口（位置参数，兼容旧用法）")
    ap.add_argument("--port", type=int,
                    default=int(os.environ.get("LEAD_DEMO_PORT", "8765")))
    ap.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    ap.add_argument("--reseed", action="store_true", help="重建演示库并跑完整链路后再启动")
    ap.add_argument("--auth", default=os.environ.get("LEAD_PANEL_AUTH", "auto"),
                    choices=["auto", "strict", "off"],
                    help="账号鉴权：auto（默认，库里存在启用账号就强制登录）/ strict / off")
    args = ap.parse_args()
    port = args.port_pos if args.port_pos is not None else args.port
    url = f"http://127.0.0.1:{port}"

    reseeded = None
    if args.reseed:
        sys.path.insert(0, str(DEMO))
        from seed import reseed
        reseeded = reseed(DB, DATE)
    else:
        from src.dao import DAO
        DAO(DB).init_db()  # 库被清理过时幂等重建，避免面板读空库报错

    # B 档：auto 时以「库里是否有启用账号」为界，避免演示库被锁在门外
    AUTH["mode"] = detect_auth_mode(args.auth)
    AUTH["strict"] = AUTH["mode"] == "strict"

    if _already_running(port):
        print(f"面板已在运行：{url}", flush=True)
        if not args.no_browser:
            _open_browser(url)
        return 0

    try:
        srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError as exc:
        print(f"端口 {port} 已被占用且不是本面板：{exc}", flush=True)
        print(f"换一个端口：python demo/server.py --port {port + 1}", flush=True)
        return 1

    _banner(url, port, reseeded)
    if not args.no_browser:
        threading.Timer(0.6, _open_browser, args=(url,)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n面板已停止。", flush=True)
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
