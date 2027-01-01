"""第 2 步：指标与周报（只聚合本地事实，不推断因果）。

口径：

- 周 = ISO 周（周一 ~ 周日），周标识 `YYYY-Www`（如 `2027-W01`），文件落
  `reports/weekly/<周标识>.md`；`--week` 支持 `YYYY-Www` / `YYYY-MM-DD` / `last`，
  缺省为当前周（未结束的周在报告里显式标注「部分周」）；
- 中位数 / 平均 / 比率在 `build_snapshot()` 里显式计算：**样本为 0 记 None**，
  报告显示「无样本」，绝不用 0 代替，也不外推；
- 只读本地库与 `reports/`：不查询平台、不推断送达或已读、不做因果或经营预测；
- 报告只写聚合数字，不写线索昵称 / 邮箱 / 正文等 PII；
- 周报是显式调用产物（`report.weekly` / `weekly` CLI），**不是第三类调度**。
"""
from __future__ import annotations

import re
import statistics
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from src import errors, guard, report
from src.result import Result

DEFAULT_ROOT = report.DEFAULT_ROOT
WEEKLY_DIRNAME = "weekly"
_WEEK_RE = re.compile(r"^(\d{4})-W(\d{2})$")
OUTCOMES = ("opportunity", "won", "lost")
REPLY_MATCH = ("matched", "unmatched", "ambiguous")
INTENTS = ("positive", "neutral", "negative", "unsubscribe", "auto_reply", "unknown")
GRADES = ("A", "B", "C", "D")


def weekly_dir(root: str | Path | None = None) -> Path:
    base = Path(root) if root is not None else DEFAULT_ROOT
    return base / WEEKLY_DIRNAME


def parse_week(value: str | None, *, now: datetime | None = None) -> tuple[date, date, str]:
    """返回 `(周一, 周日, 'YYYY-Www')`；坏参数抛 `guard.GuardError` / `ValueError`。"""
    today = (now or datetime.now()).date()
    text = "" if value is None else str(value).strip()
    if not text:
        day = today
    elif text.lower() in ("last", "prev", "previous"):
        day = today - timedelta(days=7)
    else:
        matched = _WEEK_RE.match(text)
        if matched:
            year, week = int(matched.group(1)), int(matched.group(2))
            try:
                day = date.fromisocalendar(year, week, 1)
            except ValueError as exc:
                raise guard.GuardError(errors.INVALID_PARAMS,
                                       f"周参数不合法（ISO 周）：{text}") from exc
        else:
            day = date.fromisoformat(guard.parse_date(text))
    monday = day - timedelta(days=day.weekday())
    sunday = monday + timedelta(days=6)
    iso = monday.isocalendar()
    return monday, sunday, f"{iso.year}-W{iso.week:02d}"


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    return round(float(statistics.median(values)), 1)


def _rate(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 4) if denominator else None


def _filled(groups: dict[str, int], keys: tuple[str, ...]) -> dict[str, int]:
    """零值也显式列出，避免把「unmatched」这类状态静默折叠掉。"""
    out = {key: int(groups.get(key, 0)) for key in keys}
    for key, value in groups.items():
        if key not in out:
            out[str(key)] = int(value)
    return out


def build_snapshot(raw: dict[str, Any], *, start_day: str, end_day: str) -> dict[str, Any]:
    """把 `DAO.weekly_snapshot()` 的原始聚合算成报告用的确定性快照。"""
    leads_raw = raw["leads"]
    scores_week = [float(s) for s in leads_raw["scores_week"] if s is not None]
    scores_all = [float(s) for s in leads_raw["scores_cumulative"] if s is not None]
    raw_hours = [float(h) for h in raw["contacts"]["first_contact_hours"] if h is not None]
    # 授权时间早于线索入库属于先后矛盾，单列计数、不计入平均（不悄悄吞掉也不改数）
    hours = [h for h in raw_hours if h >= 0]
    negative_hours = len(raw_hours) - len(hours)

    by_match: dict[str, int] = {}
    by_intent: dict[str, int] = {}
    for row in raw["replies"]["by_match_intent"]:
        by_match[str(row["match_status"])] = by_match.get(str(row["match_status"]), 0) + int(row["n"])
        by_intent[str(row["intent"])] = by_intent.get(str(row["intent"]), 0) + int(row["n"])
    by_match = _filled(by_match, REPLY_MATCH)
    by_intent = _filled(by_intent, INTENTS)

    outcomes = raw["conversions"]["by_outcome"]
    by_outcome = {name: int(outcomes.get(name, {}).get("n", 0)) for name in OUTCOMES}
    won_amount = round(float(outcomes.get("won", {}).get("amount", 0.0) or 0.0), 2)
    won_missing = int(outcomes.get("won", {}).get("missing", 0))
    a_grade = raw["conversions"]["a_grade"]
    a_total = sum(int(v) for v in a_grade.values())
    a_won = int(a_grade.get("won", 0))
    current_a = raw["current_a"]

    return {
        "range": {"start": start_day, "end": end_day},
        "leads": {
            "new": int(leads_raw["new"]),
            "qualified_new": int(leads_raw["qualified_new"]),
            "scored_in_week": len(scores_week),
            "score_median_week": _median(scores_week),
            "scored_cumulative": len(scores_all),
            "score_median_cumulative": _median(scores_all),
            "grade_counts": _filled(leads_raw["grade_counts"], GRADES),
            "unscored_qualified": int(leads_raw["unscored_qualified"]),
        },
        "contacts": {
            "created": int(raw["contacts"]["created"]),
            "authorized": int(raw["contacts"]["authorized"]),
            "submitted": int(raw["contacts"]["submitted"]),
            "by_state": dict(raw["contacts"]["by_state"]),
            "first_contact": {
                "samples": len(hours),
                "avg_hours": round(sum(hours) / len(hours), 1) if hours else None,
                "excluded_negative": negative_hours,
            },
        },
        "replies": {
            "total": sum(by_match.values()),
            "by_match": by_match,
            "by_intent": by_intent,
            "rate": {
                "numerator": int(raw["reply_rate"]["numerator"]),
                "denominator": int(raw["reply_rate"]["denominator"]),
                "rate": _rate(int(raw["reply_rate"]["numerator"]),
                              int(raw["reply_rate"]["denominator"])),
            },
        },
        "conversions": {
            "total": sum(by_outcome.values()),
            "by_outcome": by_outcome,
            "won_amount": won_amount,
            "won_amount_missing": won_missing,
            "a_grade": {"total": a_total, "won": a_won, "rate": _rate(a_won, a_total)},
            "current_a": {
                "leads": int(current_a["leads"]),
                "won": int(current_a["won"]),
                "rate": _rate(int(current_a["won"]), int(current_a["leads"])),
            },
        },
    }


def _pct(rate: float | None) -> str:
    return "无样本" if rate is None else f"{rate * 100:.1f}%"


def _num(value: float | None) -> str:
    return "无样本" if value is None else f"{value:g}"


def _pairs(counts: dict[str, int]) -> str:
    return "、".join(f"{key} {value}" for key, value in counts.items()) or "无"


def render(week_id: str, start: date, end: date, snapshot: dict[str, Any], *,
           partial: bool = False, generated_at: datetime | None = None) -> str:
    leads = snapshot["leads"]
    contacts = snapshot["contacts"]
    replies = snapshot["replies"]
    conversions = snapshot["conversions"]
    first = contacts["first_contact"]
    reply_rate = replies["rate"]
    a_grade = conversions["a_grade"]
    current_a = conversions["current_a"]
    stamp = (generated_at or datetime.now()).strftime("%Y-%m-%d %H:%M")
    first_notes: list[str] = []
    if first.get("excluded_negative"):
        first_notes.append(
            f"- 另有 {first['excluded_negative']} 条样本的授权时间早于线索入库，已排除、不计入平均"
            "（先后矛盾，建议核对时间口径）。")

    lines = [
        f"# 运营周报 {week_id}（{start.isoformat()} ~ {end.isoformat()}）",
        "",
        "> 仅聚合本地运行态事实（score / contact_requests / inbound_replies / conversions）；"
        "不查询平台、不推断因果或经营预测。",
    ]
    if partial:
        lines.append(f"> 本周尚未结束（生成于 {stamp}），以下为截至生成时点的部分周数据。")
    lines += [
        "",
        "## 一、线索与评分",
        "",
        f"- 本周新增线索 {leads['new']} 条，其中合格（qualified=1）{leads['qualified_new']} 条。",
        f"- 本周完成评分 {leads['scored_in_week']} 条，评分中位数：{_num(leads['score_median_week'])}；"
        f"累计已评分 {leads['scored_cumulative']} 条，中位数：{_num(leads['score_median_cumulative'])}。",
        "- 累计评分档位分布：" + " · ".join(
            f"{grade} {leads['grade_counts'].get(grade, 0)}" for grade in GRADES) + "。",
        f"- 截至生成时：合格线索中仍未评分 {leads['unscored_qualified']} 条（按当前状态口径）。",
        "",
        "> 中位数：偶数样本取中间两数平均；样本为 0 记「无样本」，不以 0 代替。",
        "",
        "## 二、联络",
        "",
        f"- 本周新建联络请求 {contacts['created']} 条；其中本周已授权 {contacts['authorized']} 条、"
        f"已提交 {contacts['submitted']} 条。",
        f"- 本周新建请求的当前状态（按当前状态口径，非发生时的状态）：{_pairs(contacts['by_state'])}。",
        f"- 平均首次联络时长："
        + ("无样本" if first["avg_hours"] is None else f"{first['avg_hours']:g} 小时")
        + f"（样本 {first['samples']} 条；"
        "口径：本周首次授权的请求所对应线索，从入库到首次授权的小时数）。",
        *first_notes,
        "",
        "> 授权 ≠ 提交；提交 ≠ 送达；`platform_ack` 只代表平台受理，不代表送达、已读或回应。",
        "",
        "## 三、回复",
        "",
        f"- 本周收到回复 {replies['total']} 条："
        + " · ".join(f"{name} {replies['by_match'].get(name, 0)}" for name in REPLY_MATCH) + "。",
        "- 意图分布：" + " · ".join(
            f"{name} {replies['by_intent'].get(name, 0)}" for name in INTENTS) + "。",
        f"- 回复率：{reply_rate['numerator']}/{reply_rate['denominator']} = {_pct(reply_rate['rate'])}"
        "（口径：本周已提交的请求中，截至生成时点已有至少一条匹配回复的比例）。",
        "",
        "> 只按本地 `inbound_replies` 计数；未匹配 / 歧义的回复不计入回复率分子。",
        "",
        "## 四、转化",
        "",
        f"- 本周登记转化 {conversions['total']} 条："
        + " · ".join(f"{name} {conversions['by_outcome'].get(name, 0)}" for name in OUTCOMES)
        + f"；成交金额合计 ¥{conversions['won_amount']:.2f}（其中 amount 缺失 "
        f"{conversions['won_amount_missing']} 条）。",
        f"- A 档转化率（本周登记转化，grade_at_record=A）：成交 {a_grade['won']}/{a_grade['total']}"
        f" = {_pct(a_grade['rate'])}。",
        f"- 参考（当前档位口径）：当前 A 档线索 {current_a['leads']} 条，其中已有 won 转化 "
        f"{current_a['won']} 条（{_pct(current_a['rate'])}）。",
        "",
        "> 转化按登记时的档位快照（grade_at_record）统计，不随重评分回改；"
        "金额只汇总已登记的 amount。",
        "",
        "## 五、口径说明",
        "",
        "- 周区间按 ISO 周（周一至周日），周标识与文件名 `YYYY-Www` 一致。",
        "- 所有比率均显式列出分子 / 分母与样本数；样本不足只报计数，不推断因果、不构成预测。",
        "- 数据来源仅限本地库与 `reports/`；不写线索昵称 / 邮箱 / 正文等 PII。",
        "",
    ]
    return "\n".join(lines)


def write_weekly(dao: Any, *, week: str | None = None,
                 root: str | Path | None = None,
                 now: datetime | None = None) -> Result:
    """聚合并落盘 `reports/weekly/YYYY-Www.md`；返回 md_path 与快照。"""
    stamp = now or datetime.now()
    try:
        start, end, week_id = parse_week(week, now=stamp)
    except guard.GuardError as exc:
        return Result.failure(exc.code, exc.message)
    except (ValueError, TypeError):
        return Result.failure(errors.INVALID_PARAMS, f"周参数不合法：{week}")
    try:
        raw = dao.weekly_snapshot(start.isoformat(), end.isoformat())
        snapshot = build_snapshot(raw, start_day=start.isoformat(), end_day=end.isoformat())
        partial = end > stamp.date()
        directory = weekly_dir(root)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{week_id}.md"
        path.write_text(
            render(week_id, start, end, snapshot, partial=partial, generated_at=stamp),
            encoding="utf-8")
    except Exception as exc:
        return Result.failure(errors.DB_ERROR, f"周报生成失败：{type(exc).__name__}: {exc}")
    return Result.success(
        {"week": week_id, "start": start.isoformat(), "end": end.isoformat(),
         "partial": partial, "md_path": str(path), "snapshot": snapshot},
        evidence={"captured_at": stamp.astimezone().strftime("%Y-%m-%d %H:%M:%S"),
                  "source": "metrics.write_weekly",
                  "note": "只聚合本地事实；周报由显式调用触发，不新增调度"})


def latest_weekly(root: str | Path | None = None) -> str | None:
    """最近一份周报的 md 路径（供通知摘要引用）；没有则 None，不抛异常。"""
    try:
        files = sorted(p for p in weekly_dir(root).glob("*.md") if p.is_file())
    except OSError:
        return None
    return str(files[-1]) if files else None
