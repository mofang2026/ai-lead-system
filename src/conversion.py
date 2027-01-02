"""W6 转化回流领域：成交结果 → 评分校准与判定器候选样本。

**不自动改分数、不自动改评测集**：
- `score-v1` 公式与 `evals/lead_judge_v1.json` / `v2.json` 冻结不动。
- 成交/流失只登记在 `conversions`，并按「登记当时的档位快照」分桶统计成交率，
  写成一份可复核的校准报告（`reports/conversion/`）；要不要据此换 `score-v2`
  或并入评测集，由人工决定。
- 候选样本只给 `label_suggestion` 与原文 `evidence`，明确标注「需人工复核后使用」；
  不把 `lost` 直接当负例（流失原因可能不是需求不符）。

领域约定（与 `sql/007_reply_conversion.sql` 一致）：
- `outcome` ∈ opportunity / won / lost；`won`、`lost` 为线索终态。
- 线索阶段只进不退：new < scored < reviewing < contacted < responded < won/lost。
- 校准只使用 `grade_at_record`（登记当时预测档位），不使用当前分，避免事后回填。
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any

from src import errors, guard
from src.result import Result

OUTCOMES = tuple(guard.CONVERSION_OUTCOMES)          # ("opportunity", "won", "lost")
OUTCOME_LABELS = {"opportunity": "商机", "won": "成交", "lost": "流失"}
OUTCOME_STAGE = {"opportunity": "responded", "won": "won", "lost": "lost"}
STAGE_ORDER = {
    "new": 0, "scored": 1, "reviewing": 2, "contacted": 3,
    "responded": 4, "won": 5, "lost": 5,
}
TERMINAL_STAGES = frozenset({"won", "lost"})
GRADE_BUCKETS = ("A", "B", "C", "D", "unknown")
MAX_NOTE_CHARS = 200
MAX_EVIDENCE_REF_CHARS = 200
CONVERSION_DIRNAME = "conversion"


def _now() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


def stable_conversion_id(*, lead_id: int, outcome: str, occurred_at: str) -> str:
    """稳定幂等键：同一线索 + 同一结果 + 同一发生时间恒为同一编号。"""
    raw = f"{lead_id}|{outcome}|{occurred_at}"
    return "cnv-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def can_advance_stage(current: str, target: str) -> bool:
    """线索阶段只进不退；won/lost 为终态，不可再改。"""
    if current not in STAGE_ORDER or target not in STAGE_ORDER:
        return False
    if current in TERMINAL_STAGES:
        return False
    return STAGE_ORDER[target] >= STAGE_ORDER[current]


def validate_conversion_input(outcome: str, operator: str | None,
                              amount: float | None, note: str | None,
                              evidence_ref: str | None) -> None:
    """确定性校验；失败抛 GuardError，由调用方转 Result.failure。"""
    guard.assert_conversion_record(outcome, operator, amount)
    if note is not None:
        if not isinstance(note, str) or "\n" in note or "\r" in note:
            raise guard.GuardError(errors.INVALID_PARAMS, "转化备注必须是单行字符串")
        if len(note) > MAX_NOTE_CHARS:
            raise guard.GuardError(errors.INVALID_PARAMS,
                                   f"转化备注不超过 {MAX_NOTE_CHARS} 字")
    if evidence_ref is not None and (
            not isinstance(evidence_ref, str) or len(evidence_ref) > MAX_EVIDENCE_REF_CHARS):
        raise guard.GuardError(errors.INVALID_PARAMS, "evidence_ref 必须是不超过 200 字的引用")


def _rate(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 4) if denominator else None


def calibration(trace_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """按登记当时档位/平台/策略统计成交率与漏斗；只统计，不改任何数据。

    口径：
    - `win_rate = won / n`（全部登记中的成交占比）
    - `close_rate = won / (won + lost)`（已结案中的成交占比；无结案为 None）
    """
    def bucket() -> dict[str, int]:
        return {"n": 0, "won": 0, "lost": 0, "opportunity": 0, "open": 0}

    grades = {g: bucket() for g in GRADE_BUCKETS}
    by_platform: dict[str, dict[str, int]] = {}
    by_strategy: dict[str, dict[str, int]] = {}
    total = bucket()

    for row in trace_rows:
        outcome = str(row.get("outcome") or "")
        if outcome not in OUTCOMES:
            continue
        grade = str(row.get("grade_at_record") or "unknown")
        if grade not in grades:
            grade = "unknown"
        platform = str(row.get("platform") or "unknown")
        strategy = str(row.get("strategy") or "unknown")
        for target in (grades[grade], total,
                       by_platform.setdefault(platform, bucket()),
                       by_strategy.setdefault(strategy, bucket())):
            target["n"] += 1
            if outcome == "won":
                target["won"] += 1
            elif outcome == "lost":
                target["lost"] += 1
            elif outcome == "opportunity":
                target["opportunity"] += 1
                target["open"] += 1

    def decorate(b: dict[str, int]) -> dict[str, Any]:
        return dict(b, win_rate=_rate(b["won"], b["n"]),
                    close_rate=_rate(b["won"], b["won"] + b["lost"]))

    return {
        "total": decorate(total),
        "by_grade": {g: decorate(b) for g, b in grades.items()},
        "by_platform": {k: decorate(b) for k, b in sorted(by_platform.items())},
        "by_strategy": {k: decorate(b) for k, b in sorted(by_strategy.items())},
        "definitions": {
            "win_rate": "won / n",
            "close_rate": "won / (won + lost)",
            "grade_bucket": "登记当时的 grade_at_record 快照，不随后续重评分变化",
        },
        "note": "只做校准统计；不自动修改 score-v1 权重、不回填历史分数、不自动改评测集",
    }


def candidate_samples(trace_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把转化结果整理成品类判定器的校准候选样本（需人工复核，不直接写 evals）。

    - won → label_suggestion=positive（成交说明有真实需求）
    - lost 且回复意图为 negative/unsubscribe → label_suggestion=negative_candidate
    - 其他 → review_required（不凭流失推断「无需求」）
    """
    samples: list[dict[str, Any]] = []
    for row in trace_rows:
        outcome = row.get("outcome")
        if outcome not in ("won", "lost"):
            continue
        intent = row.get("reply_intent")
        if outcome == "won":
            suggestion = "positive"
        elif intent in ("negative", "unsubscribe"):
            suggestion = "negative_candidate"
        else:
            suggestion = "review_required"
        samples.append({
            "conversion_id": row.get("conversion_id"),
            "lead_id": row.get("lead_id"),
            "platform": row.get("platform"),
            "creator_id": row.get("creator_id"),
            "strategy": row.get("strategy"),
            "evidence": row.get("evidence") or "",
            "source_url": row.get("source_url"),
            "grade_at_record": row.get("grade_at_record"),
            "score_at_record": row.get("score_at_record"),
            "outcome": outcome,
            "reply_intent": intent,
            "label_suggestion": suggestion,
            "requires_review": True,
            "note": "候选样本：须人工复核后并入评测集，不自动写 evals、不自动训练",
        })
    return samples


def render_markdown(summary: dict[str, Any], samples: list[dict[str, Any]],
                    generated_at: str) -> str:
    """生成可复核的转化回流校准报告（Markdown）；不含凭据、不写回复正文全文。"""
    total = summary["total"]
    lines = [
        f"# 转化回流校准报告（{generated_at}）",
        "",
        "> 只读统计：不自动修改 score-v1 权重、不回填历史分数、不自动改评测集。",
        "> 「登记当时档位」取自 conversions 的 grade_at_record 快照；判定器候选样本须人工复核。",
        "",
        "## 一、总体",
        "",
        f"- 登记条数 {total['n']}：成交 {total['won']} / 流失 {total['lost']} / 商机 {total['opportunity']}。",
        f"- 成交率（won / n）：{_fmt_rate(total['win_rate'])}；"
        f"结案成交率（won / (won+lost)）：{_fmt_rate(total['close_rate'])}。",
        "",
        "## 二、按登记当时档位",
        "",
        "| 档位 | 条数 | 成交 | 流失 | 商机 | 成交率 | 结案成交率 |",
        "|---|---|---|---|---|---|---|",
    ]
    for grade in GRADE_BUCKETS:
        b = summary["by_grade"].get(grade) or {}
        lines.append(f"| {grade} | {b.get('n', 0)} | {b.get('won', 0)} | {b.get('lost', 0)} "
                     f"| {b.get('opportunity', 0)} | {_fmt_rate(b.get('win_rate'))} "
                     f"| {_fmt_rate(b.get('close_rate'))} |")
    lines += ["", "## 三、按平台 / 策略", ""]
    for label, key in (("平台", "by_platform"), ("策略", "by_strategy")):
        groups = summary.get(key) or {}
        lines.append(f"### {label}")
        lines.append("")
        if not groups:
            lines.append("- （无数据）")
        for name, b in groups.items():
            lines.append(f"- {name}：n={b['n']}，成交 {b['won']}，流失 {b['lost']}，"
                         f"成交率 {_fmt_rate(b['win_rate'])}")
        lines.append("")
    lines += ["## 四、判定器候选样本（需人工复核）", ""]
    if not samples:
        lines.append("- 暂无候选样本：先登记成交/流失并保留对应回复证据。")
    else:
        for s in samples:
            ev = (s["evidence"] or "").replace("\n", " ")[:80]
            lines.append(
                f"- {s['conversion_id']} · lead {s['lead_id']} · {s['platform']} · "
                f"{OUTCOME_LABELS.get(s['outcome'], s['outcome'])} · "
                f"建议标签 {s['label_suggestion']} · 档位 {s['grade_at_record']} · "
                f"原文摘录「{ev}」")
        lines.append("")
        lines.append("> 候选样本只作候选：不自动并入 evals/lead_judge_v*.json，"
                     "不把流失直接当负例。")
    lines += ["", "## 五、口径", ""]
    for k, v in summary.get("definitions", {}).items():
        lines.append(f"- {k}：{v}")
    return "\n".join(lines) + "\n"


def _fmt_rate(value: float | None) -> str:
    return "—" if value is None else f"{value * 100:.1f}%"


def write_feedback(summary: dict[str, Any], samples: list[dict[str, Any]],
                   *, root: str | Path | None = None,
                   generated_at: str | None = None) -> dict[str, Any]:
    """落盘校准报告（Markdown + JSON 双份）；目录默认 reports/conversion/。"""
    base = Path(root) if root is not None else (
        Path(__file__).resolve().parent.parent / "reports")
    out_dir = base / CONVERSION_DIRNAME
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = generated_at or datetime.now().astimezone().strftime("%y%m%d-%H%M%S")
    token = hashlib.sha256(f"{stamp}|{len(samples)}".encode("utf-8")).hexdigest()[:6]
    stem = f"conversion-{stamp.replace(' ', '-').replace(':', '')[-6:]}-{token}"
    payload: dict[str, Any] = {
        "generated_at": generated_at or _now(),
        "summary": summary,
        "samples": samples,
        "note": "只读校准报告；不自动改评分规则、不回填历史分数、不自动改评测集",
    }
    md_path = out_dir / f"{stem}.md"
    json_path = out_dir / f"{stem}.json"
    md_path.write_text(render_markdown(summary, samples, payload["generated_at"]),
                       encoding="utf-8")
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                         encoding="utf-8")
    return {"md_path": str(md_path), "json_path": str(json_path), "stem": stem}


def feedback_result(summary: dict[str, Any], samples: list[dict[str, Any]],
                    paths: dict[str, Any]) -> Result:
    return Result.success(
        {"summary": summary, "samples": samples,
         "md_path": paths["md_path"], "json_path": paths["json_path"]},
        evidence={"captured_at": _now(), "source": "conversion.feedback",
                  "note": "只读校准与候选样本；不自动改评分或评测集"},
    )
