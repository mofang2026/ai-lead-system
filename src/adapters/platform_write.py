"""L2 平台私信/评论适配层（方案 §6.3；基线 expert-bd interaction.md）。

与 L1 `email`、#9 `verification` 对称：默认 `FakePlatformAdapter` 零外部动作，
`RelayPlatformAdapter` 为显式可选实现（CLI `--platform-adapter relay`）。

铁律（基线 interaction.md / AGENTS.md）：
- Relay **只计算签名**，平台请求仍由客户端发出；工程内不实现签名算法、不切本地签名、
  不把 Relay 错误当作登出，也不内嵌 Camoufox/Chromium 或另建浏览器缓存。
- 只准备当前动作需要的会话与安全材料，不混用 Creator Cookie、不从其他账号拼凭据。
- 缺少部署入口、OFB_KEY、签名材料、ticket-guard、配额或权限时**分别报告对应缺口**。
- 验证码、限频、账号限制或连接异常按工具返回停止，不自动解验证码、不换账号或渠道重试。
- 凭据与原始敏感回包不进对话、不入报告、不写回执；原始回包只留 raw_ref。
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from src import errors, guard
from src.result import Result

MAX_RAW_CHARS = 4000


def _now() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _evidence(source: str) -> dict[str, str]:
    return {"captured_at": _now(), "source": source}


def _receipt_dir(root: str | Path | None = None) -> Path:
    base = Path(root) if root is not None else Path(
        os.environ.get("LOG_DIR", str(Path(__file__).resolve().parent.parent.parent / "logs")))
    return base / "receipts"


def _write_receipt(root: Path, request: dict[str, Any], *, status: str,
                   accepted: bool, error_code: str | None, outcome: str) -> str:
    """#10：只写结构化事实，不写正文全文、凭据或原始回包。"""
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"platform-{request['request_id']}.json"
    payload = {
        "request_id": request["request_id"],
        "channel": request["channel"],
        "platform": request["platform"],
        "account_id": request["account_id"],
        "target_id": request["target_id"],
        "content_hash": request["content_hash"],
        "status": status,
        "accepted": accepted,
        "outcome": outcome,
        "error_code": error_code,
        "captured_at": _now(),
        "note": "本地脱敏回执；accepted 仅表示平台受理，不代表送达、已读或回应",
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(path)


class PlatformWriteAdapter(Protocol):
    """L2 适配层唯一契约：会话就绪检查 + 一次发送。

    send 返回 data 需含 `status` / `path` / `error_code`，供 interaction.confirm
    按回执推进状态；`status=accepted` 只能推到 platform_ack。
    """

    def check_session(self, materials: dict[str, str], *, platform: str,
                      channel: str) -> Result: ...

    def send(self, request: dict[str, Any], materials: dict[str, str]) -> Result: ...


class FakePlatformAdapter:
    """可注入结果与缺口的本地适配器；不执行任何外部命令或网络请求。"""

    def __init__(self, *, outcome: str = "accepted",
                 receipt_root: str | Path | None = None,
                 missing: str | None = None) -> None:
        if outcome not in guard.PLATFORM_SEND_OUTCOMES:
            raise ValueError(f"outcome 必须是 {sorted(guard.PLATFORM_SEND_OUTCOMES)}")
        self.outcome = outcome
        self.missing = missing          # session/signing/ticket_guard/ofb_key 缺口注入
        self.root = _receipt_dir(receipt_root)
        self.send_calls = 0

    def check_session(self, materials: dict[str, str], *, platform: str,
                      channel: str) -> Result:
        if self.missing == "session" or not materials.get("session_ref"):
            return Result.failure(errors.SESSION_REQUIRED, "缺少登录会话池引用，按工具返回停止")
        if self.missing == "signing" or not materials.get("signing_ref"):
            return Result.failure(errors.SIGNING_MATERIAL_MISSING,
                                 "缺少 Relay 签名材料引用；不切本地签名、不改走浏览器补造")
        if self.missing == "ofb_key" or not materials.get("ofb_key_ref"):
            return Result.failure(errors.CAPABILITY_MISSING,
                                 "缺少部署入口/OFB_KEY 引用；报告对应缺口，不把 Relay 错误当作登出")
        if (self.missing == "ticket_guard" or platform == "tiktok") \
                and not materials.get("ticket_guard_ref"):
            return Result.failure(errors.TICKET_GUARD_MISSING,
                                 "写操作需要同次登录的 ticket-guard 材料")
        return Result.success(
            {"ready": True, "platform": platform, "channel": channel,
             "signing_by": "Relay（假适配器模拟；工程内不计算签名）",
             "note": "只准备当前动作需要的会话与安全材料，不混用账号凭据"},
            evidence=_evidence("platform_write.check_session"),
        )

    def send(self, request: dict[str, Any], materials: dict[str, str]) -> Result:
        self.send_calls += 1
        outcome = self.outcome
        error_code = guard.PLATFORM_OUTCOME_ERROR.get(outcome) or None
        accepted = outcome == "accepted"
        status = "accepted" if accepted else ("rejected" if outcome == "rejected" else "unknown")
        # #5：验证码/限频/账号限制/连接异常按工具返回停止，不做任何自动重试或识别
        path = _write_receipt(self.root, request, status=status, accepted=accepted,
                              error_code=error_code, outcome=outcome)
        return Result.success(
            {"accepted": accepted, "status": status, "path": path,
             "error_code": error_code, "outcome": outcome,
             "channel": request["channel"], "platform": request["platform"]},
            evidence=dict(_evidence("platform_write.send"),
                          raw_ref=f"logs/receipts/platform-{request['request_id']}.json",
                          note="平台请求由客户端发出；Relay 只算签名，不把 Relay 错误当作登出"),
        )


class RelayPlatformAdapter:
    """显式可选的外部网关实现：Relay 只算签名，平台 HTTP 由本客户端发出。

    需环境变量 `XIAOBEI_RELAY_URL` / `XIAOBEI_PLATFORM_API` / `OFB_KEY`；
    值不进对话、不入报告、不写回执。默认 CLI 不启用，缺配置一律分类报缺口。
    工程内不含签名算法、验证码求解、浏览器或 Chromium 缓存。
    """

    def __init__(self, *, receipt_root: str | Path | None = None,
                 raw_root: str | Path | None = None,
                 env: dict[str, str] | None = None) -> None:
        self.env = env if env is not None else dict(os.environ)
        self.root = _receipt_dir(receipt_root)
        default_raw = Path(__file__).resolve().parent.parent.parent / "logs" / "platform" / "raw"
        self.raw_root = Path(raw_root) if raw_root is not None else default_raw

    @staticmethod
    def _post(url: str, payload: dict[str, Any], headers: dict[str, str]) -> tuple[int, str]:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, resp.read(MAX_RAW_CHARS).decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(MAX_RAW_CHARS).decode("utf-8", "replace")
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            return -1, f"{type(exc).__name__}: {exc}"

    def check_session(self, materials: dict[str, str], *, platform: str,
                      channel: str) -> Result:
        if not materials.get("session_ref"):
            return Result.failure(errors.SESSION_REQUIRED, "缺少登录会话池引用")
        if not self.env.get("OFB_KEY"):
            return Result.failure(errors.CAPABILITY_MISSING,
                                 "缺少 OFB_KEY 中转凭证；报告对应缺口，不切本地签名")
        if not materials.get("signing_ref") or not self.env.get("XIAOBEI_RELAY_URL"):
            return Result.failure(errors.SIGNING_MATERIAL_MISSING,
                                 "缺少 Relay 部署入口或签名材料引用；不切本地签名、不改走浏览器补造")
        if (platform == "tiktok" or channel == "comment") \
                and not materials.get("ticket_guard_ref"):
            return Result.failure(errors.TICKET_GUARD_MISSING,
                                 "写操作需要同次登录的 ticket-guard 材料")
        if not self.env.get("XIAOBEI_PLATFORM_API"):
            return Result.failure(errors.CAPABILITY_MISSING,
                                 "缺少平台请求入口；平台 HTTP 由客户端发出，不内嵌浏览器")
        return Result.success(
            {"ready": True, "platform": platform, "channel": channel,
             "signing_by": "Relay（只计算签名）",
             "note": "平台请求留客户端；不把 Relay 错误当作登出、不从其他账号拼凭据"},
            evidence=_evidence("platform_write.check_session"),
        )

    def send(self, request: dict[str, Any], materials: dict[str, str]) -> Result:
        ready = self.check_session(materials, platform=request["platform"],
                                   channel=request["channel"])
        if not ready.ok:
            return ready
        # 1) 向 Relay 只请求签名；任何 Relay 异常单独上报，不误判为登出
        code, raw = self._post(
            self.env["XIAOBEI_RELAY_URL"],
            {"platform": request["platform"], "channel": request["channel"],
             "account_ref": request["account_id"], "signing_ref": materials.get("signing_ref"),
             "request_id": request["request_id"]},
            {"Content-Type": "application/json",
             "X-OFB-Key": self.env.get("OFB_KEY", "")},
        )
        if code != 200:
            return Result.failure(errors.RELAY_ERROR,
                                 "Relay 签名失败；按工具返回停止，不切本地签名、不当作登出")
        # 2) 平台请求由客户端发出；不内嵌浏览器、不自动解验证码、不换渠道重试
        code, raw = self._post(
            self.env["XIAOBEI_PLATFORM_API"],
            {"platform": request["platform"], "channel": request["channel"],
             "target_id": request["target_id"], "content": request["content"],
             "request_id": request["request_id"], "signature": raw[:512]},
            {"Content-Type": "application/json"},
        )
        if code == -1:
            outcome, error_code = "connection_error", errors.CONNECTION_ERROR
        elif code in (401, 403):
            outcome, error_code = "no_permission", errors.NO_PERMISSION
        elif code == 429:
            outcome, error_code = "rate_limited", errors.RATE_LIMITED
        elif code == 402:
            outcome, error_code = "quota_exhausted", errors.QUOTA_EXHAUSTED
        elif 200 <= code < 300:
            outcome, error_code = "accepted", None
        else:
            outcome, error_code = "unknown", errors.UNKNOWN_RESULT
        accepted = outcome == "accepted"
        status = "accepted" if accepted else "unknown"
        # 原始回包只留 raw_ref，不进上下文/报告
        self.raw_root.mkdir(parents=True, exist_ok=True)
        raw_ref = self.raw_root / f"{request['request_id']}.txt"
        raw_ref.write_text(raw[:MAX_RAW_CHARS], encoding="utf-8")
        path = _write_receipt(self.root, request, status=status, accepted=accepted,
                              error_code=error_code, outcome=outcome)
        return Result.success(
            {"accepted": accepted, "status": status, "path": path,
             "error_code": error_code, "outcome": outcome,
             "channel": request["channel"], "platform": request["platform"]},
            evidence=dict(_evidence("platform_write.send"), raw_ref=str(raw_ref),
                          note="Relay 只算签名；平台请求由客户端发出，原始回包只留引用"),
        )
