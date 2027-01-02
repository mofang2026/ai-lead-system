"""W3 线索评分与分级规则（score-v1）。

**唯一事实来源**：分数只由本模块计算；`sql/005_lead_scoring.sql` 只固化边界
（取值范围、枚举、默认值），不计算分数。换规则时改 `SCORE_VERSION`，旧分数可凭
`score_version` 区分，不回填、不覆盖历史。

设计取舍：
- **确定性优先**：分数是「已有结构化事实」的加权和，不让模型直接吐一个数字。
  输入只有 `Candidate` / `Verdict` / `Scope` 的字段，且逐维度给理由写进 `score_reason`。
- **不创作 evidence**：评分只读原文摘录，不新增、不改写、不推断主体画像。
- **与联络护栏解耦**：`score` 不改 `qualified`；`v_contactable` 仍只认 `qualified=1`。
  `suggested_action` 是「建议动作」，最远只到「生成待审草稿并人工审核」，不自动发送。
- **降级不静默**：判定来自规则降级（degraded）时分数照算但 grade 封顶 C、动作改为复核。
- **纯函数**：不连库、不调模型、不取当前时间；`to_columns(scored_at)` 由调用方给时间戳。

**移植来源与借鉴**（`F:/WorkBuddy/project/xiaobei`）：
本项目的 Lead Hunting / bd-record / Interaction 分别移植自 `crews/main/skills/expert-bd/`
的 `workflows/lead-hunting.md`、`tools/bd-record/scripts/init-db.sh`、`workflows/interaction.md`。
源项目只有 `qualified` 0/1、没有评分，但三条约定直接决定了 score-v1 的形状：
1. `docs/expert-pack-dna-architecture.md`「脚本只做证据底座，不评分、不替代定性判断」
   → 评分不是判定：判定仍是 `Judge` 的职责，分数只是**可复核的排序底座**，
   绝不能反写 `qualified`，也不能当作「模型认为这是优质客户」的结论。
2. 同文档「rubric 体系：N 维打分 / 阈值门 / bump 升级」→ 多维加权 + grade 阈值门 +
   degraded 封顶；`content-calibrator` 的「预测打分 → 数据回流 → 校准权重」闭环
   由 `score_version` 与 `lead_events` 预留锚点（W6 成交回流时不回填历史分数）。
3. `expert-bd/SKILL.md`「保存画像不表示已联系」「预览后仅执行已授权动作」、
   `interaction.md`「已有成功提交或未知结果时不能换编号重复触达」
   → `suggested_action` 最远只到「生成待审草稿并人工审核」，
   `v_lead_priority` 沿用 `v_contactable` 的排除口径，不新增一条触达通道。
4. `bd-record/SKILL.md`「不提供原子 SQL 访问，所有操作必须走具名脚本」
   → 本项目对应 DAO 唯一入口：评分写入与 stage 推进必须由 DAO 具名方法完成，
   且**评分与 `lead_events` 事件在同一次具名写入里产生**（见 `score_event()`），
   上层不得直接 UPDATE `lead_creators.stage`。

规则表（权重合计 100）：

| 维度 | 上限 | 依据（均可复核） |
|---|---|---|
| demand 需求明确度 | 30 | `DEMAND_MARKERS` 命中数 ×8（最多 3 个）+ 策略 B 明确需求 +6 |
| match 匹配强度 | 25 | `Scope.match_terms` 命中数 ×5（最多 5 个） |
| evidence 证据质量 | 20 | 真实 `source_url` +8；`source_id` +4；`evidence` 长度 ≥20 +8（否则 +4） |
| identity 主体可核实 | 15 | 真实 `homepage_url` +10（与 `guard.is_http_url` 同源）；`nickname` +5 |
| completeness 信息完备 | 10 | `topic` +3；`gap` 未核实项越少越高（有 topic 且无 gap +7，逐项 -2，下限 +1；`topic`/`gap` 都空视为缺信息，不加分） |

分档与动作：A ≥80 优先；B ≥60 本轮；C ≥40 补缺口；D <40 暂缓。
命中 `Scope.exclude_terms` 或 `qualified=False` 一律 0 分 D 档且 `blocked=True`。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from src import guard
from src.workflows.lead_hunting import (
    DEMAND_MARKERS,
    Candidate,
    Scope,
    Verdict,
)

SCORE_VERSION = "score-v1"
MAX_SCORE = 100
WEIGHTS: dict[str, int] = {
    "demand": 30, "match": 25, "evidence": 20, "identity": 15, "completeness": 10,
}
DIMENSIONS: tuple[str, ...] = tuple(WEIGHTS)
GRADES: tuple[str, ...] = ("A", "B", "C", "D")
GRADE_MIN: dict[str, int] = {"A": 80, "B": 60, "C": 40, "D": 0}
STAGES: tuple[str, ...] = (
    "new", "scored", "reviewing", "contacted", "responded", "won", "lost",
)
EVENT_TYPES: tuple[str, ...] = ("scored", "restage", "regraded", "owner_set", "note")
STAGE_AFTER_SCORE = "scored"
ACTIONS: dict[str, str] = {
    "A": "优先：生成待审草稿并人工审核",
    "B": "本轮：生成待审草稿并人工审核",
    "C": "先补信息缺口，暂不联络",
    "D": "暂缓观察，不联络",
}
DEGRADED_ACTION = "复核降级样本（判定来自规则），不直接联络"
TAG_WHITELIST: tuple[str, ...] = (
    "degraded", "has_budget", "has_deadline", "has_gap", "has_homepage",
    "has_source", "strategy_b",
)


@dataclass(frozen=True)
class ScoreInput:
    """评分输入：只能来自已有的结构化事实，不含模型自由发挥的字段。"""
    platform: str
    strategy: str
    evidence: str = ""
    context: str = ""
    homepage_url: str | None = None
    nickname: str = ""
    source_url: str | None = None
    source_id: str | None = None
    reason: str = ""
    gap: str = ""
    topic: str = ""
    qualified: bool = True
    match_terms: tuple[str, ...] = ()
    exclude_terms: tuple[str, ...] = ()
    degraded: bool = False

    @property
    def text(self) -> str:
        return f"{self.evidence} {self.context}".strip()


@dataclass(frozen=True)
class ScoreResult:
    score: int
    grade: str
    dimensions: dict[str, int]
    reasons: list[str]
    tags: tuple[str, ...]
    action: str
    attribution: str
    score_reason: str
    degraded: bool = False
    blocked: bool = False

    def to_columns(self, scored_at: str) -> dict[str, Any]:
        """可直接写进 `lead_creators` 的列值；`stage` 推进到 scored，`owner` 不自动指派。

        必须与 `score_event()` 在同一次 DAO 具名写入里落库：stage 变更不留事件即违护栏。
        """
        return {
            "score": self.score,
            "grade": self.grade,
            "tags": json.dumps(list(self.tags), ensure_ascii=False),
            "stage": STAGE_AFTER_SCORE,
            "owner": None,
            "attribution": self.attribution,
            "scored_at": scored_at,
            "score_version": SCORE_VERSION,
            "score_reason": self.score_reason,
        }


def grade_of(score: int) -> str:
    """分数到档位的唯一映射；越界先夹到 [0, 100]。"""
    clamped = max(0, min(MAX_SCORE, int(score)))
    for grade in GRADES:
        if clamped >= GRADE_MIN[grade]:
            return grade
    return "D"


def suggested_action(grade: str, *, degraded: bool = False) -> str:
    if degraded:
        return DEGRADED_ACTION
    return ACTIONS.get(grade, ACTIONS["D"])


def _attribution(inp: ScoreInput) -> str:
    parts = [str(inp.platform or "unknown"), str(inp.strategy or "unknown"),
             str(inp.source_id or "-")]
    return ":".join(p.replace(":", "_").replace("\n", " ")[:64] for p in parts)


def derive_tags(inp: ScoreInput) -> tuple[str, ...]:
    """白名单特征标签：只能由可复核的事实推出，不接受外部任意灌入。"""
    text = inp.text
    tags: list[str] = []
    if inp.degraded:
        tags.append("degraded")
    if "预算" in text or "报价" in text:
        tags.append("has_budget")
    if any(w in text for w in ("本周", "下月", "尽快", "急")):
        tags.append("has_deadline")
    if inp.strategy == "B":
        tags.append("strategy_b")
    if guard.is_http_url(inp.source_url):
        tags.append("has_source")
    if guard.is_http_url(inp.homepage_url):
        tags.append("has_homepage")
    if inp.gap.strip():
        tags.append("has_gap")
    return tuple(sorted(tags))


def _demand(inp: ScoreInput) -> tuple[int, str]:
    hits = [m for m in DEMAND_MARKERS if m in inp.text]
    base = min(len(hits), 3) * 8
    bonus = 6 if inp.strategy == "B" else 0
    score = min(base + bonus, WEIGHTS["demand"])
    return score, (f"demand：需求标记 {len(hits)} 个（{'、'.join(hits) or '无'}）→ {base}；"
                   f"策略 B 明确需求 +{bonus}；上限 {WEIGHTS['demand']}")


def _match(inp: ScoreInput) -> tuple[int, str]:
    hits = [t for t in inp.match_terms if t and t in inp.text]
    score = min(len(hits), 5) * 5
    return min(score, WEIGHTS["match"]), (f"match：匹配词命中 {len(hits)} 个"
                                          f"（{'、'.join(hits) or '无'}）→ {score}；"
                                          f"上限 {WEIGHTS['match']}")


def _evidence(inp: ScoreInput) -> tuple[int, str]:
    score, parts = 0, []
    if guard.is_http_url(inp.source_url):
        score += 8
        parts.append("真实来源链接 +8")
    if inp.source_id:
        score += 4
        parts.append("来源条目 ID +4")
    if inp.evidence:
        add = 8 if len(inp.evidence) >= 20 else 4
        score += add
        parts.append(f"原文摘录长度 {len(inp.evidence)} → +{add}")
    return min(score, WEIGHTS["evidence"]), (
        f"evidence：{'；'.join(parts) or '无可复核证据'}；上限 {WEIGHTS['evidence']}")


def _identity(inp: ScoreInput) -> tuple[int, str]:
    score, parts = 0, []
    if guard.is_http_url(inp.homepage_url):
        score += 10
        parts.append("真实主页 URL +10")
    if inp.nickname.strip():
        score += 5
        parts.append("有昵称 +5")
    return min(score, WEIGHTS["identity"]), (
        f"identity：{'；'.join(parts) or '无可核实主体信息'}；上限 {WEIGHTS['identity']}")


def _completeness(inp: ScoreInput) -> tuple[int, str]:
    """语境不足时明确缺项，不把「没给 gap」推断成「信息完备」（借鉴 interaction.md §2）。"""
    has_topic = bool(inp.topic.strip())
    score = 3 if has_topic else 0
    gap = inp.gap.strip()
    if not gap:
        # 只有判定器确实给了结构化输出（topic）时，空 gap 才算「无缺口」。
        add = 7 if has_topic else 0
        return min(score + add, WEIGHTS["completeness"]), (
            f"completeness：有建议话题 +{3 if has_topic else 0}；无信息缺口 +{add}"
            f"（无 topic 时不推断完备，按缺信息处理）；上限 {WEIGHTS['completeness']}")
    items = max(1, gap.count("、") + gap.count("，") + gap.count(",") + 1)
    add = max(1, 7 - 2 * min(items, 3))
    score += add
    return min(score, WEIGHTS["completeness"]), (
        f"completeness：有建议话题 +{3 if has_topic else 0}；"
        f"缺口 {items} 项 → +{add}；上限 {WEIGHTS['completeness']}")


_DIMENSION_FNS = (_demand, _match, _evidence, _identity, _completeness)


def _empty_result(inp: ScoreInput, *, reason: str, blocked: bool) -> ScoreResult:
    dims = {d: 0 for d in DIMENSIONS}
    payload: dict[str, Any] = {
        "score_version": SCORE_VERSION, "dimensions": dims, "weights": WEIGHTS,
        "total": 0, "grade": "D", "reasons": [reason], "degraded": inp.degraded,
        "blocked": blocked, "action": suggested_action("D", degraded=inp.degraded),
        "attribution": _attribution(inp),
    }
    return ScoreResult(
        score=0, grade="D", dimensions=dims, reasons=[reason],
        tags=("degraded",) if inp.degraded else (),
        action=payload["action"], attribution=payload["attribution"],
        score_reason=json.dumps(payload, ensure_ascii=False, sort_keys=True),
        degraded=inp.degraded, blocked=blocked,
    )


def score_lead(inp: ScoreInput) -> ScoreResult:
    """按 score-v1 计算分数；同输入必然同输出。"""
    if not inp.qualified:
        return _empty_result(inp, reason="判定不合格，不参与评分", blocked=True)
    excluded = [t for t in inp.exclude_terms if t and t in inp.text]
    if excluded:
        return _empty_result(
            inp, reason=f"命中排除标准（{'、'.join(excluded)}），不评分、不联络", blocked=True)

    dims: dict[str, int] = {}
    reasons: list[str] = []
    for name, fn in zip(DIMENSIONS, _DIMENSION_FNS):
        value, why = fn(inp)
        dims[name] = value
        reasons.append(why)

    score = max(0, min(MAX_SCORE, sum(dims.values())))
    grade = grade_of(score)
    if inp.degraded and grade in ("A", "B"):
        grade = "C"
        reasons.append("判定来自规则降级：grade 封顶 C，须复核后再决定是否联络")
    action = suggested_action(grade, degraded=inp.degraded)
    attribution = _attribution(inp)
    payload = {
        "score_version": SCORE_VERSION, "dimensions": dims, "weights": WEIGHTS,
        "total": score, "grade": grade, "reasons": reasons,
        "degraded": inp.degraded, "blocked": False, "action": action,
        "attribution": attribution,
    }
    return ScoreResult(
        score=score, grade=grade, dimensions=dims, reasons=reasons,
        tags=derive_tags(inp), action=action, attribution=attribution,
        score_reason=json.dumps(payload, ensure_ascii=False, sort_keys=True),
        degraded=inp.degraded, blocked=False,
    )


def score_event(result: ScoreResult, *, lead_id: int, scored_at: str,
                operator: str | None = None) -> dict[str, Any]:
    """评分写入的同伴事件行；`detail` 只放脱敏的分数摘要，不含正文全文或凭据。

    DAO 后续接 `score_lead()` / `record_lead_event()` 时，应以本函数为唯一列值契约，
    保证「stage 推进到 scored」与 `lead_events` 事件原子地一起发生。
    """
    return {
        "lead_id": lead_id,
        "event_type": "scored",
        "from_value": None,
        "to_value": result.grade,
        "score_version": SCORE_VERSION,
        "operator": operator,
        "detail": json.dumps(
            {"score": result.score, "grade": result.grade,
             "dimensions": result.dimensions, "blocked": result.blocked,
             "degraded": result.degraded},
            ensure_ascii=False, sort_keys=True),
        "created_at": scored_at,
    }


def from_hunting(candidate: Candidate, verdict: Verdict, scope: Scope,
                 *, degraded: bool = False, platform: str | None = None) -> ScoreInput:
    """把线索发现链路的已有字段收拢成评分输入；不新增、不推断任何事实。"""
    return ScoreInput(
        platform=platform or scope.platform,
        strategy=candidate.strategy,
        evidence=candidate.evidence,
        context=candidate.context,
        homepage_url=candidate.homepage_url,
        nickname=candidate.nickname,
        source_url=candidate.source_url,
        source_id=candidate.source_id,
        reason=verdict.reason,
        gap=verdict.gap,
        topic=verdict.topic,
        qualified=verdict.qualified,
        match_terms=tuple(scope.match_terms),
        exclude_terms=tuple(scope.exclude_terms),
        degraded=degraded,
    )
