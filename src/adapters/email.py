"""L1 邮件通道（方案 §6.3 通道分级 / §8 #8 #10）。

默认 `file` transport：不联网、不读取 SMTP 凭据，只把脱敏回执写到
`logs/receipts/<request_id>.json`，用于无外部动作地跑通端到端联络。
`smtp` transport 需由调用方显式构造并提供凭据；凭据不进对话、不入报告、不写回执。

零第三方依赖：SMTP 实现只用标准库 smtplib / email。
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any

from src import errors
from src.result import Result

DEFAULT_LOG_DIR = Path(__file__).resolve().parent.parent.parent / "logs"

# 回执 outcome：accepted=平台受理；unknown=结果不明；rejected=明确拒绝
OUTCOMES = ("accepted", "unknown", "rejected", "captcha", "rate_limited")
_ERROR_FOR_OUTCOME = {
    "accepted": None,
    "unknown": errors.UNKNOWN_RESULT,
    "rejected": None,
    "captcha": errors.CAPTCHA_REQUIRED,
    "rate_limited": errors.RATE_LIMITED,
}


def _now() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


def receipt_dir(root: str | Path | None = None) -> Path:
    base = Path(root) if root is not None else Path(os.environ.get("LOG_DIR", str(DEFAULT_LOG_DIR)))
    return base / "receipts"


def _write_receipt(root: Path, request: dict[str, Any], *, status: str,
                   accepted: bool, error_code: str | None) -> str:
    """#10：只写结构化事实，不写凭据、原始回包或正文全文。"""
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{request['request_id']}.json"
    payload = {
        "request_id": request["request_id"],
        "channel": request["channel"],
        "account_id": request["account_id"],
        "target_id": request["target_id"],
        "content_hash": request["content_hash"],
        "status": status,
        "accepted": accepted,
        "error_code": error_code,
        "captured_at": _now(),
        "note": "本地脱敏回执；platform-ack 仅代表平台受理，不代表送达或已读",
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(path)


class EmailChannel:
    """ChannelAdapter 实现：channel = email（L1，P2 默认启用）。"""

    channel = "email"

    def __init__(self, receipt_root: str | Path | None = None,
                 outcome: str = "accepted", transport: str = "file",
                 smtp: dict[str, str] | None = None) -> None:
        if outcome not in OUTCOMES:
            raise ValueError(f"outcome 必须是 {OUTCOMES}")
        if transport not in ("file", "smtp"):
            raise ValueError("transport 只能是 file 或 smtp")
        self.outcome = outcome
        self.transport = transport
        self.root = receipt_dir(receipt_root)
        self.smtp = dict(smtp or {})

    def _status(self) -> tuple[str, bool]:
        if self.outcome == "accepted":
            return "accepted", True
        if self.outcome == "rejected":
            return "rejected", False
        return "unknown", False  # 验证码 / 限频 / 结果不明一律按 unknown 收口

    def send(self, request: dict[str, Any]) -> Result:
        status, accepted = self._status()
        error_code = _ERROR_FOR_OUTCOME[self.outcome]
        # #5：遇到验证码或限频按适配器返回停止，不自动解验证码、不换渠道重试
        if self.transport == "smtp" and status != "rejected":
            error_code = self._send_smtp(request) or error_code

        path = _write_receipt(self.root, request, status=status,
                              accepted=accepted, error_code=error_code)
        return Result.success(
            {"accepted": accepted, "status": status, "path": path,
             "error_code": error_code, "channel": self.channel},
            evidence={"captured_at": _now(), "source": "email_channel",
                      "raw_ref": f"logs/receipts/{request['request_id']}.json"},
        )

    def _send_smtp(self, request: dict[str, Any]) -> str | None:
        """真实发送仅在显式启用 smtp 时发生；缺凭据返回能力缺口，不猜测配置。"""
        host, user, password = (self.smtp.get(k) for k in ("host", "user", "password"))
        if not (host and user and password):
            return errors.CAPABILITY_MISSING
        try:
            import smtplib
            from email.message import EmailMessage

            msg = EmailMessage()
            msg["From"] = self.smtp.get("from") or user
            msg["To"] = request["target_id"]
            msg["Subject"] = self.smtp.get("subject") or "合作咨询"
            msg.set_content(request["content"])
            with smtplib.SMTP(host, int(self.smtp.get("port", "25")), timeout=10) as client:
                if self.smtp.get("starttls") == "1":
                    client.starttls()
                client.login(user, password)
                client.send_message(msg)
            return None
        except Exception:
            # 发送异常按结果不明收口，不为取得回执重复发送
            return errors.UNKNOWN_RESULT
