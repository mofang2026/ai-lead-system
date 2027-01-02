"""W6 收件箱与回复检测领域（方案 §6.3 / §8 #1；基线 expert-bd interaction.md）。

职责边界：
- **收件箱是只读回执来源**：只拉取/读取外部回复，不发送、不回复、不自动解验证码，
  也不执行任何外部平台写操作。
- **平台受理 ≠ 收到回复**：`platform_ack → business_response` 必须由本模块产出的
  真实回复证据（`inbound_replies`）驱动，且匹配唯一才推进；匹配不到（unmatched）
  或多条候选（ambiguous）一律不猜，留给人工核对。
- **意图分类是确定性规则**：只用于人工作业排序与回执摘要，不构成自动动作
  （不自动回复、不自动退订、不自动重发）。
- **#10**：`reply_id` 与 `body_hash` 是稳定引用；原始凭据/收件箱凭据不入库、不入报告。
  收件箱适配器只接收业务字段（external_id / platform / target_id / body 等）。

真实回执来源：`FileInboxAdapter` 读取外部工具导出的本地 JSON 快照
（零第三方依赖、零网络、可离线复现）；`FakeInboxAdapter` 供测试与验收注入。
默认缺省为 fake，不触网。
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from src import errors, guard
from src.result import Result

CHANNELS = ("comment", "dm", "email", "manual")
INTENTS = ("positive", "neutral", "negative", "unsubscribe", "auto_reply", "unknown")
MATCH_STATUSES = ("matched", "unmatched", "ambiguous")
# 收件箱匹配只考虑仍有生命周期的请求；终态（user_confirmed/rejected/unknown）不接收回复归属
MATCHABLE_REQUEST_STATES = ("platform_ack", "business_response")
MAX_BODY_CHARS = 2000
MAX_EXTERNAL_ID_CHARS = 200
MAX_EVIDENCE_REF_CHARS = 200

# 确定性意图关键词（先判风险词，再判负面，再判正面）——只做排序/摘要，不触发自动动作
_UNSUBSCRIBE_MARKERS = (
    "退订", "退阅", "取消订阅", "不要再发", "别再发", "别发了", "勿扰",
    "unsubscribe", "stop sending", "opt out",
)
_AUTO_REPLY_MARKERS = (
    "自动回复", "自动答复", "auto-reply", "auto reply", "automatic reply",
    "out of office", "不在办公室", "休假中", "外出",
)
_NEGATIVE_MARKERS = (
    "不需要", "不感兴趣", "没兴趣", "暂时不考虑", "不考虑", "暂不合作",
    "不合作", "没有需求", "无需求", "不合适", "no thanks", "not interested",
)
_POSITIVE_MARKERS = (
    "有兴趣", "感兴趣", "可以聊", "聊聊", "方便", "报价", "怎么合作", "合作",
    "需要", "联系我", "加微信", "安排", "好的", "可以", "愿意", "想了解",
    "yes", "interested", "sounds good",
)


def _now() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def stable_reply_id(*, platform: str, account_id: str, channel: str,
                    external_id: str) -> str:
    """稳定幂等键：同一收件账号 + 通道 + 收件箱消息 ID 恒为同一编号。"""
    raw = f"{platform}|{account_id}|{channel}|{external_id}"
    return "rpl-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def classify_intent(body: str) -> str:
    """确定性意图分类：退订 > 自动回复 > 负面 > 正面 > 中性；空文本为 unknown。"""
    text = (body or "").strip().lower()
    if not text:
        return "unknown"
    if any(m in text for m in _UNSUBSCRIBE_MARKERS):
        return "unsubscribe"
    if any(m in text for m in _AUTO_REPLY_MARKERS):
        return "auto_reply"
    if any(m in text for m in _NEGATIVE_MARKERS):
        return "negative"
    if any(m in text for m in _POSITIVE_MARKERS):
        return "positive"
    return "neutral"


def normalize_reply(raw: dict[str, Any]) -> dict[str, Any]:
    """把收件箱条目收拢成入库行；缺必填或越界一律显式拒绝，不猜测补造。

    返回字段与 DAO.REPLY_COLUMNS 对齐（request_id / match_status 由工作流匹配后填）。
    """
    if not isinstance(raw, dict):
        raise guard.GuardError(errors.INVALID_PARAMS, "收件箱条目必须是结构化对象")
    platform = str(raw.get("platform") or "").strip()
    channel = str(raw.get("channel") or "").strip()
    external_id = str(raw.get("external_id") or "").strip()
    target_id = str(raw.get("target_id") or "").strip()
    account_id = str(raw.get("account_id") or "").strip()
    body = raw.get("body")
    if not platform:
        raise guard.GuardError(errors.INVALID_PARAMS, "回复缺少 platform，不猜测来源平台")
    if channel not in CHANNELS:
        raise guard.GuardError(errors.INVALID_PARAMS,
                               f"回复通道只能是 {list(CHANNELS)}")
    if not external_id:
        raise guard.GuardError(errors.INVALID_PARAMS, "回复缺少 external_id（收件箱消息 ID）")
    if len(external_id) > MAX_EXTERNAL_ID_CHARS:
        raise guard.GuardError(errors.INVALID_PARAMS, "external_id 过长")
    if not target_id:
        raise guard.GuardError(errors.INVALID_PARAMS, "回复缺少 target_id（对方 ID/地址）")
    if not isinstance(body, str) or not body.strip():
        raise guard.GuardError(errors.INVALID_PARAMS, "回复正文为空")
    body = body.strip()
    if len(body) > MAX_BODY_CHARS:
        raise guard.GuardError(errors.INVALID_PARAMS, f"回复正文超过 {MAX_BODY_CHARS} 字上限")
    received_at = raw.get("received_at")
    if received_at is not None and not isinstance(received_at, str):
        raise guard.GuardError(errors.INVALID_PARAMS, "received_at 必须是字符串或留空")
    return {
        "reply_id": stable_reply_id(platform=platform, account_id=account_id,
                                    channel=channel, external_id=external_id),
        "platform": platform,
        "account_id": account_id,
        "channel": channel,
        "external_id": external_id,
        "target_id": target_id,
        "body": body,
        "body_hash": sha256_text(body),
        "intent": classify_intent(body),
        "received_at": (received_at or "").strip() or _now(),
    }


def match_reply(reply: dict[str, Any], candidates: list[dict[str, Any]]
                ) -> tuple[str, str | None]:
    """从候选请求中决定匹配：唯一才 matched，多条为 ambiguous，0 条为 unmatched。

    candidates 由 DAO 按 platform + target_id + channel（及可选 account_id）筛选，
    且状态只能是 `MATCHABLE_REQUEST_STATES`。本函数不修改任何状态。
    """
    if len(candidates) == 1:
        return "matched", candidates[0]["request_id"]
    if len(candidates) > 1:
        return "ambiguous", None
    return "unmatched", None


class InboxAdapter(Protocol):
    """收件箱读取契约：只读，返回一次轮询到的回复列表。"""

    def poll(self, *, limit: int = 50) -> Result: ...


class FakeInboxAdapter:
    """可注入的本地收件箱；不触网、不读真实邮箱。"""

    def __init__(self, replies: list[dict[str, Any]] | None = None, *,
                 fail_with: str | None = None) -> None:
        self.replies = [dict(r) for r in (replies or [])]
        self.fail_with = fail_with
        self.poll_calls = 0

    def poll(self, *, limit: int = 50) -> Result:
        self.poll_calls += 1
        if self.fail_with:
            return Result.failure(self.fail_with,
                                  f"注入的收件箱读取失败：{self.fail_with}")
        items = self.replies[:max(1, int(limit))]
        return Result.success(
            {"replies": items, "count": len(items), "source": "fake",
             "source_ref": "inbox:fake"},
            evidence={"captured_at": _now(), "source": "inbox.fake",
                      "note": "本地注入样本；不代表真实平台回复"},
        )


class FileInboxAdapter:
    """读取外部工具导出的本地收件箱 JSON 快照（真实回执，离线可复现）。

    文件格式：`[{...}, ...]` 或 `{"replies": [{...}, ...]}`。缺文件/坏 JSON/非数组
    分别上报，不当作「没有回复」静默折叠。文件内不得含凭据（只取业务字段）。
    """

    def __init__(self, path: str | Path, *, fail_with: str | None = None) -> None:
        self.path = Path(path)
        self.fail_with = fail_with
        self.poll_calls = 0

    def poll(self, *, limit: int = 50) -> Result:
        self.poll_calls += 1
        if self.fail_with:
            return Result.failure(self.fail_with,
                                  f"注入的收件箱读取失败：{self.fail_with}")
        if not self.path.is_file():
            return Result.failure(
                errors.CAPABILITY_MISSING,
                "收件箱快照不存在：需先由外部工具导出本地 JSON 再轮询")
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return Result.failure(errors.INVALID_PARAMS,
                                  f"收件箱 JSON 无法解析：{type(exc).__name__}")
        if isinstance(payload, dict):
            items = payload.get("replies")
        else:
            items = payload
        if not isinstance(items, list):
            return Result.failure(errors.INVALID_PARAMS,
                                  "收件箱 JSON 必须是数组或 {replies: [...]}")
        ref = f"inbox:{self.path.name}"[:MAX_EVIDENCE_REF_CHARS]
        return Result.success(
            {"replies": items[:max(1, int(limit))], "count": len(items[:max(1, int(limit))]),
             "source": "file", "source_ref": ref},
            evidence={"captured_at": _now(), "source": "inbox.file", "raw_ref": ref,
                      "note": "外部导出的收件箱快照；只读，不回复、不发送"},
        )


def reply_row(row: dict[str, Any]) -> dict[str, Any]:
    """把 normalize 结果与匹配结果合成可写库行（字段与 DAO.REPLY_COLUMNS 对齐）。"""
    keys = ("reply_id", "platform", "account_id", "channel", "external_id",
            "request_id", "target_id", "match_status", "body", "body_hash",
            "intent", "evidence_ref", "received_at")
    return {k: row.get(k) for k in keys}
