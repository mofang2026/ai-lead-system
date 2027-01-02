"""L2 平台私信/评论工作流（方案 §6.3 / §8 #7 #8 #10；基线 expert-bd interaction.md）。

复用 P2 的 `contact.preview` / `contact.confirm` / `contact.status` 状态机：
本类实现 ChannelAdapter 的 send()，并额外提供 preflight() 会话闸门钩子。
Interaction.confirm 在推进提交链之前调用 preflight，缺口时不推进状态、不落回执、
不自动补装会话；通过后由适配器一次发送，回执决定 platform_ack / unknown / rejected。

工程内不含 Camoufox、签名算法、验证码求解或会话池实现：
会话与签名材料只以「引用名」登记，外部运行库/Runtime 负责实际保管与刷新。
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from src import errors, guard
from src.adapters.platform_write import FakePlatformAdapter, PlatformWriteAdapter
from src.result import Result


def _now() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


class PlatformWrite:
    """L2 通道门面：capabilities / status / prepare / preflight / send。"""

    channel = "platform"       # ChannelAdapter 内部标识；实际通道取 request["channel"]

    def __init__(self, dao: Any, adapter: PlatformWriteAdapter | None = None,
                 log_root: str | Path | None = None) -> None:
        self.dao = dao
        self.adapter = adapter or FakePlatformAdapter()
        self.log_root = Path(log_root) if log_root is not None else None

    # ---- platform.capabilities / platform.status ------------------------

    def capabilities(self) -> Result:
        matrix = {p: sorted(c) for p, c in guard.PLATFORM_WRITE_CAPABILITY.items()}
        return Result.success(
            {"enabled_channels": sorted(guard.ENABLED_CHANNELS),
             "l2_channels": sorted(guard.L2_CHANNELS),
             "capability_matrix": matrix,
             "unsupported": ["kuaishou", "weibo", "youtube", "x"],
             "prerequisites": ["登录会话池引用", "Relay 签名材料引用",
                               "ticket-guard（TikTok 与评论写操作）", "OFB_KEY 中转凭证引用"],
             "note": ("未接入组合显式报告能力缺口，不改走浏览器或其他账号补发；"
                      "Relay 只算签名，平台请求由客户端发出；工程不内嵌反指纹浏览器")},
            evidence={"captured_at": _now(), "source": "platform_write.capabilities"},
        )

    def status(self) -> Result:
        return Result.success(
            {"sessions": self.dao.list_platform_sessions(),
             "events": self.dao.list_platform_events(),
             "enabled_channels": sorted(guard.ENABLED_CHANNELS),
             "disabled_channels": sorted(guard.DISABLED_CHANNELS)},
            evidence={"captured_at": _now(), "source": "platform_write.status",
                      "note": "只读本地会话引用与脱敏事件；不查询平台送达或历史"},
        )

    # ---- platform.prepare ---------------------------------------------

    def prepare(self, p: dict[str, Any]) -> Result:
        """用户确认后登记会话/签名材料引用；只存引用名，不落地凭据值。"""
        platform, channel = p.get("platform"), p.get("channel")
        failure = self._guard(guard.assert_platform_write_scope, platform, channel)
        if failure is not None:
            return failure
        session_ref = p.get("session_ref")
        if not isinstance(session_ref, str) or not session_ref.strip():
            self._event("prepare", platform, channel,
                        error_code=errors.SESSION_REQUIRED, detail="缺少 session_ref")
            return Result.failure(errors.SESSION_REQUIRED,
                                 "缺少 session_ref：只登记引用名，不接收会话内容")
        result = self.dao.upsert_platform_session(
            platform=platform, channel=channel, session_ref=session_ref.strip(),
            signing_ref=p.get("signing_ref"), ticket_guard_ref=p.get("ticket_guard_ref"),
            ofb_key_ref=p.get("ofb_key_ref"),
            user_confirmed=bool(p.get("user_confirmed")),
        )
        if not result.ok:
            self._event("prepare", platform, channel,
                        error_code=result.error["code"], detail="闸门拒绝，未登记会话引用")
            return result
        self._event("prepare", platform, channel,
                    detail=f"登记引用 {session_ref}；凭据值不入对话/报告/回执")
        return Result.success(
            dict(result.data,
                 note="会话引用已登记；仍需 preflight 检查签名材料与 ticket-guard"),
            evidence={"captured_at": _now(), "source": "platform_write.prepare"},
        )

    # ---- preflight（Interaction.confirm 的闸门钩子）----------------------

    def preflight(self, request: dict[str, Any]) -> Result:
        """提交链之前的会话闸门：缺任一前置分类上报，不临时补装、不改走浏览器补造。"""
        platform, channel = request.get("platform"), request.get("channel")
        failure = self._guard(guard.assert_platform_write_scope, platform, channel)
        if failure is not None:
            self._event("preflight", platform, channel,
                        request_id=request.get("request_id"),
                        error_code=(failure.error or {})["code"], detail="平台/通道组合未接入")
            return failure
        failure = self._guard(guard.assert_platform_target,
                              platform=platform, channel=channel,
                              target_id=request.get("target_id", ""))
        if failure is not None:
            self._event("preflight", platform, channel,
                        request_id=request.get("request_id"),
                        error_code=(failure.error or {})["code"], detail="目标 ID 不符合工具说明")
            return failure
        materials = self._materials_for(request)
        if materials is None:
            self._event("preflight", platform, channel,
                        request_id=request.get("request_id"),
                        error_code=errors.SESSION_REQUIRED,
                        detail="无已确认的登录会话池引用")
            return Result.failure(errors.SESSION_REQUIRED,
                                 "无已确认登录会话引用；按工具返回停止，不临时补装")
        failure = self._guard(guard.assert_session_materials, materials)
        if failure is not None:
            self._event("preflight", platform, channel,
                        request_id=request.get("request_id"),
                        error_code=(failure.error or {})["code"], detail="会话材料引用不合法")
            return failure
        ready = self.adapter.check_session(
            materials, platform=str(platform), channel=str(channel))
        self._event("preflight", platform, channel,
                    request_id=request.get("request_id"),
                    outcome="ready" if ready.ok else "gap",
                    error_code=None if ready.ok else (ready.error or {})["code"],
                    detail="会话就绪；Relay 只算签名" if ready.ok else "前置材料缺口，分类上报")
        return ready

    # ---- send（ChannelAdapter 契约）-------------------------------------

    def send(self, request: dict[str, Any]) -> Result:
        """一次发送；验证码/限频/账号限制按适配器返回停止，不自动重试。"""
        materials = self._materials_for(request) or {}
        result = self.adapter.send(dict(request), materials)
        outcome = (result.data or {}).get("outcome", "unknown")
        error_code = (result.data or {}).get("error_code")
        self._event("send", request.get("platform"), request.get("channel"),
                    request_id=request.get("request_id"), outcome=outcome,
                    error_code=error_code,
                    detail="平台请求由客户端发出；accepted 仅表示平台受理")
        return result

    # ---- 内部 ----------------------------------------------------------

    def _materials_for(self, request: dict[str, Any]) -> dict[str, str] | None:
        """只准备当前动作需要的会话与安全材料，不混用其他平台/账号凭据。"""
        platform, channel = request.get("platform"), request.get("channel")
        sessions = [s for s in self.dao.list_platform_sessions(enabled_only=True)
                    if s["platform"] == platform and s["channel"] == channel]
        if not sessions:
            return None
        row = sessions[0]
        return {k: v for k, v in (
            ("session_ref", row["session_ref"]), ("signing_ref", row["signing_ref"]),
            ("ticket_guard_ref", row["ticket_guard_ref"]),
            ("ofb_key_ref", row["ofb_key_ref"]),
        ) if v}

    @staticmethod
    def _guard(fn, *args: Any, **kwargs: Any) -> Result | None:
        try:
            fn(*args, **kwargs)
            return None
        except guard.GuardError as exc:
            return Result.failure(exc.code, exc.message)

    def _event(self, action: str, platform: str | None, channel: str | None,
               **kwargs: Any) -> None:
        self.dao.record_platform_event(action, platform=platform, channel=channel, **kwargs)
