"""联络状态机（方案 §6.3 / 附录 B，P2）。

入口：contact.preview / contact.confirm / contact.status。
authorization 来自用户的显式授权动作（preview 的 authorized=true），
状态与证据等级只能由 guard 依据工具回执推进，模型不得直接改。
W4 起 `preview` 可绑定 `draft_id`：先过审核闸门（已审核 / 内容哈希 / 证据未漂移 /
线索与目标一致），再由 guard 允许的 preview → authorized 转移完成授权；
草稿不自动预览、不自动审核、不自动发送。
W6 起 `advance` 收口为受控工具 `contact.advance`：`platform_ack → business_response`
只能由真实回复回执驱动（`reply.poll` 或带已匹配 `reply_id`），
`business_response → user_confirmed` 须显式用户确认 + 操作人。
"""
from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Any

from src import errors, guard
from src.adapters.base import ChannelAdapter
from src.adapters.email import EmailChannel
from src.result import Result

_PREPARE_CHAIN = ("authorized", "preparing", "prepared", "submitting")
_CONFIRMABLE_STATES = frozenset({"preview", *guard.RESUMABLE_STATES})
_ALLOWED_TARGET_TYPES = ("creator", "comment", "conversation", "email")


def _now() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


def content_hash(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def stable_request_id(*, platform: str, account_id: str, target_id: str,
                      channel: str, content_hash: str) -> str:
    """稳定幂等键：同一目标 + 同一内容 + 同一账号恒为同一编号，禁止调用方指定编号绕过。"""
    raw = f"{platform}|{account_id}|{target_id}|{channel}|{content_hash}"
    return "req-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


class Interaction:
    def __init__(self, dao: Any, channels: dict[str, ChannelAdapter] | None = None,
                 log_root: str | Any = None) -> None:
        self.dao = dao
        self.channels: dict[str, ChannelAdapter] = dict(channels or {})
        self.channels.setdefault("email", EmailChannel(receipt_root=log_root))

    # ---- W4 草稿绑定闸门 ------------------------------------------------

    def _assert_draft_bind(self, draft_id: str, digest: str,
                           p: dict[str, Any]) -> Result | None:
        """证明「草稿已审核、内容同一、证据未漂移、线索与目标一致」；返回失败即拦下。"""
        draft = self.dao.get_draft(draft_id)
        if draft is None:
            return Result.failure(errors.DRAFT_REVIEW_REQUIRED, f"草稿不存在：{draft_id}")
        if draft["review_state"] != "approved":
            return Result.failure(
                errors.DRAFT_REVIEW_REQUIRED,
                f"草稿状态 {draft['review_state']}，须先人工审核通过再预览")
        if draft["content_hash"] != digest:
            return Result.failure(errors.DRAFT_MISMATCH,
                                 "预览内容与已审核草稿不一致，禁止审 A 发 B")
        lead = self.dao.get_lead(draft["lead_id"])
        if lead is None:
            return Result.failure(errors.DRAFT_MISMATCH, "草稿绑定的线索已不存在")
        if lead["platform"] != p["platform"] or lead["creator_id"] != p["target_id"]:
            return Result.failure(errors.DRAFT_MISMATCH,
                                 "草稿绑定的线索与预览目标不一致，禁止跨线索挪用")
        evidence_hash = hashlib.sha256((lead["evidence"] or "").encode("utf-8")).hexdigest()
        if draft["evidence_hash"] != evidence_hash:
            return Result.failure(errors.DRAFT_MISMATCH,
                                 "线索 evidence 已变化，草稿须重新生成并重新审核")
        return None

    # ---- contact.preview ------------------------------------------------

    def preview(self, p: dict[str, Any]) -> Result:
        """只落 preview / authorized，不提交、不产生回执。"""
        try:
            guard.assert_channel_enabled(p["channel"])
            guard.assert_no_fabricated_source(p.get("source_url"), bool(p.get("has_real_source")))
        except guard.GuardError as exc:
            return Result.failure(exc.code, exc.message)

        if p.get("target_type") not in _ALLOWED_TARGET_TYPES:
            return Result.failure(errors.INVALID_PARAMS, "target_type 取值不合法")
        for key in ("account_id", "target_id", "content"):
            if not str(p.get(key) or "").strip():
                return Result.failure(errors.INVALID_PARAMS, f"{key} 必填，不猜测目标或内容")
        if p["channel"] not in self.channels:
            return Result.failure(errors.CAPABILITY_MISSING,
                                 f"通道 {p['channel']} 无可用适配器，不临时补装")

        digest = content_hash(p["content"])
        # ---- W4 审核闸门：绑定草稿时先证明「审的是这条、发的是同一条」----------
        # 手工内容（draft_id 为空）保持 P2 旧路径不变，171 项验收基线不受影响。
        draft_id = p.get("draft_id") or None
        authorized_by = p.get("authorized_by") or None
        if draft_id is not None:
            gate = self._assert_draft_bind(draft_id, digest, p)
            if gate is not None:
                return gate
            if p.get("authorized"):
                try:
                    guard.assert_draft_authorization(authorized_by)
                except guard.GuardError as exc:
                    return Result.failure(exc.code, exc.message)
        request_id = stable_request_id(
            platform=p["platform"], account_id=p["account_id"], target_id=p["target_id"],
            channel=p["channel"], content_hash=digest,
        )
        created = self.dao.create_preview(
            request_id=request_id, platform=p["platform"], account_id=p["account_id"],
            target_id=p["target_id"], target_type=p.get("target_type") or "creator",
            channel=p["channel"], content=p["content"], content_hash=digest,
            source_url=p.get("source_url"), authorized=bool(p.get("authorized")),
            draft_id=draft_id, authorized_by=authorized_by,
        )
        if not created.ok:
            return created
        # W4：同幂等键已存在且仍为 preview 时，用 guard 允许的转移升级授权，
        # 而不是重新插入或绕过状态机；手工内容旧路径同样受益。
        if (p.get("authorized") and created.data.get("action") == "existing"
                and created.data.get("state") == "preview"):
            promoted = self.dao.authorize_preview(created.data["request_id"], authorized_by)
            if not promoted.ok:
                return promoted
            created = Result.success(
                dict(created.data, state="authorized", authorized_by=authorized_by),
                evidence={"captured_at": _now(), "source": "interaction.preview",
                          "note": "preview → authorized 显式授权；预览 ≠ 提交"},
            )
        return Result.success(
            dict(created.data, evidence_level="none", receipt_path=None),
            evidence={"captured_at": _now(), "source": "interaction.preview",
                      "note": "仅预览/授权，不代表已发送；预览 ≠ 提交"},
        )

    # ---- contact.confirm ------------------------------------------------

    def confirm(self, p: dict[str, Any]) -> Result:
        """校验授权 + 预览一致性 + 幂等，再按回执推进状态（附录 B）。"""
        request = self.dao.get_request(p["request_id"])
        if request is None:
            return Result.failure(errors.DUPLICATE, f"请求不存在：{p['request_id']}")
        try:
            guard.assert_no_resend(request["state"])
        except guard.GuardError as exc:
            return Result.failure(exc.code, exc.message)
        if request["state"] not in _CONFIRMABLE_STATES:
            return Result.failure(errors.DUPLICATE, f"状态 {request['state']} 不可提交")
        if request["content_hash"] != p["content_hash"]:
            return Result.failure(errors.PREVIEW_MISMATCH,
                                 "内容或目标已变化，预览不一致，须重新走预览")
        if not self.dao.has_authorization(request):
            return Result.failure(errors.AUTH_MISSING, "缺少用户授权，预览不等于授权提交")
        # W4：确认时复核草稿仍已审核且哈希一致，防止审核后草稿/内容被替换
        if request.get("draft_id"):
            draft = self.dao.get_draft(request["draft_id"])
            if draft is None or draft["review_state"] != "approved":
                return Result.failure(errors.DRAFT_REVIEW_REQUIRED,
                                     "绑定草稿未处于已审核状态，停止提交")
            if draft["content_hash"] != request["content_hash"]:
                return Result.failure(errors.DRAFT_MISMATCH,
                                     "草稿内容与预览不一致，须重新预览")
        if self.dao.target_has_pending_or_success(
            request["platform"], request["target_id"],
            exclude_request_id=request["request_id"],
        ):
            return Result.failure(errors.DUPLICATE, "该目标已有成功或未知结果，先处理原任务")

        channel = self.channels.get(request["channel"])
        if channel is None:
            return Result.failure(errors.CAPABILITY_MISSING,
                                 f"通道 {request['channel']} 未启用，显式报告能力缺口")

        # L2 会话闸门：缺前置分类上报，不推进状态、不落回执、不自动补装会话。
        # L1 email 无 preflight，行为与 P2 完全一致。
        preflight = getattr(channel, "preflight", None)
        if preflight is not None:
            gate = preflight(dict(request))
            if not gate.ok:
                return gate

        # 按状态链推进，每一步都过 guard.assert_transition
        current = request["state"]
        if current not in _PREPARE_CHAIN:
            return Result.failure(errors.AUTH_MISSING, "未授权状态不可进入提交链")
        for state in _PREPARE_CHAIN[_PREPARE_CHAIN.index(current) + 1:]:
            moved = self.dao.set_state(request["request_id"], state)
            if not moved.ok:
                return moved

        receipt = channel.send(dict(request))
        data = receipt.data if receipt.ok else {}
        status = data.get("status", "unknown")
        path = data.get("path")
        error_code = data.get("error_code")
        if receipt.ok and status == "accepted":
            final = "platform_ack"
        elif status == "rejected":
            final = "rejected"
        else:
            final = "unknown"  # 结果不明保留回执，不重复发送
        moved = self.dao.set_state(request["request_id"], final,
                                   receipt_path=path, error_code=error_code)
        if not moved.ok:
            return moved
        return Result.success(
            {"request_id": request["request_id"], "state": final,
             "evidence_level": guard.EVIDENCE_BY_STATE[final],
             "receipt_path": path, "status": status},
            evidence={"captured_at": _now(), "source": "interaction.confirm",
                      "note": "platform-ack 仅代表平台受理，不代表送达、已读或回应"},
        )

    # ---- contact.status -------------------------------------------------

    def status(self, p: dict[str, Any]) -> Result:
        """只读本地回执，不查询平台送达，不虚构核验结果。"""
        request = self.dao.get_request(p["request_id"])
        if request is None:
            return Result.failure(errors.DUPLICATE, f"请求不存在：{p['request_id']}")
        keys = ("request_id", "state", "evidence_level", "receipt_path", "error_code",
                "authorized_at", "authorized_by", "draft_id", "submitted_at",
                "channel", "target_id", "updated_at")
        return Result.success(
            {k: request.get(k) for k in keys},
            evidence={"source": "interaction.status",
                      "note": "只读本地状态；无送达/历史查询接口，不虚构核验"},
        )

    # ---- 受控推进（W6 收口；注册为 contact.advance 工具）----------------

    def advance(self, request_id: str, state: str, *, reply_id: str | None = None,
                operator: str | None = None, user_confirmed: bool = False,
                note: str | None = None) -> Result:
        """W6 收口后只支持两种受控推进：

        - `platform_ack → business_response`：必须带已匹配该请求的真实回复 `reply_id`，
          由 `DAO.advance_with_reply` 复核，不人工改库；
        - `business_response → user_confirmed`：须 `operator` + `user_confirmed=True`。

        其余转移（包括旧的 `advance(rid, "platform_ack")`）一律拒绝。
        """
        request = self.dao.get_request(request_id)
        if request is None:
            return Result.failure(errors.DUPLICATE, f"请求不存在：{request_id}")
        try:
            guard.assert_contact_advance(request["state"], state, reply_id=reply_id,
                                         user_confirmed=user_confirmed, operator=operator)
        except guard.GuardError as exc:
            return Result.failure(exc.code, exc.message)
        if state == "business_response":
            return self.dao.advance_with_reply(
                request_id, str(reply_id), operator=(operator or "contact.advance"),
                note=note)
        return self.dao.advance_to_user_confirmed(request_id, operator=str(operator),
                                                  note=note)
