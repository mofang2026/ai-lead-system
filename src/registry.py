"""工具注册表 + 参数校验 + 按需加载（方案 §5 / §7）。

替代基线的 available_skills 注入与 PATH wrapper：
- descriptions() 只暴露 name + description + capability，供系统提示常驻
- spec() 按需返回完整 schema，命中才加载能力包全文
- call() 由代码解析工具与路径，Agent 只输出 name + params（零路径拼接）
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from src import auth as auth_module
from src import daily_report, errors, lockfile, metrics, privacy, report as report_module
from src.result import Result
from src.workflows.interaction import Interaction
from src.workflows.reply_flow import ConversionWorkflow, ReplyWorkflow
from src.workflows.review import DraftWorkflow
from src.workflows.verification import Verification


def _p(type_: str, required: bool = False, default: Any = None, max_: int | None = None) -> "ParamSpec":
    return ParamSpec(type=type_, required=required, default=default, max=max_)


@dataclass(frozen=True)
class ParamSpec:
    type: str
    required: bool = False
    default: Any = None
    max: int | None = None


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    capability: str  # read / analyze / write
    write: bool
    risk: str
    params: dict[str, ParamSpec]
    returns: dict[str, str] = field(default_factory=dict)
    errors: tuple[str, ...] = ()
    requires: tuple[str, ...] = ()
    handler: Callable[[dict[str, Any]], Result] | None = None


_PY_TYPES: dict[str, type] = {
    "string": str,
    "integer": int,
    "boolean": bool,
    "array": list,
    "object": dict,
}
_NUMBER_TYPES = ("number",)


class Registry:
    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}
        # 写锁目标由 build_registry 按 dao.db_path 注入；单独 new Registry() 时不加锁
        self.lock_dir: Path | None = None
        self.lock_name: str = "write"
        self.lock_timeout: float = lockfile.DEFAULT_TIMEOUT
        # B 档账号/角色：auth 为 None 或 strict=False 时只记审计、不做拦截
        self.auth: auth_module.AuthStore | None = None
        self.actor: auth_module.Account | None = None
        self.auth_error: str | None = None

    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._tools:
            raise ValueError(f"工具重复注册: {spec.name}")
        self._tools[spec.name] = spec

    @property
    def names(self) -> list[str]:
        return sorted(self._tools)

    def descriptions(self) -> list[dict[str, str]]:
        """系统提示常驻部分：每包一行，不含 schema 全文。"""
        return [
            {"name": s.name, "description": s.description, "capability": s.capability}
            for s in self._tools.values()
        ]

    def spec(self, name: str) -> ToolSpec | None:
        """按需加载：命中后才取完整 schema。"""
        return self._tools.get(name)

    def validate(self, spec: ToolSpec, params: dict[str, Any]) -> tuple[dict[str, Any] | None, Result | None]:
        unknown = set(params) - set(spec.params)
        if unknown:
            return None, Result.failure(
                errors.INVALID_PARAMS, f"未知参数: {sorted(unknown)}；工具 {spec.name}"
            )
        merged: dict[str, Any] = {}
        for key, rule in spec.params.items():
            if key not in params:
                if rule.required and rule.default is None:
                    return None, Result.failure(errors.INVALID_PARAMS, f"缺少必填参数: {key}")
                if rule.default is not None:
                    merged[key] = rule.default
                continue
            value = params[key]
            if rule.type in _NUMBER_TYPES:
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    return None, Result.failure(errors.INVALID_PARAMS, f"{key} 必须是 number")
                merged[key] = value
                continue
            expected = _PY_TYPES.get(rule.type)
            if expected is None:
                return None, Result.failure(errors.INVALID_PARAMS, f"未知参数类型: {rule.type}")
            # bool 是 int 的子类，必须单独排除
            if rule.type == "integer" and (not isinstance(value, int) or isinstance(value, bool)):
                return None, Result.failure(errors.INVALID_PARAMS, f"{key} 必须是 integer")
            if rule.type != "integer" and not isinstance(value, expected):
                return None, Result.failure(errors.INVALID_PARAMS, f"{key} 必须是 {rule.type}")
            if rule.max is not None and isinstance(value, int) and value > rule.max:
                return None, Result.failure(errors.INVALID_PARAMS, f"{key} 上限 {rule.max}，收到 {value}")
            merged[key] = value
        return merged, None

    def call(self, name: str, params: dict[str, Any] | None = None) -> Result:
        spec = self.spec(name)
        if spec is None:
            return Result.failure(errors.UNKNOWN_TOOL, f"未注册工具: {name}")
        if spec.handler is None:
            # 已登记但未启用 → 显式能力缺口，不临时补装、不降级
            return Result.failure(errors.CAPABILITY_MISSING, f"工具已登记但未启用: {name}")
        raw = dict(params or {})
        # 严格模式：账号名覆盖自由文本 operator（在校验前注入，否则必填校验会先失败）
        if (self.auth is not None and self.auth.strict and self.actor is not None):
            for key in auth_module.OPERATOR_KEYS:
                if key in spec.params:
                    raw[key] = self.actor.name
        merged, failure = self.validate(spec, raw)
        if failure is not None:
            return failure
        assert merged is not None  # validate 通过即必有合并参数
        denied = self._authorize(name, spec, merged)
        if denied is not None:
            return denied
        if spec.write and self.lock_dir is not None:
            try:
                with lockfile.write_lock(self.lock_dir, name=self.lock_name,
                                         timeout=self.lock_timeout):
                    return self._invoke(spec, merged)
            except lockfile.LockTimeout as exc:
                return Result.failure(errors.LOCKED, str(exc),
                                      evidence={"source": "registry.lock",
                                                "tool": name})
        return self._invoke(spec, merged)

    def _authorize(self, name: str, spec: ToolSpec,
                   params: dict[str, Any]) -> Result | None:
        """严格模式下按角色拦截；返回 None 表示放行，返回 Result 表示已拒绝。

        非严格模式一律放行（保持既有 CLI 与验收基线不变），但仍写审计。
        `contact.advance` 一旦显式确认推进到 user_confirmed，权限点升到
        `contact.confirm`（admin）——它等价于「已获用户授权可提交」。
        """
        store = self.auth
        if store is None or not store.strict:
            return None
        permission = auth_module.permission_for(name, spec)
        if name == "contact.advance" and (params.get("state") == "user_confirmed"
                                          or params.get("user_confirmed")):
            permission = "contact.confirm"
        if self.auth_error:
            return Result.failure(errors.AUTH_EXPIRED, self.auth_error,
                                  evidence={"source": "auth", "tool": name})
        try:
            auth_module.authorize(self.actor, permission)
        except auth_module.AuthError as exc:
            store.record_denied(name, params, actor=self.actor,
                                code=exc.code, message=exc.message)
            return Result.failure(exc.code, exc.message,
                                  evidence={"source": "auth", "tool": name,
                                            "permission": permission})
        return None

    def _invoke(self, spec: ToolSpec, params: dict[str, Any]) -> Result:
        try:
            assert spec.handler is not None  # 注册时必挂 handler；_authorize 已校验
            result = spec.handler(params)
        except Exception as exc:  # 统一收口，异常不泄漏到 Agent 上下文
            result = Result.failure(errors.DB_ERROR, f"{type(exc).__name__}: {exc}")
        if spec.write and self.auth is not None:
            # 审计只记动作与对象；写失败同样留痕，失败也不是「没发生过」
            self.auth.record_call(spec.name, params, actor=self.actor,
                                  ok=bool(result.ok),
                                  code=(result.error or {}).get("code"))
        return result


def _followup_list(dao: Any, p: dict[str, Any]) -> Result:
    items = dao.list_follow_ups(state=p.get("state"), due_before=p.get("due_before"))
    return Result.success({"items": items, "count": len(items)},
                          evidence={"source": "registry.followup.list"})


def _lead_priority(dao: Any, p: dict[str, Any]) -> Result:
    items = dao.lead_priority(grade=p.get("grade"), limit=p.get("limit", 50))
    return Result.success({"items": items, "count": len(items)},
                          evidence={"source": "registry.lead.priority",
                                    "note": "只读排序视图；不构成联络授权"})


def _lead_events(dao: Any, p: dict[str, Any]) -> Result:
    items = dao.list_lead_events(lead_id=p.get("lead_id"),
                                 event_type=p.get("event_type"))
    return Result.success({"items": items, "count": len(items)},
                          evidence={"source": "registry.lead.events"})


def build_registry(dao: Any, adapter: Any, report_root: Any = None,
                   interaction: Interaction | None = None,
                   scheduler: Any = None,
                   verification: Verification | None = None,
                   platform_write: Any = None,
                   draft_workflow: DraftWorkflow | None = None,
                   reply_workflow: ReplyWorkflow | None = None,
                   conversion_workflow: ConversionWorkflow | None = None,
                   auth: Any = None) -> Registry:
    """P0 8 + P1 1 + P2 3 + P3 7 + #9 5 + L2 3 + W3 3 + W4 3 + W6 6 + 第 1 步 1 + 第 2 步 1 = 41 个。"""
    reg = Registry()
    db_path = getattr(dao, "db_path", None)
    if db_path is not None:
        # 写锁与库同目录：所有共享该库的进程（面板子进程 / 调度 / CLI）天然互斥
        reg.lock_dir = Path(db_path).parent
        reg.lock_name = Path(db_path).name + ".write"
    if auth is not None:
        reg.auth = auth
    elif db_path is not None:
        # 审计默认开启（只写审计表，不拦截）；LEAD_AUTH=strict 才升级为账号 + 角色
        reg.auth = auth_module.AuthStore(
            db_path, strict=auth_module.mode_from_env() == "strict")
    interaction = interaction or Interaction(dao)
    verification = verification or Verification(dao)
    draft_workflow = draft_workflow or DraftWorkflow(dao)
    reply_workflow = reply_workflow or ReplyWorkflow(dao)
    conversion_workflow = conversion_workflow or ConversionWorkflow(dao, report_root=report_root)
    if platform_write is None:
        # 延迟导入：platform_write → adapters.platform_write → guard，避免装配期循环
        from src.workflows.platform_write import PlatformWrite
        platform_write = PlatformWrite(dao)
    if scheduler is None:
        # 延迟导入：scheduler → lead_hunting → registry，避免顶层循环
        from src.scheduler import Scheduler
        scheduler = Scheduler(dao, report_root=report_root)

    reg.register(ToolSpec(
        name="hunter.search",
        description="按关键词搜索公开内容，返回真实 ID、链接与发布时间",
        capability="read", write=False, risk="low",
        params={"platform": _p("string", True), "keyword": _p("string", True),
                "limit": _p("integer", default=20, max_=50)},
        returns={"items": "array<SearchItem>", "captured_at": "iso8601"},
        errors=(errors.RATE_LIMITED, errors.LOGIN_REQUIRED, errors.SAMPLE_INSUFFICIENT),
        handler=lambda p: adapter.search(keyword=p["keyword"], limit=p["limit"]),
    ))
    reg.register(ToolSpec(
        name="hunter.get_profile",
        description="读取公开账号简介与真实主页链接",
        capability="read", write=False, risk="low",
        params={"platform": _p("string", True), "creator_id": _p("string", True)},
        returns={"profile": "Profile"},
        errors=(errors.RATE_LIMITED, errors.LOGIN_REQUIRED),
        handler=lambda p: adapter.get_profile(creator_id=p["creator_id"]),
    ))
    reg.register(ToolSpec(
        name="hunter.list_works",
        description="读取账号作品标题与简介，策略 A 最多前 10 个",
        capability="read", write=False, risk="low",
        params={"platform": _p("string", True), "creator_id": _p("string", True),
                "limit": _p("integer", default=10, max_=10)},
        returns={"works": "array<Work>"},
        errors=(errors.RATE_LIMITED, errors.SAMPLE_INSUFFICIENT),
        handler=lambda p: adapter.list_works(creator_id=p["creator_id"], limit=p["limit"]),
    ))
    reg.register(ToolSpec(
        name="hunter.list_comments",
        description="读取评论，保留评论 ID、时间、公开评论者 ID 与需求原文",
        capability="read", write=False, risk="low",
        params={"platform": _p("string", True), "post_url": _p("string", True),
                "limit": _p("integer", default=20, max_=50)},
        returns={"comments": "array<Comment>"},
        errors=(errors.RATE_LIMITED, errors.SAMPLE_INSUFFICIENT),
        handler=lambda p: adapter.list_comments(post_url=p["post_url"], limit=p["limit"]),
    ))
    reg.register(ToolSpec(
        name="lead.check_creator",
        description="潜客去重：深入读取同一对象前必调",
        capability="read", write=False, risk="low",
        params={"platform": _p("string", True), "creator_id": _p("string", True)},
        returns={"exists": "boolean", "record": "object|null"},
        handler=lambda p: dao.check_creator(**p),
    ))
    reg.register(ToolSpec(
        name="lead.record_creator",
        description="写入潜客主体，upsert 去重键 (platform, creator_id)",
        capability="write", write=True, risk="medium",
        params={
            "platform": _p("string", True),
            "creator_id": _p("string", True),
            "homepage_url": _p("string", True),
            "strategy": _p("string", True),
            "nickname": _p("string"),
            "qualified": _p("integer", default=0),
            "evidence": _p("string"),
            "source_url": _p("string"),
            "source_id": _p("string"),
            "notes": _p("string"),
            "first_seen_at": _p("string"),
        },
        returns={"action": "inserted|updated", "id": "integer"},
        errors=(errors.INVALID_PARAMS, errors.DUPLICATE),
        handler=lambda p: dao.record_creator(**p),
    ))
    reg.register(ToolSpec(
        name="lead.check_post",
        description="帖子互动去重检查",
        capability="read", write=False, risk="low",
        params={"platform": _p("string", True), "post_url": _p("string", True),
                "strategy": _p("string", True)},
        returns={"exists": "boolean", "record": "object|null"},
        handler=lambda p: dao.check_post(**p),
    ))
    reg.register(ToolSpec(
        name="lead.record_post",
        description="登记帖子/评论互动对象，幂等；replied 仅 P2 状态机可置 1",
        capability="write", write=True, risk="medium",
        params={"platform": _p("string", True), "post_url": _p("string", True),
                "strategy": _p("string", True), "post_title": _p("string")},
        returns={"id": "integer", "replied": "integer"},
        handler=lambda p: dao.record_post(**p),
    ))

    # ---- W3 线索评分与分级（迁移 005）--------------------------------------
    reg.register(ToolSpec(
        name="lead.score",
        description="按 score-v1 列值与 scored 事件原子写入评分；不改 qualified/evidence，stage 不回退",
        capability="write", write=True, risk="medium",
        params={"lead_id": _p("integer", True), "columns": _p("object", True),
                "event": _p("object", True)},
        returns={"action": "scored|rescored|existing", "score": "integer",
                 "grade": "string", "stage": "string", "event_id": "integer|null"},
        errors=(errors.INVALID_PARAMS, errors.DB_ERROR),
        handler=lambda p: dao.score_lead(**p),
    ))
    reg.register(ToolSpec(
        name="lead.priority",
        description="只读 v_lead_priority：按分数降序给线索与建议动作，不构成授权",
        capability="read", write=False, risk="low",
        params={"grade": _p("string"), "limit": _p("integer", default=50, max_=200)},
        returns={"items": "array", "count": "integer"},
        handler=lambda p: _lead_priority(dao, p),
    ))
    reg.register(ToolSpec(
        name="lead.events",
        description="只读 lead_events 留痕；可按线索 ID 与事件类型过滤",
        capability="read", write=False, risk="low",
        params={"lead_id": _p("integer"), "event_type": _p("string")},
        returns={"items": "array", "count": "integer"},
        handler=lambda p: _lead_events(dao, p),
    ))

    # ---- W4 草稿生成与审核闸门（迁移 006）--------------------------------
    reg.register(ToolSpec(
        name="draft.generate",
        description="依据线索 evidence 生成待审联络草稿；只落 pending，不审核不预览不发送",
        capability="write", write=True, risk="medium",
        params={"lead_id": _p("integer", True), "topic": _p("string"),
                "created_by": _p("string")},
        returns={"draft_id": "string", "lead_id": "integer",
                 "review_state": "pending", "content": "string", "checks": "array"},
        errors=(errors.DRAFT_UNAVAILABLE, errors.DRAFT_MISMATCH, errors.INVALID_PARAMS),
        handler=lambda p: draft_workflow.generate(p),
    ))
    reg.register(ToolSpec(
        name="draft.list",
        description="只读待审草稿与审核留痕；可按线索 ID 与审核状态过滤",
        capability="read", write=False, risk="low",
        params={"lead_id": _p("integer"), "review_state": _p("string")},
        returns={"items": "array", "count": "integer"},
        handler=lambda p: draft_workflow.list(p),
    ))
    reg.register(ToolSpec(
        name="draft.review",
        description="人工审核草稿：pending → approved/rejected，须带操作人；不预览不发送",
        capability="write", write=True, risk="medium",
        params={"draft_id": _p("string", True), "state": _p("string", True),
                "operator": _p("string", True), "note": _p("string")},
        returns={"draft_id": "string", "review_state": "string", "reviewed_by": "string"},
        errors=(errors.AUTH_MISSING, errors.INVALID_PARAMS, errors.DUPLICATE,
                errors.DRAFT_REVIEW_REQUIRED),
        handler=lambda p: draft_workflow.review(p),
    ))

    # ---- W6 回复检测与转化回流（迁移 007）--------------------------------
    reg.register(ToolSpec(
        name="reply.poll",
        description="只读收件箱回执并幂等落库；唯一匹配 platform_ack 请求时由真实回复推进到 business_response；不发送不回复",
        capability="write", write=True, risk="medium",
        params={"limit": _p("integer", default=50, max_=200),
                "operator": _p("string")},
        returns={"polled": "integer", "inserted": "integer", "existing": "integer",
                 "advanced": "integer", "unmatched": "integer",
                 "ambiguous": "integer", "items": "array"},
        errors=(errors.INVALID_PARAMS, errors.CAPABILITY_MISSING,
                errors.REPLY_EVIDENCE_REQUIRED),
        handler=lambda p: reply_workflow.poll(p),
    ))
    reg.register(ToolSpec(
        name="reply.list",
        description="只读本地收件箱检测记录（匹配状态、意图、绑定请求）",
        capability="read", write=False, risk="low",
        params={"request_id": _p("string"), "match_status": _p("string"),
                "intent": _p("string")},
        returns={"items": "array", "count": "integer"},
        handler=lambda p: reply_workflow.list(p),
    ))
    reg.register(ToolSpec(
        name="contact.advance",
        description="受控推进：platform_ack→business_response 须已匹配 reply_id；business_response→user_confirmed 须显式确认+操作人",
        capability="write", write=True, risk="high",
        params={"request_id": _p("string", True), "state": _p("string", True),
                "reply_id": _p("string"), "operator": _p("string"),
                "user_confirmed": _p("boolean", default=False),
                "note": _p("string")},
        returns={"request_id": "string", "state": "string",
                 "evidence_level": "string", "event_id": "integer|null"},
        errors=(errors.REPLY_EVIDENCE_REQUIRED, errors.AUTH_MISSING,
                errors.DUPLICATE, errors.INVALID_PARAMS),
        handler=lambda p: interaction.advance(
            p["request_id"], p["state"], reply_id=p.get("reply_id"),
            operator=p.get("operator"), user_confirmed=bool(p.get("user_confirmed")),
            note=p.get("note")),
    ))
    reg.register(ToolSpec(
        name="conversion.record",
        description="登记商机/成交/流失（可给 request_id 反查线索）；写 lead 阶段与当时档位快照，不回填分数",
        capability="write", write=True, risk="medium",
        params={"lead_id": _p("integer"), "request_id": _p("string"),
                "reply_id": _p("string"), "outcome": _p("string", True),
                "amount": _p("number"), "currency": _p("string"),
                "note": _p("string"), "evidence_ref": _p("string"),
                "operator": _p("string", True), "occurred_at": _p("string")},
        returns={"action": "inserted|existing", "conversion_id": "string",
                 "lead_id": "integer", "lead_stage": "string",
                 "request_state": "string|null", "user_confirmed": "boolean"},
        errors=(errors.INVALID_PARAMS, errors.AUTH_MISSING,
                errors.DUPLICATE, errors.CONVERSION_MISMATCH),
        handler=lambda p: conversion_workflow.record(p),
    ))
    reg.register(ToolSpec(
        name="conversion.list",
        description="只读转化登记；可按线索 ID / 结果 / 请求过滤",
        capability="read", write=False, risk="low",
        params={"lead_id": _p("integer"), "outcome": _p("string"),
                "request_id": _p("string")},
        returns={"items": "array", "count": "integer"},
        handler=lambda p: conversion_workflow.list(p),
    ))
    reg.register(ToolSpec(
        name="conversion.feedback",
        description="产出转化回流校准报告与判定器候选样本（落盘 reports/conversion/）；不自动改评分规则或评测集",
        capability="write", write=True, risk="low",
        params={},
        returns={"summary": "object", "samples": "array",
                 "md_path": "string", "json_path": "string"},
        handler=lambda p: conversion_workflow.feedback(p),
    ))

    reg.register(ToolSpec(
        name="report.write",
        description="落盘线索报告（Markdown + JSON 双份），报告含四项计数与采集状态",
        capability="write", write=True, risk="low",
        params={"report": _p("object", True)},
        returns={"md_path": "string", "json_path": "string", "counts": "object"},
        handler=lambda p: report_module.write_report(
            report_module.report_from_dict(p["report"]), root=report_root),
    ))
    reg.register(ToolSpec(
        name="contact.preview",
        description="生成联络预览与稳定幂等键，只落 preview/authorized，不提交",
        capability="write", write=True, risk="medium",
        params={
            "platform": _p("string", True), "account_id": _p("string", True),
            "target_id": _p("string", True), "channel": _p("string", True),
            "content": _p("string", True), "source_url": _p("string"),
            "target_type": _p("string", default="creator"),
            "has_real_source": _p("boolean", default=False),
            "authorized": _p("boolean", default=False),
            "draft_id": _p("string"),        # W4：绑定已审核草稿，走审核闸门
            "authorized_by": _p("string"),   # W4：绑定草稿的授权操作人
        },
        returns={"request_id": "string", "content_hash": "string",
                 "state": "preview|authorized"},
        errors=(errors.CAPABILITY_MISSING, errors.DUPLICATE, errors.INVALID_PARAMS,
                errors.AUTH_MISSING, errors.DRAFT_REVIEW_REQUIRED, errors.DRAFT_MISMATCH),
        handler=lambda p: interaction.preview(p),
    ))
    reg.register(ToolSpec(
        name="contact.confirm",
        description="校验用户授权与预览一致性后提交；状态与证据等级由回执推进",
        capability="write", write=True, risk="high",
        params={"request_id": _p("string", True), "content_hash": _p("string", True)},
        returns={"state": "string", "evidence_level": "string", "receipt_path": "string|null"},
        errors=(errors.DUPLICATE, errors.UNKNOWN_RESULT, errors.PREVIEW_MISMATCH,
                errors.AUTH_MISSING, errors.CAPABILITY_MISSING),
        handler=lambda p: interaction.confirm(p),
    ))
    reg.register(ToolSpec(
        name="contact.status",
        description="只读本地联络回执与状态，不查询平台送达",
        capability="read", write=False, risk="low",
        params={"request_id": _p("string", True)},
        returns={"state": "string", "evidence_level": "string", "receipt_path": "string|null"},
        errors=(errors.DUPLICATE,),
        handler=lambda p: interaction.status(p),
    ))
    reg.register(ToolSpec(
        name="schedule.register",
        description="登记两类 cron 调度之一；须有明确范围与用户确认，不自动安装",
        capability="write", write=True, risk="high",
        params={"task_type": _p("string", True), "scope": _p("object", default={}),
                "cron_expr": _p("string"), "user_confirmed": _p("boolean", default=False)},
        returns={"schedule_id": "integer", "task_type": "string", "cron_expr": "string"},
        errors=(errors.AUTH_MISSING, errors.INVALID_PARAMS),
        handler=lambda p: scheduler.register(p),
    ))
    reg.register(ToolSpec(
        name="schedule.run",
        description="手动触发一次已启用调度，写 schedule_runs 留痕；不等于创建周期任务",
        capability="write", write=True, risk="medium",
        params={"schedule_id": _p("integer", True)},
        returns={"run_id": "integer", "status": "string", "detail": "object"},
        errors=(errors.INVALID_PARAMS, errors.AUTH_MISSING),
        handler=lambda p: scheduler.run(p["schedule_id"]),
    ))
    reg.register(ToolSpec(
        name="schedule.status",
        description="只读本地调度、运行记录与待办",
        capability="read", write=False, risk="low",
        params={},
        returns={"schedules": "array", "runs": "array", "todos": "array"},
        handler=lambda p: scheduler.status(),
    ))

    # ---- P3 运营化：日报 + 跟进表工具入口 --------------------------------
    reg.register(ToolSpec(
        name="report.daily",
        description="汇总本地运行态事实生成运营日报；显式调用触发，不是第三类调度",
        capability="write", write=True, risk="low",
        params={"date": _p("string")},
        returns={"date": "string", "md_path": "string", "snapshot": "object"},
        errors=(errors.INVALID_PARAMS, errors.DB_ERROR),
        handler=lambda p: daily_report.write_daily(dao, date=p.get("date"), root=report_root),
    ))
    reg.register(ToolSpec(
        name="report.weekly",
        description="按 ISO 周聚合本地事实生成周报（评分中位数 / A 档转化率 / 回复率 / 平均首次联络时长）；只聚合不推断因果",
        capability="write", write=True, risk="low",
        params={"week": _p("string")},
        returns={"week": "string", "start": "string", "end": "string",
                 "partial": "boolean", "md_path": "string", "snapshot": "object"},
        errors=(errors.INVALID_PARAMS, errors.DB_ERROR),
        handler=lambda p: metrics.write_weekly(dao, week=p.get("week"), root=report_root),
    ))
    reg.register(ToolSpec(
        name="followup.add",
        description="显式登记跟进记录（目标、到期、理由）；不自动联络、不自动创建周期任务",
        capability="write", write=True, risk="medium",
        params={"target_id": _p("string", True), "due_at": _p("string", True),
                "reason": _p("string", True), "request_id": _p("string")},
        returns={"id": "integer", "state": "string", "schedule_created": "integer"},
        errors=(errors.INVALID_PARAMS,),
        handler=lambda p: dao.add_follow_up(**p),
    ))
    reg.register(ToolSpec(
        name="followup.list",
        description="只读本地跟进记录；可按状态与到期时间过滤",
        capability="read", write=False, risk="low",
        params={"state": _p("string"), "due_before": _p("string")},
        returns={"items": "array", "count": "integer"},
        handler=lambda p: _followup_list(dao, p),
    ))
    reg.register(ToolSpec(
        name="followup.resolve",
        description="显式把 pending 跟进推进到 done/cancelled；不联动待办、不自动联络",
        capability="write", write=True, risk="medium",
        params={"id": _p("integer", True), "state": _p("string", True)},
        returns={"id": "integer", "state": "string", "updated": "integer"},
        errors=(errors.INVALID_PARAMS, errors.DUPLICATE),
        handler=lambda p: dao.resolve_follow_up(p["id"], p["state"]),
    ))

    # ---- #9 企业核验（独立可选工具，P3 启用）------------------------------
    reg.register(ToolSpec(
        name="verify.quote",
        description="先检查 tyc-cli 是否已安装；仅未安装时展示官方额度与计费规则",
        capability="read", write=False, risk="low",
        params={},
        returns={"installed": "boolean", "phase": "ready|quota_shown", "brief": "object|null"},
        handler=lambda p: verification.quote(),
    ))
    reg.register(ToolSpec(
        name="verify.install",
        description="取得用户明确同意后安装 tyc-cli；未同意标未完成，不用 npx 临时下载",
        capability="write", write=True, risk="high",
        params={"user_confirmed": _p("boolean", default=False)},
        returns={"installed": "boolean", "status": "string", "performed": "boolean"},
        errors=(errors.AUTH_MISSING,),
        handler=lambda p: verification.install(p),
    ))
    reg.register(ToolSpec(
        name="verify.login",
        description="按需发起登录授权或续接；返回授权链接与验证码，不复制 token、不重装 CLI",
        capability="write", write=True, risk="high",
        params={"resume": _p("boolean", default=False)},
        returns={"status": "string", "auth_url": "string|null", "resume_cmd": "string|null"},
        errors=(errors.CAPABILITY_MISSING,),
        handler=lambda p: verification.login(p),
    ))
    reg.register(ToolSpec(
        name="verify.query",
        description="按已确认企业全称/信用代码核验；缺口标未完成，不写成核验通过",
        capability="read", write=False, risk="medium",
        params={"company": _p("string", True),
                "dimension": _p("string", default="registration"),
                "head": _p("integer", default=80, max_=200)},
        returns={"status": "ok|unfinished", "unfinished_reason": "string|null",
                 "record": "object", "log_path": "string"},
        errors=(errors.INVALID_PARAMS,),
        handler=lambda p: verification.query(p),
    ))
    reg.register(ToolSpec(
        name="verify.status",
        description="只读本地核验记录与闸门事件，不查询平台、不虚构核验",
        capability="read", write=False, risk="low",
        params={},
        returns={"installed": "boolean", "records": "array", "events": "array"},
        handler=lambda p: verification.status(),
    ))

    # ---- L2 平台私信/评论（独立决策项启用，P4）--------------------------
    reg.register(ToolSpec(
        name="platform.capabilities",
        description="只读已接入的平台写能力矩阵与前置条件；未接入组合显式报告缺口",
        capability="read", write=False, risk="low",
        params={},
        returns={"capability_matrix": "object", "prerequisites": "array"},
        handler=lambda p: platform_write.capabilities(),
    ))
    reg.register(ToolSpec(
        name="platform.status",
        description="只读本地会话引用与脱敏闸门事件，不查询平台送达或历史",
        capability="read", write=False, risk="low",
        params={},
        returns={"sessions": "array", "events": "array"},
        handler=lambda p: platform_write.status(),
    ))
    reg.register(ToolSpec(
        name="platform.prepare",
        description="用户确认后登记会话与签名材料引用名；不落地凭据值、不创建周期任务",
        capability="write", write=True, risk="high",
        params={"platform": _p("string", True), "channel": _p("string", True),
                "session_ref": _p("string", True), "signing_ref": _p("string"),
                "ticket_guard_ref": _p("string"), "ofb_key_ref": _p("string"),
                "user_confirmed": _p("boolean", default=False)},
        returns={"action": "inserted|updated", "materials": "array"},
        errors=(errors.AUTH_MISSING, errors.CAPABILITY_MISSING,
                errors.SESSION_REQUIRED, errors.INVALID_PARAMS),
        handler=lambda p: platform_write.prepare(p),
    ))

    # ---- 第 1 步：PII 脱敏与保留期（迁移 009）-----------------------------
    reg.register(ToolSpec(
        name="lead.forget",
        description="数据主体删除：抹昵称/证据/草稿/回复正文并保留哈希锚点、事件与转化骨架；须显式确认",
        capability="write", write=True, risk="high",
        params={"lead_id": _p("integer", True),
                "confirm": _p("boolean", default=False),
                "operator": _p("string"), "reason": _p("string")},
        returns={"lead_id": "integer", "already": "boolean", "request_id": "string",
                 "forgotten_at": "string", "anchor": "string|null", "scrubbed": "object"},
        errors=(errors.INVALID_PARAMS, errors.NO_DATA),
        handler=lambda p: privacy.forget_lead(
            dao, lead_id=p["lead_id"], confirm=bool(p.get("confirm")),
            operator=p.get("operator"), reason=p.get("reason")),
    ))
    return reg
