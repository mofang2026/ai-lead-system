"""只读一致性巡检：把面板「数据健康」的业务 13 项检查固化成可当门禁的 CLI，
另加趋势阈值 2 项（`trend-unscored` / `backlog-overdue`，第 2 步）与账号 / 权限 3 项
（`auth-perm` / `auth-no-admin` / `auth-denied`，无账号表时以 `auth-schema` 占位），共 18 项。

设计口径（业务 13 项与 demo/index.html 的巡检一一对应；趋势 2 项与账号 3 项只在 CLI 门禁跑）：

- **只读**：只调用 `DAO` 的读方法 + 扫 `reports/` 目录，不写库、不调外部平台；
- **确定性**：每项都是"该有的没有 / 状态与证据矛盾 / 长期积压"的硬比对，不做推断打分；
- **可门禁**：`gate_failed()` 只看 level，`--fail-on error` 时 error 即失败，便于 CI 红灯。

新增检查项只需在 `run_checks()` 里 `add(...)` 一条，并在 `tests/test_health_gate.py`
补一条"构造脏数据 → 必须报 error"的用例。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LEVELS = ("error", "warn", "info", "ok")
LEVEL_LABEL = {"error": "异常", "warn": "注意", "info": "提示", "ok": "正常"}
_STALE_DRAFT_DAYS = 3
_STALE_REPORT_DAYS = 2
# 第 2 步：趋势阈值。连续两轮巡检同一个问题未清 → 升级；积压超期 → 提醒。
_UNSCORED_STREAK = 2
_OVERDUE_UNKNOWN_DAYS = 3
_OVERDUE_TODO_DAYS = 7
_OVERDUE_HOT_DAYS = 7


@dataclass(frozen=True)
class Finding:
    label: str
    detail: str = ""


@dataclass
class Check:
    code: str
    level: str
    title: str
    why: str
    items: list[Finding] = field(default_factory=list)


def _parse_ts(value: object) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _days_since(value: object, now: datetime) -> float | None:
    ts = _parse_ts(value)
    return None if ts is None else (now - ts).total_seconds() / 86400.0


def latest_report_date(report_root: str | Path | None = None) -> date | None:
    """`reports/<YYYY-MM-DD>/` 里最新的一天；没有就返回 None。"""
    root = Path(report_root) if report_root else PROJECT_ROOT / "reports"
    if not root.is_dir():
        return None
    days: list[date] = []
    for entry in root.iterdir():
        if entry.is_dir() and re.fullmatch(r"\d{4}-\d{2}-\d{2}", entry.name):
            try:
                days.append(date.fromisoformat(entry.name))
            except ValueError:
                continue
    return max(days) if days else None


def run_checks(dao, *, report_root: str | Path | None = None,
               now: datetime | None = None) -> list[Check]:
    """跑完全部巡检项；顺序固定，便于 diff 与 CI 断言。"""
    now = now or datetime.now()
    leads = dao.list_leads(limit=1000)
    drafts = dao.list_drafts()
    requests = dao.list_contact_requests(limit=2000)
    replies = dao.list_replies()
    conversions = dao.list_conversions()
    schedules = dao.list_schedules()

    checks: list[Check] = []

    def add(code: str, level: str, title: str, why: str,
            items: list[Finding] | None = None) -> None:
        checks.append(Check(code, level, title, why, items or []))

    def lead_label(lead: dict) -> Finding:
        return Finding(f"#{lead['id']} {lead.get('nickname') or lead.get('creator_id')}",
                       f"stage={lead.get('stage') or 'new'}")

    # 1. 阶段推进与转化证据是否自洽
    won_without = [l for l in leads if (l.get("stage") == "won")
                   and not any(c.get("lead_id") == l["id"] and c.get("outcome") == "won"
                               for c in conversions)]
    add("won-no-conv", "error" if won_without else "ok",
        "成交阶段与转化登记一致",
        "stage=won 但 conversions 里没有对应 won 记录：阶段被推进却没有成交证据。",
        [lead_label(l) for l in won_without])

    # 2. 合格线索是否都已评分
    unscored = [l for l in leads if l.get("qualified") and not l.get("scored_at")]
    add("unscored", "warn" if unscored else "ok",
        "合格线索的评分覆盖",
        "qualified=1 但 scored_at 为空：未评分，不应据此排序或生成草稿。",
        [lead_label(l) for l in unscored])

    # 3. 分数是否可追溯
    no_reason = [l for l in leads if (l.get("score") or 0) > 0 and not l.get("score_reason")]
    add("no-reason", "warn" if no_reason else "ok",
        "分数的可追溯性",
        "score>0 但 score_reason 为空：分数不可复核，建议重跑 lead.score。",
        [Finding(f"#{l['id']} {l.get('nickname') or l.get('creator_id')}",
                 f"score={l.get('score')} · 无 score_reason") for l in no_reason])

    # 4. 高优线索是否进入处理
    hot_idle = [l for l in leads if l.get("grade") in ("A", "B")
                and (l.get("stage") or "new") in ("new", "scored")]
    add("hot-idle", "info" if hot_idle else "ok",
        "高优线索的处理进度",
        "A/B 档仍停在 new / scored：可再生待审草稿，但审核与授权仍需人工。",
        [Finding(f"#{l['id']} {l.get('nickname') or l.get('creator_id')}",
                 f"{l.get('grade')} 档 · stage={l.get('stage') or 'new'}") for l in hot_idle])

    # 5. 已审核草稿是否已过授权闸门
    approved_no_req = [d for d in drafts if d.get("review_state") == "approved"
                       and not any(r.get("draft_id") == d.get("draft_id") for r in requests)]
    add("approved-no-req", "info" if approved_no_req else "ok",
        "已审核草稿的授权状态",
        "review_state=approved 但没有 contact_requests：停在审核与授权之间，还没有预览。",
        [Finding(str(d.get("draft_id")), f"lead#{d.get('lead_id')} · approved") for d in approved_no_req])

    # 6. 待审草稿是否积压
    stale = []
    for d in drafts:
        if d.get("review_state") != "pending":
            continue
        age = _days_since(d.get("created_at"), now)
        if age is not None and age > _STALE_DRAFT_DAYS:
            stale.append(Finding(str(d.get("draft_id")), f"pending {age:.0f} 天"))
    add("stale-drafts", "warn" if stale else "ok",
        "待审草稿积压",
        f"pending 超过 {_STALE_DRAFT_DAYS} 天：审核积压会让草稿过期，建议当轮清空。", stale)

    # 7. 回复匹配后状态是否推进（由 record_reply 同事务推进，不一致即为异常）
    by_request = {r.get("request_id"): r for r in requests}
    stuck = []
    for reply in replies:
        if reply.get("match_status") != "matched" or not reply.get("request_id"):
            continue
        request = by_request.get(reply["request_id"]) or {}
        if request.get("state") == "platform_ack":
            stuck.append(Finding(str(reply.get("reply_id")),
                                 f"{reply['request_id']} 仍 platform_ack"))
    add("reply-not-advanced", "error" if stuck else "ok",
        "回复匹配后的状态推进",
        "回复已唯一匹配，但请求仍停在 platform_ack：回执驱动的推进缺失。", stuck)

    # 8. 等待真实回执（提示，不阻断）
    waiting = [r for r in requests if r.get("state") == "platform_ack"]
    add("waiting", "info" if waiting else "ok",
        "等待真实回执",
        "platform_ack 只代表平台受理；未收到回执前不推进、不重发。",
        [Finding(str(r.get("request_id")), "platform_ack") for r in waiting])

    # 9. unknown 停止态是否已核对
    unknown = [r for r in requests if r.get("state") == "unknown"]
    add("unknown", "warn" if unknown else "ok",
        "unknown 停止态已人工核对",
        "unknown 必须核对原回执；禁止换编号 / 渠道 / 账号重发。",
        [Finding(str(r.get("request_id")), "unknown") for r in unknown])

    # 10. 成交金额是否登记
    no_amount = [c for c in conversions
                 if c.get("outcome") == "won" and c.get("amount") is None]
    add("won-no-amount", "warn" if no_amount else "ok",
        "成交金额已登记",
        "outcome=won 但 amount 为空：金额缺口，影响客单与转化口径。",
        [Finding(str(c.get("conversion_id")), f"lead#{c.get('lead_id')} · won") for c in no_amount])

    # 11. 线索发现报告是否新鲜
    last = latest_report_date(report_root)
    last_days = (now.date() - last).days if last else None
    stale_report = last is None or (last_days or 0) > _STALE_REPORT_DAYS
    add("stale-report", "warn" if stale_report else "ok",
        "线索发现报告是新的",
        f"reports/ 里最近一份发现报告超过 {_STALE_REPORT_DAYS} 天：采集或调度可能没跑。",
        [Finding(f"最后一份 {last.isoformat()}",
                 f"{last_days} 天前" if last_days is not None else "无报告")] if last else [])

    # 12. 调度是否登记
    add("no-schedule", "warn" if not schedules else "ok",
        "调度已登记",
        "schedules 为空：只能手动跑，日更会断。",
        [Finding(f"{s.get('task_type')} {s.get('cron_expr')}", str(s.get("scope") or "")) for s in schedules])

    # 13. 保留期：超期派生文件与超期回复正文（只统计，不删除；按需显式 prune --apply）
    from src import privacy as privacy_module
    base = Path(report_root).parent if report_root else PROJECT_ROOT
    overdue = privacy_module.overdue_summary(
        base, report_root=report_root, now=now,
        db_path=getattr(dao, "db_path", None))
    overdue_items: list[Finding] = []
    if overdue["reports"]:
        overdue_items.append(Finding(
            f"reports 超期 {overdue['reports']} 个文件", f"超过 {overdue['keep_days']} 天"))
    if overdue["backups"]:
        overdue_items.append(Finding(
            f"backups 超期 {overdue['backups']} 个目录", f"超过 {overdue['keep_days']} 天"))
    if overdue.get("replies"):
        overdue_items.append(Finding(
            f"inbound_replies 超期 {overdue['replies']} 行回复正文",
            f"超过 {overdue['keep_days']} 天（prune --apply 抹为 [已删除]，保留 body_hash）"))
    add("retention-overdue", "warn" if overdue_items else "ok",
        "保留期清理（派生文件与回复正文）",
        f"reports/、backups/ 或 inbound_replies 存在超过 {overdue['keep_days']} 天的数据："
        "派生数据无保留期会膨胀，按需执行 prune --apply（默认 dry-run）。", overdue_items)

    # 14–15. 趋势阈值：连续两轮未清 / 积压超期（第 2 步）
    _trend_checks(dao, add, report_root, now, leads, requests)

    # 16–18. B 档账号 / 角色 / 审计
    _auth_checks(dao, add, now)
    return checks


def _health_history(report_root: str | Path | None) -> list[dict]:
    """读取 discover 收尾写下的巡检报告（reports/health/discover-*.json），按时间升序。

    只读已有报告文件，不新增状态存储；文件缺失/损坏直接跳过（新库上趋势项判 ok）。
    """
    base = Path(report_root) if report_root else PROJECT_ROOT / "reports"
    directory = base / "health"
    if not directory.is_dir():
        return []
    history: list[dict] = []
    for path in directory.glob("discover-*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        failing: dict[str, dict] = {}
        for item in data.get("failing") or []:
            if isinstance(item, dict) and item.get("code"):
                failing[str(item["code"])] = item
        history.append({"file": path.name, "at": str(data.get("scheduled_at") or ""),
                        "run_id": data.get("run_id"), "failing": failing})
    history.sort(key=lambda h: (h["at"], h["file"]))
    return history


def _trend_checks(dao, add, report_root: str | Path | None, now: datetime,
                  leads: list[dict], requests: list[dict]) -> None:
    """趋势阈值（只读）：连续两轮未清 → 升级；积压超期 → 提醒。

    - `trend-unscored`：最近两轮巡检都命中 `unscored` → error（单轮仍由 unscored 报 warn）；
    - `backlog-overdue`：unknown 超期 / 待办到期超期 / A·B 档评分后长期未处理 → warn。
    """
    history = _health_history(report_root)
    recent = history[-_UNSCORED_STREAK:]
    hits = [h for h in recent if "unscored" in h["failing"]]
    persistent = len(recent) >= _UNSCORED_STREAK and len(hits) == _UNSCORED_STREAK
    add("trend-unscored", "error" if persistent else "ok",
        "未评分线索的连续趋势",
        f"连续 {_UNSCORED_STREAK} 轮巡检都命中 unscored：未评分从单次提醒升级为持续积压，"
        "先补评分（lead.score），再继续排期或生成草稿。",
        [Finding(str(h["file"]),
                 f"unscored {int(h['failing']['unscored'].get('count') or 0)} 条")
         for h in hits] if persistent else [])

    overdue: list[Finding] = []
    for request in requests:
        if request.get("state") != "unknown":
            continue
        age = _days_since(request.get("updated_at") or request.get("created_at"), now)
        if age is not None and age > _OVERDUE_UNKNOWN_DAYS:
            overdue.append(Finding(str(request.get("request_id")),
                                   f"unknown {age:.0f} 天未核对"))
    for todo in dao.list_todos():
        if todo.get("state") != "pending":
            continue
        due = _parse_ts(todo.get("due_at"))
        if due is None:
            continue
        days = (now - due).total_seconds() / 86400.0
        if days > _OVERDUE_TODO_DAYS:
            overdue.append(Finding(f"待办#{todo.get('id')}", f"到期已超 {days:.0f} 天未结"))
    for lead in leads:
        if lead.get("grade") not in ("A", "B"):
            continue
        if (lead.get("stage") or "new") not in ("new", "scored"):
            continue
        age = _days_since(lead.get("scored_at"), now)
        if age is not None and age > _OVERDUE_HOT_DAYS:
            overdue.append(Finding(
                f"#{lead['id']} {lead.get('nickname') or lead.get('creator_id')}",
                f"{lead.get('grade')} 档 scored 后 {age:.0f} 天仍停在 stage={lead.get('stage') or 'new'}"))
    add("backlog-overdue", "warn" if overdue else "ok",
        "积压超期",
        f"unknown 超过 {_OVERDUE_UNKNOWN_DAYS} 天未核对 / 待办到期超过 {_OVERDUE_TODO_DAYS} 天未结 / "
        f"A·B 档线索评分后超过 {_OVERDUE_HOT_DAYS} 天仍停在 new·scored：积压已超期，需人工清零。",
        overdue)


def _auth_checks(dao, add, now: datetime) -> None:
    """账号体系的硬比对：别把自己锁在门外，也别让越权尝试静默堆积。

    库还没跑迁移 008 时（旧库）只在账号表检查上给提示，不制造假异常；
    `auth-perm` 是代码层约束（写工具必须声明权限点），与库状态无关，始终检查。
    """
    from src.adapters.fake import FakeReadAdapter
    from src import auth as auth_module
    from src.registry import build_registry

    # 写工具 → 权限点：缺声明会被兜底权限放行，属于必须先拦的 error
    registry = build_registry(dao, FakeReadAdapter())
    missing_perm = auth_module.unmapped_write_tools(registry.spec(n) for n in registry.names)
    add("auth-perm", "error" if missing_perm else "ok",
        "写工具的权限声明",
        "写工具没在 TOOL_PERMISSIONS 声明权限点：会按兜底权限放行，新增写工具必须先声明。",
        [Finding(name, "未声明权限点") for name in missing_perm])

    store = auth_module.AuthStore(dao.db_path)
    if not auth_module.audit_ready(store):
        add("auth-schema", "info", "账号表尚未创建",
            "库还没跑迁移 008：写动作仍按自由文本 operator 记录，升级后才有账号与角色。")
        return

    operators = store.list_operators()
    active = [o for o in operators if o.get("status") == "active"]
    admins = [o for o in active if o.get("role") == "admin"]
    if active and not admins:
        add("auth-no-admin", "error", "至少保留一个可用管理员",
            "有启用账号但没有启用 admin：无法再授权新账号或改角色，会把自己锁在门外。",
            [Finding(o["name"], o["role"]) for o in active])
    else:
        add("auth-no-admin", "ok", "至少保留一个可用管理员",
            "启用账号里存在 admin，角色变更与账号管理仍可进行。",
            [Finding(o["name"], o["role"]) for o in admins])

    since = (now - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
    denied = store.denied_since(since)
    add("auth-denied", "warn" if len(denied) >= 5 else "ok",
        "24 小时内的越权尝试",
        "denied 累计 ≥5 次：要么角色配错让人干不了活，要么有人在试越权，需人工核对审计。",
        [Finding(f"{d['at']} {d['operator'] or '-'}", f"{d['action']} → {d['error_code']}")
         for d in denied[:10]])



def summarize(checks: list[Check]) -> dict[str, int]:
    summary = {level: 0 for level in LEVELS}
    for check in checks:
        summary[check.level] = summary.get(check.level, 0) + 1
    summary["items"] = sum(len(c.items) for c in checks)
    summary["total"] = len(checks)
    return summary


def gate_failed(checks: list[Check], fail_on: str = "error") -> bool:
    if fail_on == "none":
        return False
    blocking = {"error"} if fail_on == "error" else {"error", "warn"}
    return any(c.level in blocking for c in checks)


def as_dict(checks: list[Check], *, fail_on: str, failed: bool) -> dict:
    return {
        "ok": not failed,
        "fail_on": fail_on,
        "summary": summarize(checks),
        "checks": [
            {"code": c.code, "level": c.level, "title": c.title, "why": c.why,
             "items": [{"label": i.label, "detail": i.detail} for i in c.items]}
            for c in checks
        ],
    }


def render(checks: list[Check], *, db: str, fail_on: str, failed: bool,
           now: datetime | None = None) -> str:
    """人读版：一项一行，异常/注意打印明细（最多 10 条，其余折叠成计数）。"""
    stamp = (now or datetime.now()).strftime("%Y-%m-%d %H:%M")
    summary = summarize(checks)
    lines = [f"一致性巡检 · db={db} · 日期 {stamp}", ""]
    for check in checks:
        lines.append(f"[{LEVEL_LABEL.get(check.level, check.level)}] {check.title}"
                     f"（{len(check.items)}）")
        if check.level != "ok" and check.items:
            for item in check.items[:10]:
                detail = f" · {item.detail}" if item.detail else ""
                lines.append(f"    - {item.label}{detail}")
            if len(check.items) > 10:
                lines.append(f"    … 还有 {len(check.items) - 10} 条")
    lines += [
        "",
        f"汇总：{summary['total']} 项 · 异常 {summary['error']} · 注意 {summary['warn']}"
        f" · 提示 {summary['info']} · 正常 {summary['ok']} · 明细 {summary['items']} 条",
        f"门禁：--fail-on {fail_on} → {'FAIL' if failed else 'PASS'}",
    ]
    return "\n".join(lines)
