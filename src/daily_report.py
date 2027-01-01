"""P3 运营日报（方案 §9）。

只汇总本地运行态事实：不查询平台、不推断送达/已读、不虚构企业核验（#9）、
不虚构 L2 平台写结果、不把限频/采样不足折叠成线索结论（#3）、不写入凭据与原始回包（#10）。

日报是显式调用的产物，**不是第三类 cron 任务**：§6.4 明确只支持
discover / follow_up 两类调度，日报由 `report.daily` 或 CLI `daily` 触发。
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from src import errors, guard, report
from src.result import Result

DEFAULT_ROOT = report.DEFAULT_ROOT
DAILY_DIRNAME = "daily"

COLLECTION_STATUSES = ("ok", "partial", "rate_limited", "blocked", "insufficient_sample")
RUN_STATUSES = ("ok", "partial", "failed", "skipped")
CONTACT_STATES = guard.STATES
EVIDENCE_LEVELS = guard.EVIDENCE_LEVELS
FOLLOW_UP_STATES = ("pending", "done", "cancelled")
TODO_STATES = FOLLOW_UP_STATES
VERIFY_REASONS = tuple(sorted(guard.VERIFY_UNFINISHED_REASONS))
# install_declined 属于安装闸门事件，不是查询未完成原因，避免日报恒列 0 造成误导
VERIFY_QUERY_REASONS = tuple(sorted(guard.VERIFY_UNFINISHED_REASONS - {"install_declined"}))
PLATFORM_CHANNELS = ("dm", "comment")
PLATFORM_OUTCOMES = tuple(sorted(guard.PLATFORM_SEND_OUTCOMES))
PLATFORM_GAPS = ("SESSION_REQUIRED", "SIGNING_MATERIAL_MISSING",
                 "TICKET_GUARD_MISSING", "CAPABILITY_MISSING")

COLLECTION_LABELS = {
    "ok": "正常", "partial": "部分完成", "rate_limited": "限频",
    "blocked": "不可访问", "insufficient_sample": "采样不足",
}
RUN_LABELS = {"ok": "成功", "partial": "部分完成", "failed": "失败", "skipped": "未执行"}
STATE_LABELS = {
    "preview": "预览", "authorized": "已授权", "preparing": "准备中",
    "prepared": "已准备", "submitting": "提交中", "unknown": "结果不明",
    "platform_ack": "平台受理", "business_response": "业务方回应",
    "user_confirmed": "用户核实结案", "rejected": "已拒绝",
}


def daily_dir(root: str | Path | None = None) -> Path:
    base = Path(root) if root is not None else DEFAULT_ROOT
    return base / DAILY_DIRNAME


def _filled(groups: dict[str, int], keys: tuple[str, ...]) -> dict[str, int]:
    """零值也显式列出，避免把「限频」这类状态静默折叠掉。"""
    return {key: int(groups.get(key, 0)) for key in keys}


def render(date: str, snapshot: dict[str, Any]) -> str:
    leads = snapshot["leads"]
    collection = _filled(snapshot["collection"]["by_status"], COLLECTION_STATUSES)
    contacts = _filled(snapshot["contacts"]["by_state"], CONTACT_STATES)
    evidence = _filled(snapshot["contacts"]["by_evidence"], EVIDENCE_LEVELS)
    runs = _filled(snapshot["schedules"]["by_status"], RUN_STATUSES)
    tasks = _filled(snapshot["schedules"]["by_task_type"], ("discover", "follow_up"))
    follow = _filled(snapshot["follow_ups"]["by_state"], FOLLOW_UP_STATES)
    todos = _filled(snapshot["todos"]["by_state"], TODO_STATES)
    verification = snapshot.get("verification") or {"total": 0, "by_status": {}, "by_reason": {}}
    platform = snapshot.get("platform_write") or {
        "sessions": 0, "sends": 0, "l2_contacts": 0,
        "by_channel": {}, "by_outcome": {}, "by_gap": {},
    }

    lines = [
        f"# 运营日报 {date}",
        "",
        "> 仅汇总本地运行态事实；不查询平台、不推断送达/已读、不虚构企业核验。",
        "> 凭据与原始敏感回包不入报告；限频与采样不足单列，不构成线索结论。",
        "",
        "## 一、线索发现",
        "",
        f"- 当日新增潜客 {leads['new']} 条，其中合格 {leads['qualified']} 条（按首次记录日期口径）。",
        f"- 采集运行 {snapshot['collection']['total']} 轮，按状态分列：",
    ]
    lines += [f"  - {COLLECTION_LABELS[k]}（{k}）：{v}" for k, v in collection.items()]
    lines += [
        "",
        "> 限频 / 不可访问 / 采样不足分别报告，不代表线索供给结论；四项计数以线索报告为准。",
        "",
        "## 二、联络状态",
        "",
        f"- 当日新建联络请求 {snapshot['contacts']['new']} 条；下表按**当前状态**口径（非当日发生时的状态）。",
    ]
    lines += [f"  - {STATE_LABELS.get(k, k)}（{k}）：{v}" for k, v in contacts.items()]
    lines += ["", "- 证据等级分布（只能由状态推导）："]
    lines += [f"  - {k}：{v}" for k, v in evidence.items()]
    lines += [
        "",
        "> `platform_ack` 仅表示平台受理，不代表送达或回应；`unknown` 停止重发，等待核对原回执。",
        "",
        "## 三、调度与待办",
        "",
        f"- 调度运行 {snapshot['schedules']['total']} 次，按状态："
        + "、".join(f"{RUN_LABELS[k]} {v}" for k, v in runs.items()) + "。",
        "- 按任务类型："
        + "、".join(f"{k} {v}" for k, v in tasks.items())
        + "（仅两类调度，日报本身不是调度任务）。",
        f"- 当日新增待办 {snapshot['todos']['new']} 项；待办状态："
        + "、".join(f"{k} {v}" for k, v in todos.items()) + "。",
        f"- 跟进记录全量状态快照："
        + "、".join(f"{k} {v}" for k, v in follow.items())
        + f"；截至当日到期未结 {snapshot['follow_ups']['due']} 项。",
        "",
        "> 待办不等于已联络；跟进状态只由显式操作推进，不自动关闭待办、不自动创建周期任务。",
        "",
        "## 四、企业核验（#9）",
        "",
        f"- 当日核验记录 {verification['total']} 条：ok "
        f"{verification['by_status'].get('ok', 0)}、unfinished "
        f"{verification['by_status'].get('unfinished', 0)}。",
        "- 查询未完成原因分列：",
    ]
    lines += [f"  - {k}：{v}" for k, v in
              _filled(verification["by_reason"], VERIFY_QUERY_REASONS).items()]
    gates = verification.get("gate_events", {})
    lines += [
        "- 闸门事件（额度展示 / 安装同意 / 登录）："
        + "、".join(f"{k} {gates.get(k, 0)}" for k in ("quote", "install", "login")) + "。",
        "",
        "> 未完成一律不算核验成功；主体不明、无权限、额度不足、无数据分别标注。",
        "> 安装未同意属闸门事件，不计入查询未完成原因。",
        "> `--head` 只限展示行数，不能当作完整风险清单；安装同意不代表同意升级会员或购买额度。",
        "",
        "## 五、L2 平台写操作",
        "",
        f"- 已确认会话引用 {platform['sessions']} 个；当日 L2 联络请求 {platform['l2_contacts']} 条；"
        f"当日发送事件 {platform['sends']} 次。",
        "- 按通道分列："
        + "、".join(f"{k} {v}" for k, v in
                   _filled(platform["by_channel"], PLATFORM_CHANNELS).items()) + "。",
        "- 按适配器结果分列（零值也列出，不折叠）：",
    ]
    lines += [f"  - {k}：{v}" for k, v in
              _filled(platform["by_outcome"], PLATFORM_OUTCOMES).items()]
    lines += ["- 会话闸门缺口分列（不属于线索结论）："]
    lines += [f"  - {k}：{v}" for k, v in
              _filled(platform["by_gap"], PLATFORM_GAPS).items()]
    lines += [
        "",
        "> `accepted` / `platform_ack` 仅表示平台受理，**不代表送达、已读或回应**；Relay 只算签名，平台请求由客户端发出。",
        "> 验证码、限频、账号限制、连接异常按工具返回停止，**不自动解验证码、不换账号或渠道重试**；`unknown` 停止重发。",
        "> 会话与签名材料只登记引用名；凭据与原始敏感回包不入报告。未接入组合显式报告能力缺口，不改走浏览器补造。",
        "",
    ]
    return "\n".join(lines)


def write_daily(dao: Any, *, date: str | None = None,
                root: str | Path | None = None) -> Result:
    """聚合并落盘 `reports/daily/YYYY-MM-DD.md`；返回 md_path 与快照。"""
    try:
        day = guard.parse_date(date or datetime.now().strftime(guard.DAILY_DATE_FORMAT))
    except guard.GuardError as exc:
        return Result.failure(exc.code, exc.message)
    try:
        snapshot = dao.daily_snapshot(day)
        directory = daily_dir(root)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{day}.md"
        path.write_text(render(day, snapshot), encoding="utf-8")
    except Exception as exc:
        return Result.failure(errors.DB_ERROR, f"日报生成失败：{type(exc).__name__}: {exc}")
    return Result.success(
        {"date": day, "md_path": str(path), "snapshot": snapshot},
        evidence={"captured_at": datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S"),
                  "source": "daily_report.write_daily",
                  "note": "只汇总本地事实；日报由显式调用触发，不新增调度"},
    )
