"""判定器离线评测（W2 前半：最小评测集 + 基线称量；W2c：双集对比与留出集）。

只评测 `Judge.judge()` 这一格：给定标注样本和固定 Scope，输出混淆矩阵、
准确率 / 精确率 / 召回率 / F1、分组表现与误判明细。

边界：
- 纯函数式，不初始化数据库、不调用 Registry、不落线索、不发送消息；
- 评测样本是离线文本，不作为系统 evidence 落盘，也不进入线索库；
- 不修改 `RuleBasedJudge`；`evaluate()` 接受任何满足 `Judge` 协议的实现。
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from src.result import Result
from src.workflows.lead_hunting import Candidate, Judge, Scope, Verdict

DEFAULT_SET = Path(__file__).resolve().parent.parent / "evals" / "lead_judge_v1.json"
DEFAULT_SET_V2 = Path(__file__).resolve().parent.parent / "evals" / "lead_judge_v2.json"
DEFAULT_ROOT = Path(__file__).resolve().parent.parent / "reports" / "eval"
DEFAULT_COMPARE_ROOT = Path(__file__).resolve().parent.parent / "reports" / "eval-compare"
ORIGINS = ("real_snapshot", "adversarial")
SPLITS = ("dev", "held_out")
VERDICT_FIELDS = {"qualified", "reason", "gap", "topic"}


class EvalSetError(ValueError):
    """评测集格式不合法，不静默跳过样本。"""


@dataclass(frozen=True)
class Case:
    id: str
    strategy: str
    origin: str
    source: str
    tags: tuple[str, ...]
    evidence: str
    context: str
    expected_qualified: bool
    rationale: str
    split: str = "dev"  # W2c：dev / held_out；v1 无该字段，默认 dev

    def candidate(self) -> Candidate:
        return Candidate(strategy=self.strategy, creator_id=f"eval-{self.id}",
                         evidence=self.evidence, context=self.context)


def load_set(path: str | Path | None = None) -> tuple[dict[str, Any], list[Case]]:
    """读取并校验标注集；任何字段缺失/重复/越界都直接报错，不打折评测。"""
    p = Path(path) if path is not None else DEFAULT_SET
    payload = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise EvalSetError(f"评测集根节点必须是对象：{p}")
    for key in ("set_id", "version", "created", "annotator", "purpose"):
        value = payload.get(key)
        if not isinstance(value, (str, int)) or not str(value).strip():
            raise EvalSetError(f"{p}: 缺少元字段 {key}")
    meta = {k: payload[k] for k in ("set_id", "version", "created", "annotator", "purpose")}
    raw = payload.get("cases")
    if not isinstance(raw, list) or not raw:
        raise EvalSetError(f"cases 必须是非空数组：{p}")
    origins = set((payload.get("origin_definition") or {}).keys())
    if not set(ORIGINS).issubset(origins):
        raise EvalSetError(f"origin_definition 缺少 {ORIGINS}")
    split_def = payload.get("split_definition")
    allowed_splits = set(split_def.keys()) if isinstance(split_def, dict) and split_def else set()
    cases: list[Case] = []
    seen: set[str] = set()
    for i, item in enumerate(raw, 1):
        where = f"cases[{i}]"
        cid = item.get("id")
        if not isinstance(cid, str) or not cid or cid in seen:
            raise EvalSetError(f"{where}.id 缺失或重复：{cid!r}")
        seen.add(cid)
        if item.get("strategy") not in ("A", "B"):
            raise EvalSetError(f"{where}.strategy 只能是 A / B")
        if item.get("origin") not in origins:
            raise EvalSetError(f"{where}.origin 不在 origin_definition 中")
        if not isinstance(item.get("expected_qualified"), bool):
            raise EvalSetError(f"{where}.expected_qualified 必须是布尔值")
        if not isinstance(item.get("evidence"), str) or not item["evidence"].strip():
            raise EvalSetError(f"{where}.evidence 必须是非空字符串")
        if not isinstance(item.get("tags"), list) or not item["tags"]:
            raise EvalSetError(f"{where}.tags 必须是非空数组")
        if not isinstance(item.get("rationale"), str) or not item["rationale"].strip():
            raise EvalSetError(f"{where}.rationale 必须写明标注理由")
        split = item.get("split", "dev")
        if allowed_splits and split not in allowed_splits:
            raise EvalSetError(f"{where}.split 只能是 {sorted(allowed_splits)}，收到 {split!r}")
        if split not in SPLITS:
            raise EvalSetError(f"{where}.split 只能是 {SPLITS}，收到 {split!r}")
        cases.append(Case(
            id=cid, strategy=item["strategy"], origin=item["origin"],
            source=str(item.get("source") or ""), tags=tuple(str(t) for t in item["tags"]),
            evidence=item["evidence"], context=str(item.get("context") or ""),
            expected_qualified=item["expected_qualified"], rationale=item["rationale"],
            split=split,
        ))
    meta["path"] = str(p)
    return meta, cases


def _ratio(num: int, den: int) -> float:
    return round(num / den, 4) if den else 0.0


def _metrics(tp: int, fp: int, fn: int, tn: int) -> dict[str, Any]:
    total = tp + fp + fn + tn
    precision = _ratio(tp, tp + fp)
    recall = _ratio(tp, tp + fn)
    f1 = round(2 * precision * recall / (precision + recall), 4) if precision + recall else 0.0
    return {"total": total, "tp": tp, "fp": fp, "fn": fn, "tn": tn,
            "accuracy": _ratio(tp + tn, total), "precision": precision,
            "recall": recall, "f1": f1}


def evaluate(judge: Judge, cases: list[Case], scope: Scope, *,
             judge_name: str = "rule", meta: dict[str, Any] | None = None) -> dict[str, Any]:
    """在固定 Scope 上跑判定器；判定器异常视为该样本预测为 False 并单列上报。"""
    meta = dict(meta or {})
    rows: list[dict[str, Any]] = []
    integrity_errors: list[str] = []
    durations_ms: list[float] = []
    for case in cases:
        candidate = case.candidate()
        before = asdict(candidate)
        started = time.perf_counter()  # W2c：单条判定耗时，规则/模型同口径可比
        try:
            verdict = judge.judge(candidate, scope)
        except Exception as exc:  # 判定器崩溃不能静默变成"通过"
            integrity_errors.append(f"{case.id}: 判定器异常 {type(exc).__name__}: {exc}")
            predicted, reason = False, "JUDGE_EXCEPTION"
        else:
            fields = set(vars(verdict)) if hasattr(verdict, "__dict__") else set()
            if not isinstance(verdict, Verdict) or fields != VERDICT_FIELDS:
                integrity_errors.append(f"{case.id}: 返回结构不符合 Verdict")
            qualified = getattr(verdict, "qualified", False)
            if not isinstance(qualified, bool):
                integrity_errors.append(f"{case.id}: qualified 必须是布尔值")
            predicted = bool(qualified)
            reason = str(getattr(verdict, "reason", "INVALID_VERDICT"))
        if asdict(candidate) != before:
            integrity_errors.append(f"{case.id}: 判定器修改了 Candidate（evidence 被改写）")
        elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
        durations_ms.append(elapsed_ms)
        rows.append({
            "id": case.id, "strategy": case.strategy, "origin": case.origin,
            "split": case.split,
            "tags": list(case.tags), "source": case.source,
            "expected": case.expected_qualified, "predicted": predicted,
            "correct": predicted == case.expected_qualified,
            "judge_reason": reason, "rationale": case.rationale,
            "evidence": case.evidence, "elapsed_ms": elapsed_ms,
        })

    tp = sum(1 for r in rows if r["expected"] and r["predicted"])
    fp = sum(1 for r in rows if not r["expected"] and r["predicted"])
    fn = sum(1 for r in rows if r["expected"] and not r["predicted"])
    tn = sum(1 for r in rows if not r["expected"] and not r["predicted"])

    def group(key_fn) -> dict[str, dict[str, int | float]]:
        buckets: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            for name in key_fn(row):
                buckets.setdefault(name, []).append(row)
        return {name: {"total": len(group_rows),
                       "correct": sum(1 for r in group_rows if r["correct"]),
                       "accuracy": _ratio(sum(1 for r in group_rows if r["correct"]),
                                          len(group_rows))}
                for name, group_rows in sorted(buckets.items())}

    payload: dict[str, Any] = {
        "set_id": meta.get("set_id", "lead_judge_v1"),
        "set_version": meta.get("version", 1),
        "set_path": meta.get("path", ""),
        "judge": judge_name,
        "generated_at": datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S"),
        "scope": {"keyword": scope.keyword, "match_terms": list(scope.match_terms),
                  "exclude_terms": list(scope.exclude_terms)},
        "metrics": _metrics(tp, fp, fn, tn),
        "by_origin": group(lambda r: [r["origin"]]),
        "by_split": group(lambda r: [r["split"]]),
        "by_tag": group(lambda r: r["tags"]),
        "by_strategy": group(lambda r: [r["strategy"]]),
        "timing": {
            "judge_calls": len(durations_ms),
            "total_ms": round(sum(durations_ms), 2),
            "avg_ms": round(sum(durations_ms) / len(durations_ms), 2) if durations_ms else 0.0,
            "max_ms": max(durations_ms) if durations_ms else 0.0,
            "min_ms": min(durations_ms) if durations_ms else 0.0,
        },
        "evidence_integrity": {"passed": not integrity_errors, "errors": integrity_errors},
        "mismatches": [{k: r[k] for k in ("id", "strategy", "split", "tags", "origin",
                                           "expected", "predicted", "elapsed_ms",
                                           "judge_reason", "rationale", "evidence")}
                       for r in rows if not r["correct"]],
        "cases": rows,
    }
    # W2b：判定器若提供 stats()（如 FallbackJudge），把模型 / 降级 / 熔断显式写进评测结果
    stats_fn = getattr(judge, "stats", None)
    if callable(stats_fn):
        try:
            payload["judge_stats"] = stats_fn()
        except Exception as exc:  # 统计失败不阻断评测，但显式记录
            payload["judge_stats"] = {"error": f"{type(exc).__name__}: {exc}"}
    return payload


def to_markdown(payload: dict[str, Any]) -> str:
    m = payload["metrics"]
    pct = lambda v: f"{v * 100:.1f}%"
    lines = [
        f"# 判定器评测报告 {payload['set_id']} v{payload['set_version']}", "",
        f"- 判定器：`{payload['judge']}` · 生成时间：{payload['generated_at']}",
        f"- 标注集：`{payload['set_path']}`",
        f"- 固定 Scope：keyword={payload['scope']['keyword']}；"
        f"match_terms={','.join(payload['scope']['match_terms'])}；"
        f"exclude_terms={','.join(payload['scope']['exclude_terms'])}",
    ]
    stats = payload.get("judge_stats")
    if isinstance(stats, dict) and stats:
        if stats.get("error"):
            lines.append(f"- 判定器运行统计：不可用（{stats['error']}）")
        else:
            lines.append(
                f"- 判定器运行统计：`{stats.get('label')}` · prompt `{stats.get('prompt_version')}` · "
                f"调用 {stats.get('calls')} · 模型成功 {stats.get('primary_ok')} · "
                f"降级 {stats.get('fallbacks')}（熔断跳过 {stats.get('circuit_skips')}）")
            for err in (stats.get("errors") or [])[:5]:
                cell = lambda s: str(s).replace("\n", " ")[:90]
                lines.append(f"  - 降级事件：{cell(err.get('candidate'))} · "
                             f"{cell(err.get('kind'))} · {cell(err.get('message'))}")
    timing = payload.get("timing")
    if isinstance(timing, dict) and timing.get("judge_calls"):
        lines.append(f"- 判定耗时：共 {timing['judge_calls']} 次 · 总计 {timing['total_ms'] / 1000:.1f}s · "
                     f"平均 {timing['avg_ms']:.0f}ms · 最慢 {timing['max_ms']:.0f}ms")
    lines += [
        "",
        "> 本评测为离线判定器评测：样本不进入线索库、不作为系统 evidence 落盘、不发送消息。"
        "adversarial 样本为人工构造文本，仅用于暴露判定器缺陷。",
        "", "## 一、总体指标", "",
        "| 样本数 | 准确率 | 精确率 | 召回率 | F1 |", "|---|---|---|---|---|",
        f"| {m['total']} | {pct(m['accuracy'])} | {pct(m['precision'])} | "
        f"{pct(m['recall'])} | {pct(m['f1'])} |", "",
        "## 二、混淆矩阵", "",
        "|  | 预测合格 | 预测不合格 |", "|---|---|---|",
        f"| 标注合格 | TP {m['tp']} | FN {m['fn']} |",
        f"| 标注不合格 | FP {m['fp']} | TN {m['tn']} |", "",
        "## 三、分组表现", "",
        "| 维度 | 分组 | 正确 / 总数 | 组内准确率 |", "|---|---|---|---|",
    ]
    for dim in ("by_origin", "by_split", "by_strategy", "by_tag"):
        for name, g in payload.get(dim, {}).items():
            lines.append(f"| {dim[3:]} | {name} | {g['correct']} / {g['total']} | {pct(g['accuracy'])} |")
    integ = payload["evidence_integrity"]
    lines += ["", "## 四、evidence 完整性", "",
              f"- 判定器未改写 Candidate / Verdict 结构合规：{'通过' if integ['passed'] else '不通过'}"]
    lines += [f"  - {e}" for e in integ["errors"]]
    bad = payload["mismatches"]
    lines += ["", "## 五、误判明细", ""]
    if not bad:
        lines.append("无。")
    else:
        lines += ["| ID | 留出 | 策略 | 标签 | 标注 | 预测 | 判定理由 | 标注理由 | 证据摘录 |",
                  "|---|---|---|---|---|---|---|---|---|"]
        for r in bad:
            cell = lambda s: str(s).replace("|", "\\|").replace("\n", " ")[:70]
            lines.append("| " + " | ".join([
                r["id"], r.get("split", "dev"), r["strategy"], ",".join(r["tags"]),
                "合格" if r["expected"] else "不合格",
                "合格" if r["predicted"] else "不合格",
                cell(r["judge_reason"]), cell(r["rationale"]), cell(r["evidence"]),
            ]) + " |")
    lines += ["", "## 六、结论口径", "",
              f"- 当前基线：准确率 {pct(m['accuracy'])}，精确率 {pct(m['precision'])}，"
              f"召回率 {pct(m['recall'])}。",
              "- 精确率低意味着「合格线索」里混入了误报，会直接抬高后续联络的骚扰风险；"
              "召回率低意味着漏掉真实需求。",
              "- 换判定器 / 改词表后必须重跑同一标注集与同一 Scope，才有可比性。", ""]
    return "\n".join(lines)


def write_eval_report(payload: dict[str, Any], root: str | Path | None = None) -> Result:
    base = Path(root) if root is not None else Path(os.environ.get("EVAL_REPORT_DIR", str(DEFAULT_ROOT)))
    base.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%H%M%S-%f")
    md_path = base / f"eval-{stamp}.md"
    json_path = base / f"eval-{stamp}.json"
    md_path.write_text(to_markdown(payload), encoding="utf-8")
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return Result.success({"md_path": str(md_path), "json_path": str(json_path),
                           "metrics": payload["metrics"]},
                          evidence={"captured_at": payload["generated_at"],
                                    "source": "eval.judge", "judge": payload["judge"]})


# --- W2c：v1 冻结对照 + v2（含 held_out 留出集）双集对比 -----------------------

KEY_GROUPS = ("real_snapshot", "semantic_match", "synonym", "injection", "negation",
              "off_topic", "recruiting", "exclude", "context_pollution",
              "literal_match", "held_out")


def to_compare_markdown(payloads: list[dict[str, Any]]) -> str:
    """把同一判定器、同一 Scope 下的多个评测结果并成一张对比表。"""
    if not payloads:
        raise EvalSetError("对比报告至少需要一份评测结果")
    pct = lambda v: f"{v * 100:.1f}%"
    first = payloads[0]
    lines = [
        "# 判定器双集对比报告", "",
        f"- 判定器：`{first['judge']}` · 生成时间：{first['generated_at']}",
        "- 标注集：" + " / ".join(f"`{p['set_id']}` v{p['set_version']}" for p in payloads),
        f"- 固定 Scope：keyword={first['scope']['keyword']}；"
        f"match_terms={','.join(first['scope']['match_terms'])}；"
        f"exclude_terms={','.join(first['scope']['exclude_terms'])}",
        "",
        "> v1 冻结作对照；v2 的 `held_out` 为留出集，不参与样本设计与 prompt 调优。"
        "换模型 / 改 prompt 时必须重跑同一批标注集与同一 Scope 才可比。",
        "", "## 一、总体指标", "",
        "| 标注集 | 样本 | 准确率 | 精确率 | 召回率 | F1 | TP/FP/FN/TN | 误判 | 完整性 |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for p in payloads:
        m = p["metrics"]
        lines.append("| " + " | ".join([
            f"{p['set_id']} v{p['set_version']}", str(m["total"]), pct(m["accuracy"]),
            pct(m["precision"]), pct(m["recall"]), pct(m["f1"]),
            f"{m['tp']}/{m['fp']}/{m['fn']}/{m['tn']}", str(len(p["mismatches"])),
            "通过" if p["evidence_integrity"]["passed"] else "不通过",
        ]) + " |")
    lines += ["", "## 二、判定器运行与耗时", "",
              "| 标注集 | 判定器 | prompt | 模型 | 调用 | 降级（熔断） | 平均耗时 | 总耗时 |",
              "|---|---|---|---|---|---|---|---|"]
    for p in payloads:
        stats = p.get("judge_stats") or {}
        timing = p.get("timing") or {}
        lines.append("| " + " | ".join([
            p["set_id"], str(stats.get("label") or p["judge"]),
            str(stats.get("prompt_version") or "—"), str(stats.get("model") or "—"),
            str(stats.get("calls", timing.get("judge_calls", "—"))),
            f"{stats.get('fallbacks', 0)}（{stats.get('circuit_skips', 0)}）",
            f"{timing.get('avg_ms', 0):.0f}ms", f"{timing.get('total_ms', 0) / 1000:.1f}s",
        ]) + " |")
    lines += ["", "## 三、关键分组准确率（正确/总数）", "",
              "| 分组 | " + " | ".join(p["set_id"] for p in payloads) + " |",
              "|---|" + "---|" * len(payloads)]
    for group in KEY_GROUPS:
        cells = []
        for p in payloads:
            entry = (p.get("by_tag", {}).get(group)
                     or p.get("by_split", {}).get(group))
            cells.append(f"{entry['correct']}/{entry['total']} ({pct(entry['accuracy'])})"
                         if entry else "—")
        lines.append(f"| {group} | " + " | ".join(cells) + " |")
    lines += ["", "## 四、结论口径", "",
              "- 小样本、与 prompt 规则同构的对抗样本属于开发集成绩，不能外推为真实语料准确率。",
              "- 留出集只用于最终对比；若 dev 与 held_out 差距明显，说明判定器对样本构造方式过拟合。",
              "- 精确率低会抬高联络骚扰风险，召回率低会漏掉真实需求；两者都要与耗时一起权衡。", ""]
    return "\n".join(lines)


def write_compare_report(payloads: list[dict[str, Any]],
                         root: str | Path | None = None) -> Result:
    base = (Path(root) if root is not None
            else Path(os.environ.get("EVAL_COMPARE_DIR", str(DEFAULT_COMPARE_ROOT))))
    base.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%H%M%S-%f")
    md_path = base / f"eval-compare-{stamp}.md"
    json_path = base / f"eval-compare-{stamp}.json"
    md_path.write_text(to_compare_markdown(payloads), encoding="utf-8")
    json_path.write_text(json.dumps({
        "generated_at": payloads[0]["generated_at"], "judge": payloads[0]["judge"],
        "scope": payloads[0]["scope"], "sets": payloads,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    summary = [{"set_id": p["set_id"], "set_version": p["set_version"],
                "metrics": p["metrics"], "mismatches": len(p["mismatches"]),
                "evidence_integrity": p["evidence_integrity"]["passed"],
                "timing": p.get("timing"), "judge_stats": p.get("judge_stats")}
               for p in payloads]
    return Result.success({"md_path": str(md_path), "json_path": str(json_path),
                           "sets": summary},
                          evidence={"captured_at": payloads[0]["generated_at"],
                                    "source": "eval.compare", "judge": payloads[0]["judge"]})
