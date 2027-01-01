"""线索报告模板与落盘（方案 §6.1）。

四项计数：探索量 / 匹配量 / 跳过量 / 不可核实量。
采集状态单列，不构成线索结论；报告不出现「无潜客」式结论。
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from src.result import Result

DEFAULT_ROOT = Path(__file__).resolve().parent.parent / "reports"
COUNT_KEYS = ("explored", "matched", "skipped", "unverifiable")
COUNT_LABELS = {"explored": "探索量", "matched": "匹配量",
                "skipped": "跳过量", "unverifiable": "不可核实量"}


@dataclass
class Report:
    date: str
    scope: dict[str, Any]
    counts: dict[str, int] = field(default_factory=lambda: dict.fromkeys(COUNT_KEYS, 0))
    by_strategy: dict[str, dict[str, Any]] = field(default_factory=dict)
    collection_status: list[dict[str, Any]] = field(default_factory=list)
    leads: list[dict[str, Any]] = field(default_factory=list)
    pending_verification: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    # W3：评分汇总（score_version / scored / by_grade / degraded / failed…）；只读事实，不授权
    scoring: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "date": self.date,
            "scope": self.scope,
            "counts": self.counts,
            "by_strategy": self.by_strategy,
            "collection_status": self.collection_status,
            "leads": self.leads,
            "pending_verification": self.pending_verification,
            "notes": self.notes,
            "scoring": self.scoring,
        }

    def to_markdown(self) -> str:
        lines = [f"# 线索报告 {self.date}", "", "## 范围", "", "| 项 | 值 |", "|---|---|"]
        for key, value in self.scope.items():
            lines.append(f"| {key} | {value} |")
        lines += ["", "## 四项计数", "",
                  "| " + " | ".join(COUNT_LABELS[k] for k in COUNT_KEYS) + " |",
                  "|" + "---|" * len(COUNT_KEYS)]
        lines.append("| " + " | ".join(str(self.counts.get(k, 0)) for k in COUNT_KEYS) + " |")

        lines += ["", "## 按策略分样本", "",
                  "| 策略 | 探索量 | 匹配量 | 跳过量 | 不可核实量 | 分析作品数 | 读取评论数 |",
                  "|---|---|---|---|---|---|---|"]
        for name, sample in self.by_strategy.items():
            lines.append("| " + " | ".join([
                name,
                str(sample.get("explored", 0)), str(sample.get("matched", 0)),
                str(sample.get("skipped", 0)), str(sample.get("unverifiable", 0)),
                str(sample.get("works_analyzed", 0)), str(sample.get("comments_read", 0)),
            ]) + " |")

        lines += ["", "## 采集状态", "", "| 平台 | 策略 | 状态 | 错误码 |", "|---|---|---|---|"]
        if self.collection_status:
            for item in self.collection_status:
                lines.append("| " + " | ".join(str(item.get(k) or "—") for k in
                                               ("platform", "strategy", "status", "error_code")) + " |")
        else:
            lines.append("| — | — | 无采集异常 | — |")
        lines += ["", "> 采集状态为运行事实，不构成线索结论；限频、不可访问与采样不足需分别复核。", ""]

        lines += ["## 线索", ""]
        if self.leads:
            for i, lead in enumerate(self.leads, 1):
                lines += [f"### {i}. {lead.get('nickname') or lead.get('creator_id')}", "",
                          f"- 目标 ID / 主页：{lead.get('creator_id')} / {lead.get('homepage_url')}",
                          f"- 需求原文及来源：{lead.get('evidence')}（{lead.get('source_url') or '无'}）",
                          f"- 判定理由：{lead.get('reason')}",
                          f"- 信息缺口：{lead.get('gap') or '无'}",
                          f"- 建议话题：{lead.get('topic') or '无'}"]
                if "score" in lead:
                    if lead.get("scored"):
                        reasons = (lead.get("score_reason") or {}).get("reasons") or []
                        lines += [
                            f"- 评分 / 档位 / 建议动作：{lead.get('score')} / "
                            f"{lead.get('grade')} / {lead.get('suggested_action')}",
                            f"- 评分依据（{lead.get('score_version')}）："
                            f"{('；'.join(str(r) for r in reasons))[:220] or '无'}",
                        ]
                    else:
                        lines.append(f"- 评分：未落库，须复核（{lead.get('score_error') or '原因未记录'}）")
                lines.append("")
        else:
            lines += ["本轮无匹配线索，计数与采集状态见上表。", ""]

        if self.scoring:
            s = self.scoring
            bands = "、".join(f"{g} 档 {n}" for g, n in (s.get("by_grade") or {}).items())
            lines += ["## 评分与优先级", "",
                      f"- 规则版本：{s.get('score_version')}；已评分 {s.get('scored', 0)} 条，"
                      f"未评分 {s.get('unscored', 0)} 条，降级封顶 {s.get('degraded', 0)} 条。",
                      f"- 分档：{bands or '无'}。线索已按分数降序排列。",
                      "- 评分只作可复核的排序底座：不改 qualified、不改 evidence；"
                      "建议动作最远到「生成待审草稿并人工审核」，不构成授权、不自动联络。", ""]

        lines += ["## 待核实", ""]
        if self.pending_verification:
            for item in self.pending_verification:
                lines.append(f"- {item.get('creator_id') or '（无稳定 ID）'}：{item.get('reason')}"
                             f"（{item.get('evidence') or '无证据'}）")
        else:
            lines.append("无。")
        lines.append("")

        if self.notes:
            lines += ["## 备注", ""] + [f"- {n}" for n in self.notes] + [""]
        return "\n".join(lines)


def report_from_dict(payload: dict[str, Any]) -> Report:
    return Report(
        date=payload.get("date") or datetime.now().strftime("%Y-%m-%d"),
        scope=dict(payload.get("scope") or {}),
        counts=dict(payload.get("counts") or {}),
        by_strategy=dict(payload.get("by_strategy") or {}),
        collection_status=list(payload.get("collection_status") or []),
        leads=list(payload.get("leads") or []),
        pending_verification=list(payload.get("pending_verification") or []),
        notes=list(payload.get("notes") or []),
        scoring=dict(payload.get("scoring") or {}),
    )


def write_report(report: Report, root: str | Path | None = None) -> Result:
    base = Path(root) if root is not None else Path(os.environ.get("REPORT_DIR", str(DEFAULT_ROOT)))
    day = base / report.date
    day.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%H%M%S-%f")
    md_path = day / f"leads-{stamp}.md"
    json_path = day / f"leads-{stamp}.json"
    md_path.write_text(report.to_markdown(), encoding="utf-8")
    json_path.write_text(json.dumps(report.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    return Result.success(
        {"md_path": str(md_path), "json_path": str(json_path), "counts": report.counts},
        evidence={"captured_at": datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S"),
                  "source": "report.write"},
    )
