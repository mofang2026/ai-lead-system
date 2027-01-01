"""护栏断言（方案 §8）。

P0 落地可静态检查的 #2 / #3 / #6；P2 落地 #1 / #4 / #5 / #8 的
状态机、证据分级、幂等与通道边界断言；P3 落地 #5 调度与跟进记录边界、
#3 日报口径；#9 企业核验由 assert_quota_brief / assert_install_consent /
assert_verification_subject 落地；L2 平台写由 assert_platform_write_scope /
assert_session_materials / assert_stop_outcome 落地；W4 草稿闸门由
assert_draft_review / assert_draft_authorization 落地；#10 由返回封装与脱敏回执承接。
"""
from __future__ import annotations

import re
from datetime import datetime

from src import errors

# 规则编号 -> (规则摘要, 落地阶段)
GUARD_RULES: dict[int, tuple[str, str]] = {
    1: ("读取≠发送；预览≠提交；受理≠送达；已读≠回应", "P2 状态机"),
    2: ("不猜账号 ID、平台规则、历史语境；缺稳定 ID 写「待核实」", "P0"),
    3: ("限频 / 不可访问 / 采样不足分别报告，不写「无潜客」", "P1 报告 + P3 日报采集状态段"),
    4: ("unknown/submitting 停止重发，不换编号/渠道/账号绕过", "P2 状态机"),
    5: ("不自动解验证码、不自动创建定时任务、不自动回复所有事件", "P2 通道边界 + P3 调度器/跟进入口"),
    6: ("预览/失败/未知不得标 replied=1；无来源帖子不编造 URL", "P0 + P2 replied 断言"),
    7: ("能力缺口显式报告，不临时补装、不改走浏览器补造", "P0 注册表 + L2 平台写适配层"),
    8: ("只准备当前动作需要的会话与凭据，不混用账号凭据", "P2 通道适配器 + L2 会话材料白名单"),
    9: ("企业核验先展示额度与计费、再征求同意；无数据标未完成", "P3 企业核验（#9 已启用）"),
    10: ("凭据与原始敏感回包不进对话、不入报告", "P0 返回封装"),
}


class GuardError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def is_http_url(value: str | None) -> bool:
    return isinstance(value, str) and value.startswith(("http://", "https://"))


def assert_recordable_creator(
    *,
    platform: str,
    creator_id: str,
    homepage_url: str,
    strategy: str,
    qualified: int,
    source_url: str | None = None,
) -> None:
    """写入 lead_creators 前的硬校验。违反即抛 GuardError。"""
    if not isinstance(platform, str) or not platform.strip():
        raise GuardError(errors.INVALID_PARAMS, "platform 必填")

    # #2：完整平台 ID，不得用昵称、主页短链或 URL 顶替
    if not isinstance(creator_id, str) or not creator_id.strip():
        raise GuardError(errors.INVALID_PARAMS, "creator_id 缺失：列「待核实」，不写库、不猜测")
    if is_http_url(creator_id) or "/" in creator_id or " " in creator_id:
        raise GuardError(
            errors.INVALID_PARAMS,
            "creator_id 必须是完整平台 ID，不能是 URL / 短链 / 昵称",
        )

    if not is_http_url(homepage_url):
        raise GuardError(
            errors.INVALID_PARAMS,
            "homepage_url 必须是真实主页 URL；取不到则保留在报告「待核实」，不调用写入",
        )

    if strategy not in ("A", "B"):
        raise GuardError(errors.INVALID_PARAMS, "strategy 只能是 A 或 B")
    if qualified not in (0, 1):
        raise GuardError(errors.INVALID_PARAMS, "qualified 只能是 0 或 1")

    # #6：来源链接要么真实，要么为 NULL
    if source_url is not None and not is_http_url(source_url):
        raise GuardError(errors.INVALID_PARAMS, "source_url 必须是真实 URL 或留空，不得编造")


def assert_no_fabricated_source(source_url: str | None, has_real_source: bool) -> None:
    """#6：私信或邮件没有真实来源帖子时不得编造帖子 URL。"""
    if not has_real_source and source_url is not None:
        raise GuardError(errors.INVALID_PARAMS, "无真实来源帖子时 source_url 必须为 NULL")
    if has_real_source and not is_http_url(source_url or ""):
        raise GuardError(errors.INVALID_PARAMS, "有真实来源时必须给出合法 source_url")


# ---- P2 联络状态机（方案 §6.3）----------------------------------------

STATES = (
    "preview", "authorized", "preparing", "prepared", "submitting",
    "unknown", "platform_ack", "business_response", "user_confirmed", "rejected",
)
EVIDENCE_LEVELS = ("none", "platform-ack", "business-response", "user-confirmed-app")

# 合法转移：不在表内的推进一律拒绝，模型不得直接改 state
TRANSITIONS: dict[str, frozenset[str]] = {
    "preview": frozenset({"authorized", "rejected"}),
    "authorized": frozenset({"preparing", "rejected"}),
    "preparing": frozenset({"prepared", "rejected"}),
    "prepared": frozenset({"submitting", "rejected"}),
    "submitting": frozenset({"platform_ack", "unknown", "rejected"}),
    "unknown": frozenset(),  # 停止，核对原回执，禁止重发
    "platform_ack": frozenset({"business_response"}),
    "business_response": frozenset({"user_confirmed"}),
    "user_confirmed": frozenset(),
    "rejected": frozenset(),  # 本任务不自动重试
}

# 证据等级只能由状态推导，不可由调用方指定（方案 §4 字段口径纪律）
EVIDENCE_BY_STATE: dict[str, str] = {
    "preview": "none", "authorized": "none", "preparing": "none",
    "prepared": "none", "submitting": "none", "unknown": "none", "rejected": "none",
    "platform_ack": "platform-ack",
    "business_response": "business-response",
    "user_confirmed": "user-confirmed-app",
}

RESUMABLE_STATES = frozenset({"authorized", "preparing", "prepared"})
BLOCKED_RESEND_STATES = frozenset({"submitting", "unknown"})
PENDING_OR_SUCCESS_STATES = frozenset(
    {"submitting", "unknown", "platform_ack", "business_response", "user_confirmed"}
)
# 严格口径：platform_ack 只是平台受理，不得标 replied=1；仅用户从 App 核实结案可写
REPLIED_ALLOWED_STATES = frozenset({"user_confirmed"})
# L1 email + L2 dm/comment（P4 启用）；manual 仍不启用，显式报能力缺口
ENABLED_CHANNELS = frozenset({"email", "dm", "comment"})
L2_CHANNELS = frozenset({"dm", "comment"})
DISABLED_CHANNELS = frozenset({"manual"})


def can_transition(src: str, dst: str) -> bool:
    return dst in TRANSITIONS.get(src, frozenset())


def assert_transition(src: str, dst: str) -> None:
    """#1：状态与证据等级由 guard 依据回执推进，禁止跳级或回退。"""
    if not can_transition(src, dst):
        raise GuardError(errors.INVALID_PARAMS, f"非法状态转移：{src} → {dst}")


def assert_no_resend(state: str) -> None:
    """#4：unknown/submitting 停止重发；终态重复提交返回 DUPLICATE。"""
    if state in BLOCKED_RESEND_STATES:
        raise GuardError(errors.UNKNOWN_RESULT,
                         f"状态 {state} 结果不明或提交中，停止重发，先核对原回执")
    if state not in ("preview", *RESUMABLE_STATES):
        raise GuardError(errors.DUPLICATE, f"状态 {state} 已结案，本任务不自动重试")


def assert_replied_allowed(state: str) -> None:
    """#6：受理 ≠ 送达；platform_ack / unknown / preview 一律不得标 replied=1。"""
    if state not in REPLIED_ALLOWED_STATES:
        raise GuardError(errors.INVALID_PARAMS,
                         f"状态 {state} 不得写 replied=1；仅用户核实结案可标记")


def assert_channel_enabled(channel: str) -> None:
    """#7：未启用通道显式报能力缺口，不临时补装、不改走浏览器补造。

    L2（dm/comment）已启用，但仍须经 platform.preflight 的会话/签名材料闸门；
    manual 及未登记通道一律返回能力缺口。
    """
    if channel not in ENABLED_CHANNELS:
        raise GuardError(errors.CAPABILITY_MISSING,
                         f"通道 {channel} 未启用；按 §8 #7 显式报告能力缺口，不改走浏览器补造")


# ---- P3 调度器（方案 §6.4）--------------------------------------------

SCHEDULE_TASK_TYPES = frozenset({"discover", "follow_up"})
DISCOVER_SCOPE_KEYS = frozenset({
    "platform", "strategy", "keyword", "post_url", "max_explore",
    "comment_limit", "match_terms", "exclude_terms",
})
FOLLOW_UP_SCOPE_KEYS = frozenset({"limit"})


def assert_schedule_type(task_type: str) -> None:
    """#5：仅两类任务；持续监听、自动回复、周期跟进一律不注册。"""
    if task_type not in SCHEDULE_TASK_TYPES:
        raise GuardError(errors.INVALID_PARAMS,
                         f"任务类型 {task_type} 不在白名单 {sorted(SCHEDULE_TASK_TYPES)}")


def assert_schedule_scope(task_type: str, scope: dict) -> None:
    """新增调度须有明确范围：字段白名单，禁止塞入凭据或任意动作。"""
    allowed = DISCOVER_SCOPE_KEYS if task_type == "discover" else FOLLOW_UP_SCOPE_KEYS
    extra = set(scope) - allowed
    if extra:
        raise GuardError(errors.INVALID_PARAMS,
                         f"范围含未授权字段 {sorted(extra)}；{task_type} 只允许 {sorted(allowed)}")
    if task_type == "discover" and scope.get("strategy") not in (None, "A", "B", "AB"):
        raise GuardError(errors.INVALID_PARAMS, "strategy 只能是 A / B / AB")


def assert_schedule_confirmed(user_confirmed: bool) -> None:
    """#5：新增调度必须有用户确认，单次联络不得顺手创建周期任务。"""
    if not user_confirmed:
        raise GuardError(errors.AUTH_MISSING, "新增调度须有明确范围与用户确认")


# ---- P3 跟进表与日报（方案 §4 / §6.4 / §9）---------------------------

FOLLOW_UP_RESOLVE_STATES = frozenset({"done", "cancelled"})
FOLLOW_UP_STATES = frozenset({"pending", "done", "cancelled"})
DAILY_DATE_FORMAT = "%Y-%m-%d"


def parse_when(value: str) -> datetime:
    """统一的时间解析；跟进到期与日报日期共用，非法输入返回 INVALID_PARAMS。"""
    if not isinstance(value, str) or not value.strip():
        raise GuardError(errors.INVALID_PARAMS, "时间不能为空")
    for pattern in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", DAILY_DATE_FORMAT):
        try:
            return datetime.strptime(value, pattern)
        except ValueError:
            continue
    raise GuardError(errors.INVALID_PARAMS, f"时间格式不合法：{value}")


def parse_date(value: str) -> str:
    """日报日期只接受 YYYY-MM-DD，避免把任意字符串当查询范围。"""
    if not isinstance(value, str):
        raise GuardError(errors.INVALID_PARAMS, "日期必须是 YYYY-MM-DD 字符串")
    try:
        return datetime.strptime(value, DAILY_DATE_FORMAT).strftime(DAILY_DATE_FORMAT)
    except ValueError as exc:
        raise GuardError(errors.INVALID_PARAMS, f"日期格式不合法：{value}") from exc


def assert_follow_up_recordable(*, target_id: str, due_at: str, reason: str) -> None:
    """#5 / #10：跟进记录须显式登记且带明确目标、到期时间与理由。

    单次联络不得自动写入 follow_ups；不接收凭据或原始回包大段文本。
    """
    if not isinstance(target_id, str) or not target_id.strip():
        raise GuardError(errors.INVALID_PARAMS, "target_id 必填")
    if not isinstance(reason, str) or not reason.strip():
        raise GuardError(errors.INVALID_PARAMS, "reason 必填：跟进理由必须明确")
    if len(reason) > 200 or "\n" in reason or "\r" in reason:
        raise GuardError(errors.INVALID_PARAMS,
                         "reason 须为单行且不超过 200 字；不得塞入原始回包或凭据")
    parse_when(due_at)


def assert_follow_up_resolve(state: str) -> None:
    """#5：跟进状态只由显式操作推进到终态，不得回退到 pending 或自动推进。"""
    if state not in FOLLOW_UP_RESOLVE_STATES:
        raise GuardError(errors.INVALID_PARAMS,
                         f"跟进状态只能是 {sorted(FOLLOW_UP_RESOLVE_STATES)}")


# ---- L2 平台写操作（方案 §6.3；基线 expert-bd interaction.md）----------

# 只列基线已接入写能力的组合：快手/微博/YouTube 无私信能力，X 不支持发送，
# 抖音作品互动归 comment。未接入的一律显式报告能力缺口，不改走浏览器或其他账号补发。
PLATFORM_WRITE_CAPABILITY: dict[str, frozenset[str]] = {
    "douyin": frozenset({"dm", "comment"}),
    "xhs": frozenset({"dm"}),
    "tiktok": frozenset({"dm"}),
}
PLATFORM_WRITE_PLATFORMS = frozenset(PLATFORM_WRITE_CAPABILITY)
SESSION_MATERIAL_KEYS = frozenset({
    "session_ref", "signing_ref", "ticket_guard_ref", "ofb_key_ref",
})
# 适配器结果：accepted 仅表示平台受理；其余收口为 unknown 且分列错误码
PLATFORM_SEND_OUTCOMES = frozenset({
    "accepted", "unknown", "rejected", "captcha", "rate_limited",
    "account_restricted", "connection_error", "relay_error",
    "quota_exhausted", "no_permission", "login_required",
})
# #5：遇验证码/限频/账号限制/连接异常按工具返回停止，不自动解验证码、不换账号或渠道重试
PLATFORM_STOP_OUTCOMES = frozenset({
    "unknown", "captcha", "rate_limited", "account_restricted",
    "connection_error", "relay_error", "quota_exhausted",
    "no_permission", "login_required",
})
PLATFORM_OUTCOME_ERROR: dict[str, str] = {
    "accepted": "",
    "rejected": "",
    "unknown": errors.UNKNOWN_RESULT,
    "captcha": errors.CAPTCHA_REQUIRED,
    "rate_limited": errors.RATE_LIMITED,
    "account_restricted": errors.ACCOUNT_RESTRICTED,
    "connection_error": errors.CONNECTION_ERROR,
    "relay_error": errors.RELAY_ERROR,
    "quota_exhausted": errors.QUOTA_EXHAUSTED,
    "no_permission": errors.NO_PERMISSION,
    "login_required": errors.LOGIN_REQUIRED,
}
_REFERENCE_NAME = re.compile(r"[A-Za-z0-9_.:\-]{1,80}")
_SECRET_HINTS = ("token", "cookie", "password", "passwd", "secret",
                 "private_key", "bearer ", "ofb_key=", "session=")
_NUMERIC_UID = re.compile(r"\d{5,20}")


def assert_platform_write_scope(platform: str, channel: str) -> None:
    """#7：只做基线已接入的平台/通道组合；未接入显式报能力缺口，不改走浏览器补造。"""
    if channel not in L2_CHANNELS:
        raise GuardError(errors.INVALID_PARAMS, f"channel 只能是 L2 通道 {sorted(L2_CHANNELS)}")
    if platform not in PLATFORM_WRITE_PLATFORMS:
        raise GuardError(errors.CAPABILITY_MISSING,
                         f"平台 {platform} 未接入写能力；按 §8 #7 显式报告缺口，不改走浏览器或其他账号补发")
    if channel not in PLATFORM_WRITE_CAPABILITY[platform]:
        raise GuardError(errors.CAPABILITY_MISSING,
                         f"平台 {platform} 的 {channel} 写能力未接入；显式报告缺口，不降级补造")


def assert_platform_target(*, platform: str, channel: str, target_id: str) -> None:
    """#2：不猜账号 ID。抖音私信收件人须为真实数字 UID，不能是 sec_uid/昵称/主页短链。"""
    if not isinstance(target_id, str) or not target_id.strip():
        raise GuardError(errors.INVALID_PARAMS, "target_id 必填：缺稳定 ID 列「待核实」，不写库、不猜测")
    value = target_id.strip()
    if is_http_url(value) or "/" in value or " " in value or len(value) > 80:
        raise GuardError(errors.INVALID_PARAMS,
                         "target_id 不得是 URL / 主页短链 / 昵称；按工具说明使用正确的稳定 ID")
    assert_platform_write_scope(platform, channel)
    if platform == "douyin" and channel == "dm" and not _NUMERIC_UID.fullmatch(value):
        raise GuardError(errors.INVALID_PARAMS,
                         "抖音私信收件人必须是真实数字 UID；sec_uid、昵称或主页短链不可用作 UID")


def assert_session_materials(materials: dict) -> None:
    """#8 / #10：只登记当前动作需要的会话与签名材料「引用名」，不混用账号凭据。

    凭据值、Cookie、token、原始回包一律不得进入请求参数、对话、报告或回执。
    """
    if not isinstance(materials, dict):
        raise GuardError(errors.INVALID_PARAMS, "会话材料必须是结构化对象")
    extra = set(materials) - SESSION_MATERIAL_KEYS
    if extra:
        raise GuardError(errors.INVALID_PARAMS,
                         f"会话材料含未授权字段 {sorted(extra)}；只允许 {sorted(SESSION_MATERIAL_KEYS)}")
    if not str(materials.get("session_ref") or "").strip():
        raise GuardError(errors.SESSION_REQUIRED, "缺少 session_ref：当前动作的登录会话引用")
    for key, value in materials.items():
        if not isinstance(value, str) or not _REFERENCE_NAME.fullmatch(value):
            raise GuardError(errors.INVALID_PARAMS,
                             f"{key} 只能是引用名（不含凭据值），不得粘贴 token/Cookie/密钥")
        if any(h in value.lower() for h in _SECRET_HINTS):
            raise GuardError(errors.INVALID_PARAMS,
                             f"{key} 疑似凭据值；按 §8 #10 只登记引用名，不落地密钥")


def assert_platform_session_confirmed(user_confirmed: bool) -> None:
    """#5：登记会话引用须用户明确确认，单次联络不得顺手创建会话或周期任务。"""
    if not user_confirmed:
        raise GuardError(errors.AUTH_MISSING, "登记平台会话引用须有明确范围与用户确认")


def assert_no_auto_retry(outcome: str) -> None:
    """#5：验证码/限频/账号限制等按工具返回停止，不自动解验证码、不换账号或渠道重试。"""
    if outcome not in PLATFORM_SEND_OUTCOMES:
        raise GuardError(errors.INVALID_PARAMS, f"未知适配器结果 {outcome}")
    if outcome in PLATFORM_STOP_OUTCOMES:
        code = PLATFORM_OUTCOME_ERROR[outcome] or errors.UNKNOWN_RESULT
        raise GuardError(code,
                         f"适配器返回 {outcome}：按工具返回停止，不自动解验证码、不换账号或渠道重试")


# ---- W4 草稿审核闸门（方案 §6.3 / §8；基线 expert-bd interaction.md）----

DRAFT_REVIEW_STATES = frozenset({"approved", "rejected"})
MAX_REVIEW_NOTE_CHARS = 200


def assert_draft_review(state: str, operator: str | None, note: str | None = None) -> None:
    """#1 / #5：审核只能把 pending 显式推进到终态，且必须留操作人。

    不自动审核、不回退、不批量放行；审核备注限长单行，不塞原始回包或凭据。
    """
    if state not in DRAFT_REVIEW_STATES:
        raise GuardError(errors.INVALID_PARAMS,
                         f"审核状态只能是 {sorted(DRAFT_REVIEW_STATES)}")
    if not isinstance(operator, str) or not operator.strip():
        raise GuardError(errors.AUTH_MISSING, "审核必须记录操作人（operator）")
    if note is not None:
        if not isinstance(note, str) or "\n" in note or "\r" in note:
            raise GuardError(errors.INVALID_PARAMS, "审核备注必须是单行字符串")
        if len(note) > MAX_REVIEW_NOTE_CHARS:
            raise GuardError(errors.INVALID_PARAMS,
                             f"审核备注不超过 {MAX_REVIEW_NOTE_CHARS} 字；不得塞入原始回包")


def assert_draft_authorization(authorized_by: str | None) -> None:
    """#1 / #5：绑定草稿的授权必须留操作人；手工内容旧路径不受影响。"""
    if not isinstance(authorized_by, str) or not authorized_by.strip():
        raise GuardError(errors.AUTH_MISSING, "绑定草稿的授权须记录操作人（authorized_by）")


# ---- W6 回复检测与转化回流（方案 §6.3 / §8 #1；基线 expert-bd interaction.md）----

ADVANCE_TARGETS = frozenset({"business_response", "user_confirmed"})
CONVERSION_OUTCOMES = ("opportunity", "won", "lost")


def assert_contact_advance(current: str, target: str, *,
                           reply_id: str | None = None,
                           user_confirmed: bool = False,
                           operator: str | None = None) -> None:
    """#1 / #4：人工推进收口。

    - `platform_ack → business_response` 只能由真实回复回执驱动（须有 reply_id），
      不得人工改库、不得凭空标记「业务方回应」；
    - `business_response → user_confirmed` 须显式用户确认并记录操作人；
    - 其余目标一律拒绝，且转移必须通过 `assert_transition`。
    """
    if target not in ADVANCE_TARGETS:
        raise GuardError(errors.INVALID_PARAMS,
                         f"advance 只支持推进到 {sorted(ADVANCE_TARGETS)}；"
                         "platform_ack 之前的转移走 preview/confirm")
    if target == "business_response":
        if not isinstance(reply_id, str) or not reply_id.strip():
            raise GuardError(
                errors.REPLY_EVIDENCE_REQUIRED,
                "platform_ack → business_response 须由真实回复回执驱动（reply_id 必填），不人工改库")
    else:
        if not user_confirmed:
            raise GuardError(errors.AUTH_MISSING, "推进到 user_confirmed 须显式用户确认")
        if not isinstance(operator, str) or not operator.strip():
            raise GuardError(errors.AUTH_MISSING, "推进到 user_confirmed 须记录操作人（operator）")
    assert_transition(current, target)


def assert_conversion_record(outcome: str, operator: str | None,
                             amount: float | None = None) -> None:
    """W6：成交/流失登记必须带操作人、outcome 在白名单、金额非负；不等于自动联络或回填分数。"""
    if outcome not in CONVERSION_OUTCOMES:
        raise GuardError(errors.INVALID_PARAMS,
                         f"outcome 只能是 {list(CONVERSION_OUTCOMES)}")
    if not isinstance(operator, str) or not operator.strip():
        raise GuardError(errors.AUTH_MISSING, "登记转化结果须记录操作人（operator）")
    if amount is not None and (isinstance(amount, bool) or not isinstance(amount, (int, float))
                               or amount < 0):
        raise GuardError(errors.INVALID_PARAMS, "amount 必须是非负数或留空")


# ---- #9 企业核验（方案 §8 / §10；基线 expert-bd 天眼查规则）----------

TYC_QUOTA_URL = "https://www.tianyancha.com/ai/developer-docs#faq-quota"
TYC_INSTALL_URL = "https://www.tianyancha.com/ai/developer-docs#cli"
TYC_INSTALL_CMD = ("npm", "install", "-g", "tyc-cli")
VERIFY_DIMENSIONS = frozenset({"registration", "risk"})
VERIFY_COMMANDS = {
    "registration": "tyc company registration-info",
    "risk": "tyc risk overview",
}
VERIFY_UNFINISHED_REASONS = frozenset({
    "not_installed", "install_declined", "subject_unclear", "login_required",
    "no_permission", "quota_exhausted", "no_data", "query_failed",
})
ENTERPRISE_SUFFIXES = (
    "有限公司", "股份公司", "合伙企业", "有限合伙", "集团公司", "事务所",
    "研究院", "分公司", "公司",
)
_CREDIT_CODE = re.compile(r"[0-9A-Z]{18}")


def assert_quota_brief(brief: dict) -> None:
    """#9：仅未安装时展示额度与计费；无法确认最新额度时给官方链接，不编造价格/额度。"""
    if not isinstance(brief, dict):
        raise GuardError(errors.INVALID_PARAMS, "额度说明必须是结构化对象")
    if brief.get("source_url") != TYC_QUOTA_URL:
        raise GuardError(errors.INVALID_PARAMS, "额度说明必须给出官方计费规则链接")
    if brief.get("install_url") != TYC_INSTALL_URL:
        raise GuardError(errors.INVALID_PARAMS, "额度说明必须给出官方 CLI 安装文档链接")
    if brief.get("confirmed") is True:
        if not brief.get("quota_text"):
            raise GuardError(errors.INVALID_PARAMS, "声明已确认额度时必须给出实测额度说明")
    else:
        for key in ("daily_free", "monthly_free", "price", "pricing", "quota_text"):
            if brief.get(key) not in (None, ""):
                raise GuardError(errors.INVALID_PARAMS,
                                 "无法确认最新额度时不得编造价格或额度，只提供官方链接")


def assert_install_consent(user_confirmed: bool) -> None:
    """#9：明确同意后才安装；未同意不安装、不用 npx 临时下载，核验标未完成。"""
    if not user_confirmed:
        raise GuardError(errors.AUTH_MISSING,
                         "安装 tyc-cli 须用户明确同意；未同意不安装、不用 npx 临时下载")


def assert_verification_subject(company: str) -> None:
    """#9：用已确认企业全称或统一社会信用代码，不凭品牌名/账号昵称推断法律主体。"""
    if not isinstance(company, str) or not company.strip():
        raise GuardError(errors.INVALID_PARAMS, "企业名称必填；主体不明标为待核实")
    value = company.strip()
    if is_http_url(value) or "\n" in value or "/" in value or len(value) > 100:
        raise GuardError(errors.INVALID_PARAMS, "企业名称不得是 URL 或含路径/换行")
    if _CREDIT_CODE.fullmatch(value):
        return
    if len(value) < 4 or not any(value.endswith(s) for s in ENTERPRISE_SUFFIXES):
        raise GuardError(errors.INVALID_PARAMS,
                         "主体不明：须用已确认企业全称或 18 位统一社会信用代码；不凭品牌名或账号昵称推断法律主体")


def assert_verify_dimension(dimension: str) -> None:
    if dimension not in VERIFY_DIMENSIONS:
        raise GuardError(errors.INVALID_PARAMS,
                         f"核验维度只能是 {sorted(VERIFY_DIMENSIONS)}")


def assert_head_limited(head: int) -> None:
    """#9：--head 只限制展示行数，不能把截断结果当作完整风险清单。"""
    if not isinstance(head, int) or isinstance(head, bool) or not 1 <= head <= 200:
        raise GuardError(errors.INVALID_PARAMS, "head 必须是 1–200 的整数")


def assert_unfinished_reason(reason: str) -> None:
    if reason not in VERIFY_UNFINISHED_REASONS:
        raise GuardError(errors.INVALID_PARAMS,
                         f"未完成原因必须在白名单 {sorted(VERIFY_UNFINISHED_REASONS)}")
