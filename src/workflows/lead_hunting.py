"""Lead Hunting 编排（方案 §6.1 / P1）。

从公开账号和评论证据筛选潜在客户，交付可追溯线索与判定理由。
策略 A 分析发布者画像；策略 B 从评论中提取需求；两策略分别统计。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from src import errors
from src.dao import DAO
from src.registry import Registry
from src.report import COUNT_KEYS, Report, write_report
from src.result import Result

DEMAND_MARKERS = ("想找", "求", "需要", "有没有推荐", "预算", "想做", "找团队", "求购", "怎么联系")
DEFAULT_MATCH = ("品牌", "设计", "中小企业", "找客户", "获客", "投放", "独立站")
DEFAULT_EXCLUDE = ("同行", "竞品", "测评", "友商")

_STATUS_FOR = {
    errors.RATE_LIMITED: "rate_limited",
    errors.LOGIN_REQUIRED: "blocked",
    errors.CAPTCHA_REQUIRED: "blocked",
    errors.CAPABILITY_MISSING: "blocked",
    errors.SAMPLE_INSUFFICIENT: "insufficient_sample",
}


@dataclass(frozen=True)
class Scope:
    platform: str = "fake"
    keyword: str = "品牌设计"
    strategy: str = "A"  # A / B / AB
    post_url: str | None = None
    match_terms: tuple[str, ...] = DEFAULT_MATCH
    exclude_terms: tuple[str, ...] = DEFAULT_EXCLUDE
    max_explore: int = 10
    comment_limit: int = 20


@dataclass(frozen=True)
class Candidate:
    strategy: str
    creator_id: str
    nickname: str = ""
    homepage_url: str | None = None
    evidence: str = ""
    context: str = ""  # 判定上下文（如作品摘要），不进入报告的 evidence 字段
    source_url: str | None = None
    source_id: str | None = None


@dataclass(frozen=True)
class Verdict:
    qualified: bool
    reason: str
    gap: str = ""
    topic: str = ""


class Judge(Protocol):
    """判定器接口：默认确定性规则，可替换为 LLM 判定器。

    无论哪种实现，evidence 只能摘录原文，不得创作。
    """

    def judge(self, candidate: Candidate, scope: Scope) -> Verdict: ...


class RuleBasedJudge:
    def judge(self, candidate: Candidate, scope: Scope) -> Verdict:
        # 判定看证据 + 上下文；落盘的 evidence 只保留原文/简介
        text = (candidate.evidence + " " + candidate.context).strip()
        excluded = [t for t in scope.exclude_terms if t in text]
        if excluded:
            return Verdict(False, f"命中排除标准：{'、'.join(excluded)}")
        if candidate.strategy == "B":
            markers = [m for m in DEMAND_MARKERS if m in text]
            if not markers:
                return Verdict(False, "无明确需求证据；个别评论不代表整体市场")
        hits = [t for t in scope.match_terms if t in text]
        if not hits and candidate.strategy == "A":
            return Verdict(False, "简介与前 10 个作品未出现匹配标准")
        gap = "决策人与合作边界未核实"
        if "预算" not in candidate.evidence:
            gap = "预算区间、" + gap
        return Verdict(
            True,
            f"匹配依据：{'、'.join(hits) or '明确需求证据'}",
            gap=gap,
            topic=f"围绕「{hits[0] if hits else '需求'}」的落地方式与合作边界",
        )


def _strategies(value: str) -> tuple[str, ...]:
    if value in ("A", "B"):
        return (value,)
    if value == "AB":
        return ("A", "B")
    raise ValueError(f"strategy 只能是 A / B / AB，收到 {value}")


def _new_sample() -> dict[str, int]:
    return {k: 0 for k in COUNT_KEYS} | {"works_analyzed": 0, "comments_read": 0}


def _record_run(dao: DAO, scope: Scope, strategy: str, requested: int,
                returned: int, status: str, error_code: str | None) -> dict[str, Any]:
    dao.record_run(platform=scope.platform, strategy=strategy, keyword=scope.keyword,
                   requested_count=requested, returned_count=returned,
                   status=status, error_code=error_code)
    return {"platform": scope.platform, "strategy": strategy,
            "status": status, "error_code": error_code}


def _candidates_from_search(result: Result, strategy: str) -> list[Candidate]:
    return [
        Candidate(strategy=strategy, creator_id=str(item.get("creator_id") or ""),
                  source_url=item.get("url"), source_id=item.get("item_id"),
                  evidence=str(item.get("title") or ""))
        for item in result.data.get("items", [])
    ]


def _candidates_from_comments(result: Result, strategy: str) -> list[Candidate]:
    return [
        Candidate(strategy=strategy, creator_id=str(c.get("commenter_id") or ""),
                  nickname=str(c.get("commenter_nickname") or ""),
                  evidence=str(c.get("text") or ""),
                  source_url=c.get("source_url"), source_id=c.get("comment_id"))
        for c in result.data.get("comments", [])
    ]


def _run_strategy(strategy: str, scope: Scope, dao: DAO, reg: Registry,
                  judge: Judge, report: Report) -> None:
    sample = _new_sample()

    if strategy == "A":
        collected = reg.call("hunter.search", {
            "platform": scope.platform, "keyword": scope.keyword, "limit": scope.max_explore,
        })
    else:
        if not scope.post_url:
            report.collection_status.append(_record_run(
                dao, scope, strategy, 0, 0, "blocked", "MISSING_POST_URL"))
            report.notes.append(f"策略 {strategy} 缺少 post_url，本轮未采集")
            report.by_strategy[strategy] = sample
            return
        collected = reg.call("hunter.list_comments", {
            "platform": scope.platform, "post_url": scope.post_url, "limit": scope.comment_limit,
        })

    # 采集失败：状态单列，不折叠成结论
    if not collected.ok:
        code = (collected.error or {}).get("code", errors.DB_ERROR)
        status = _STATUS_FOR.get(code, "partial")
        report.collection_status.append(_record_run(
            dao, scope, strategy, scope.max_explore, 0, status, code))
        report.notes.append(
            f"策略 {strategy} 采集状态 {status}（{code}）：本轮候选数为 0，需按该状态复核")
        report.by_strategy[strategy] = sample
        return

    candidates = (_candidates_from_search(collected, strategy) if strategy == "A"
                  else _candidates_from_comments(collected, strategy))
    candidates = candidates[:scope.max_explore]
    if strategy == "B":
        sample["comments_read"] = len(candidates)
    requested = scope.max_explore if strategy == "A" else scope.comment_limit
    status = "insufficient_sample" if len(candidates) < 3 else "ok"
    report.collection_status.append(_record_run(
        dao, scope, strategy, requested, len(candidates), status,
        errors.SAMPLE_INSUFFICIENT if status != "ok" else None))

    for candidate in candidates:
        sample["explored"] += 1

        # #2 缺稳定 ID → 待核实，不写库、不猜测账号
        if not candidate.creator_id:
            sample["unverifiable"] += 1
            report.pending_verification.append({
                "strategy": strategy, "creator_id": None,
                "evidence": candidate.evidence, "reason": "缺少稳定创作者 ID，列为待核实",
            })
            continue

        # 深入读取同一对象前去重
        checked = reg.call("lead.check_creator", {
            "platform": scope.platform, "creator_id": candidate.creator_id,
        })
        if checked.ok and checked.data.get("exists"):
            sample["skipped"] += 1
            continue

        # 策略 A：公开简介 + 最多前 10 个作品的标题/简介，作为判定依据
        if strategy == "A":
            profile = reg.call("hunter.get_profile", {
                "platform": scope.platform, "creator_id": candidate.creator_id,
            })
            if profile.ok:
                info = profile.data["profile"]
                candidate = replace(
                    candidate,
                    homepage_url=info.get("homepage_url"),
                    nickname=info.get("nickname") or candidate.nickname,
                    evidence=(candidate.evidence + " " + str(info.get("bio") or "")).strip(),
                )
            works = reg.call("hunter.list_works", {
                "platform": scope.platform, "creator_id": candidate.creator_id, "limit": 10,
            })
            if works.ok:
                items = works.data.get("works", [])
                sample["works_analyzed"] += len(items)
                summaries = " ".join(str(w.get("summary") or "") for w in items)
                candidate = replace(candidate,
                                    context=(candidate.context + " " + summaries).strip())

        verdict = judge.judge(candidate, scope)
        if not verdict.qualified:
            sample["skipped"] += 1
            continue

        # 策略 B：评论不含主页，判定合格后再取真实主页；不把原帖当主页
        if strategy == "B":
            profile = reg.call("hunter.get_profile", {
                "platform": scope.platform, "creator_id": candidate.creator_id,
            })
            if profile.ok:
                info = profile.data["profile"]
                candidate = replace(candidate,
                                    homepage_url=info.get("homepage_url"),
                                    nickname=info.get("nickname") or candidate.nickname)

        if not candidate.homepage_url:
            sample["unverifiable"] += 1
            report.pending_verification.append({
                "strategy": strategy, "creator_id": candidate.creator_id,
                "evidence": candidate.evidence,
                "reason": "无法取得真实主页 URL，保留在待核实，不调用写入",
            })
            continue

        recorded = reg.call("lead.record_creator", {
            "platform": scope.platform,
            "creator_id": candidate.creator_id,
            "homepage_url": candidate.homepage_url,
            "strategy": strategy,
            "nickname": candidate.nickname,
            "qualified": 1,
            "evidence": candidate.evidence,
            "source_url": candidate.source_url,
            "source_id": candidate.source_id,
            "notes": f"{verdict.reason}；信息缺口：{verdict.gap}；建议话题：{verdict.topic}",
        })
        if not recorded.ok:
            sample["unverifiable"] += 1
            report.pending_verification.append({
                "strategy": strategy, "creator_id": candidate.creator_id,
                "evidence": candidate.evidence,
                "reason": f"写入被拒（{(recorded.error or {}).get('code')}）",
            })
            continue

        sample["matched"] += 1
        score_fields = _score_and_record(reg, recorded.data["id"], candidate,
                                         verdict, scope, judge, report)
        report.leads.append({
            "strategy": strategy,
            "creator_id": candidate.creator_id,
            "nickname": candidate.nickname,
            "homepage_url": candidate.homepage_url,
            "evidence": candidate.evidence,
            "source_url": candidate.source_url,
            "source_id": candidate.source_id,
            "reason": verdict.reason,
            "gap": verdict.gap,
            "topic": verdict.topic,
            "action": recorded.data.get("action"),
            **score_fields,
        })

    report.by_strategy[strategy] = sample


# ---- W3 评分接线 ---------------------------------------------------------
# scoring.py 反向引用本模块的 Candidate / Scope / Verdict，故一律延迟导入，避免成环。

def _scoring_module():
    from src import scoring
    return scoring


def _judge_degraded(judge: Judge) -> bool:
    """本次判定是否来自规则降级；由 FallbackJudge.last_degraded() 提供，缺省 False。"""
    fn = getattr(judge, "last_degraded", None)
    if not callable(fn):
        return False
    try:
        return bool(fn())
    except Exception:
        return False


def _unscored(error: str) -> dict[str, Any]:
    return {"score": None, "grade": None, "tags": [], "score_version": None,
            "scored_at": None, "scored": False, "score_reason": None,
            "degraded": False, "suggested_action": "未评分，需复核",
            "score_error": error}


def _score_and_record(reg: Registry, lead_id: int, candidate: Candidate,
                      verdict: Verdict, scope: Scope, judge: Judge,
                      report: Report) -> dict[str, Any]:
    """判定合格且已入库后：算分 → 经具名工具 `lead.score` 与事件原子落库。

    评分失败不回滚线索（线索是独立事实），但必须显式记进报告与备注，不静默略过。
    """
    import json

    at = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
    try:
        scoring = _scoring_module()
        inp = scoring.from_hunting(candidate, verdict, scope,
                                   degraded=_judge_degraded(judge))
        result = scoring.score_lead(inp)
        saved = reg.call("lead.score", {
            "lead_id": lead_id,
            "columns": result.to_columns(at),
            "event": scoring.score_event(result, lead_id=lead_id,
                                         scored_at=at, operator="hunting.run"),
        })
        if not saved.ok:
            err = saved.error or {}
            raise RuntimeError(f"{err.get('code')}: {err.get('message')}")
    except Exception as exc:
        reason = f"{type(exc).__name__}: {exc}"
        report.notes.append(
            f"线索 {candidate.creator_id} 评分未落库：{reason}；线索已入库但未评分，须复核")
        return _unscored(reason)
    return {
        "score": result.score,
        "grade": result.grade,
        "tags": list(result.tags),
        "score_version": scoring.SCORE_VERSION,
        "scored_at": at,
        "scored": True,
        "score_reason": json.loads(result.score_reason),
        "degraded": result.degraded,
        "suggested_action": result.action,
        "score_error": None,
    }


def _score_summary(report: Report) -> dict[str, Any]:
    scoring = _scoring_module()
    by_grade = {g: 0 for g in scoring.GRADES}
    for lead in report.leads:
        if lead.get("grade") in by_grade:
            by_grade[lead["grade"]] += 1
    return {
        "score_version": scoring.SCORE_VERSION,
        "scored": sum(1 for lead in report.leads if lead.get("scored")),
        "unscored": sum(1 for lead in report.leads if not lead.get("scored")),
        "by_grade": by_grade,
        "degraded": sum(1 for lead in report.leads if lead.get("degraded")),
        "failed": sum(1 for lead in report.leads if lead.get("score_error")),
    }


def _scoring_notes(report: Report) -> list[str]:
    s = report.scoring
    if not s:
        return []
    bands = "、".join(f"{g} 档 {n}" for g, n in s["by_grade"].items())
    return [
        f"评分规则 {s['score_version']}：线索按分数降序排列；已评分 {s['scored']} 条"
        f"（{bands}），降级封顶 {s['degraded']} 条，未评分 {s['unscored']} 条",
        "评分只是可复核的排序底座：不改 qualified、不改 evidence；"
        "建议动作最远到「生成待审草稿并人工审核」，本流程不自动联络",
    ]


def _judge_notes(judge: Judge) -> list[str]:
    """W2b：判定器若提供 stats()，把模型/降级/熔断写进报告备注，不静默。"""
    stats_fn = getattr(judge, "stats", None)
    if not callable(stats_fn):
        return []
    try:
        stats = stats_fn()
    except Exception as exc:  # 统计失败不能阻断线索发现，但显式记一条
        return [f"判定器统计不可用：{type(exc).__name__}: {exc}"]
    label = stats.get("label") or "judge"
    prompt = stats.get("prompt_version") or "—"
    notes = [
        f"判定器：{label}（prompt {prompt}）；调用 {stats.get('calls', 0)} 次，"
        f"模型成功 {stats.get('primary_ok', 0)} 次，降级 {stats.get('fallbacks', 0)} 次"
    ]
    if stats.get("fallbacks"):
        kinds: dict[str, int] = {}
        for err in stats.get("errors") or []:
            key = str(err.get("kind") or "unknown")
            kinds[key] = kinds.get(key, 0) + 1
        detail = "、".join(f"{k}×{v}" for k, v in sorted(kinds.items())) or "原因未记录"
        notes.append(
            f"模型失败已降级到规则判定 {stats.get('fallbacks')} 次"
            f"（其中熔断跳过 {stats.get('circuit_skips', 0)} 次；错误：{detail}）；"
            "降级样本的判定来自规则，不是模型，须复核"
        )
    return notes


def run(scope: Scope, dao: DAO, reg: Registry,
        judge: Judge | None = None, report_root: str | Path | None = None) -> Result:
    """执行一轮线索发现、评分并落盘报告。返回 report.write 的结果（含 judge / scoring 统计）。"""
    judge = judge or RuleBasedJudge()
    strategies = _strategies(scope.strategy)
    report = Report(
        date=datetime.now().strftime("%Y-%m-%d"),
        scope={k: (list(v) if isinstance(v, tuple) else v) for k, v in asdict(scope).items()},
    )
    for strategy in strategies:
        _run_strategy(strategy, scope, dao, reg, judge, report)

    report.counts = {
        key: sum(sample.get(key, 0) for sample in report.by_strategy.values())
        for key in COUNT_KEYS
    }
    # W3：报告按分数降序；未评分的排最后，同分按 creator_id 稳定排序
    report.leads.sort(key=lambda x: (-(x["score"] if isinstance(x.get("score"), int) else -1),
                                     str(x.get("creator_id") or "")))
    report.scoring = _score_summary(report)
    if len(strategies) > 1:
        report.notes.append("两种策略分别统计，各自样本见「按策略分样本」")
    report.notes.extend(_judge_notes(judge))
    report.notes.extend(_scoring_notes(report))
    report.notes.append("仅交付线索；本流程不发送消息、不写已联络状态")
    result = write_report(report, root=report_root)
    if result.ok:
        result.data["scoring"] = report.scoring
    stats_fn = getattr(judge, "stats", None)
    if result.ok and callable(stats_fn):
        try:
            result.data["judge"] = stats_fn()
        except Exception as exc:
            result.data["judge"] = {"error": f"{type(exc).__name__}: {exc}"}
    return result
