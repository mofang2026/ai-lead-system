"""云端模型客户端：OpenAI 兼容 `/chat/completions`，零第三方依赖（标准库 http.client）。

与 `adapters/llm.py`（本地 Ollama）并列，共用 `LLMError` 错误分类与
`parse_json_object` 解析，因此 `LLMJudge` / `FallbackJudge` / `DraftGenerator`
不用改就能挂云端客户端：超时 / 不可达 / 输出不合规同样显式降级并上报。

安全边界：
- 明文 API Key 只存在于本进程内存（由 `model_settings.client_config()` 传入），
  不写日志、不回显、不进错误信息；错误体里的敏感串统一替换成 `[REDACTED]`；
- 连接由本模块持有并在 `finally` 中 `close()`，不留未关闭 socket；
- 端点 / 密钥合法性由 `model_settings` 在**调用前**校验，本模块只负责发一次请求，
  不重试、不伪造答案、不改任何业务状态。
"""
from __future__ import annotations

import ipaddress
import json
import os
import socket
import time
from dataclasses import dataclass, field
from http.client import HTTPConnection, HTTPSConnection
from typing import Any
from urllib.parse import urlsplit
from urllib.request import getproxies

from src.adapters.llm import LLMError, parse_json_object

DEFAULT_TIMEOUT = 60.0
MAX_ERROR_BODY = 300

# 代理来源优先级：显式配置 > 环境变量 > 系统代理 > 本机常见端口探测。
# `http.client` 不会自己读代理，云端端点又常常在默认网络上不可直连，所以这一层必须显式实现，
# 否则「设置页填对了也照样超时」。走 CONNECT 隧道（`set_tunnel`），零第三方依赖不变。
PROXY_ENV_KEYS = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")
NO_PROXY_ENV_KEYS = ("NO_PROXY", "no_proxy")
# 常见本地代理监听口：Clash Verge(7897/7890)、V2Ray(1080/1081)、SSR(1080)、http 代理(8080/20171)
LOCAL_PROXY_PORTS = (7897, 7890, 1080, 1081, 20171)


def _in_private_network(host: str) -> bool:
    """回环 / 内网 / 保留地址一律直连：本机探测与内网服务不该被塞进代理。"""
    candidate = (host or "").strip().lower()
    if candidate in ("localhost", "localhost.localdomain") or candidate.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(candidate)
    except ValueError:
        return False
    return (ip.is_private or ip.is_loopback or ip.is_link_local
            or ip.is_reserved or ip.is_multicast)


def _parse_proxy(raw: str) -> tuple[str, int] | None:
    """`http://host:port` / `host:port` → (host, port)；socks 等本模块不支持的协议返回 None。"""
    value = str(raw or "").strip()
    if not value:
        return None
    if "://" not in value:
        value = "http://" + value
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return None
    if (parts.scheme or "").lower() not in ("http", "https"):
        return None      # socks5 需要额外协议栈：宁可直连暴露失败，也不假装走通
    host = (parts.hostname or "").strip()
    if not host:
        return None
    return host, port or 80


def _no_proxy_hit(host: str, port: int) -> bool:
    raw = ""
    for key in NO_PROXY_ENV_KEYS:
        raw = os.environ.get(key, "") or raw
        if raw:
            break
    target = (host or "").strip().lower()
    for entry in [item.strip().lower() for item in raw.replace(";", ",").split(",") if item.strip()]:
        if entry == "*":
            return True
        entry_host = entry.rsplit(":", 1)[0] if entry.count(":") == 1 else entry
        if target == entry_host.lstrip(".") or f"{target}:{port}" == entry:
            return True
        if entry_host.startswith(".") and target.endswith(entry_host):
            return True
        if not entry_host.startswith(".") and target.endswith("." + entry_host):
            return True
    return False


def _local_proxy() -> tuple[str, int] | None:
    """本机有没有常见代理端口在监听——有就说明用户开着代理客户端。"""
    for port in LOCAL_PROXY_PORTS:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                return "127.0.0.1", port
        except OSError:
            continue
    return None


def resolve_proxy(host: str, port: int, explicit: str = "") -> tuple[str, int] | None:
    """为一次公网请求选出代理：显式配置 → 环境变量 → 系统代理 → 本机端口探测 → None(直连)。

    刻意「先代理后直连」：命中代理一次就能通；全部没有代理迹象才直连。这样程序行为与用户
    在 Clash / 系统代理里的开关保持一致，换模型时不需要再回到设置页配代理。
    """
    if not host or _in_private_network(host) or _no_proxy_hit(host, port):
        return None
    parsed = _parse_proxy(explicit)
    if parsed:
        return parsed
    for key in PROXY_ENV_KEYS:
        parsed = _parse_proxy(os.environ.get(key, ""))
        if parsed:
            return parsed
    try:
        system = getproxies()
    except Exception:              # 注册表读不出来就继续往下试，不因此判定失败
        system = {}
    for key in ("https", "http", "all"):
        parsed = _parse_proxy(str(system.get(key, "")))
        if parsed:
            return parsed
    return _local_proxy()


@dataclass
class CloudChatClient:
    endpoint: str = ""
    chat_path: str = "/v1/chat/completions"
    model: str = ""
    api_key: str = ""
    timeout: float = DEFAULT_TIMEOUT
    temperature: float = 0.0
    max_tokens: int = 256
    json_mode: bool = False
    proxy: str = ""
    # 最近一次请求实际走的路径（"direct" / "proxy host:port"），只用于探测结果与排障，
    # 不含任何凭据，可以安全回给面板。
    last_route: str = field(default="", init=False)

    def _request_path(self, parts: Any) -> str:
        base = parts.path.rstrip("/") if parts.path not in ("", "/") else ""
        path = (self.chat_path or "/v1/chat/completions").strip()
        if base and path.startswith(base + "/"):
            return path
        # 常见误填：把「补全路径」填成目录（`/v1`）。那样请求会落到模型列表上并 404，
        # 这里按 OpenAI 兼容口径补全，省得用户为了一个斜杠反复回来改设置。
        if path.rstrip("/").endswith(("/v1", "/v1beta", "/openai/v1")):
            path = path.rstrip("/") + "/chat/completions"
        return base + (path if path.startswith("/") else "/" + path)

    def _payload(self, system: str, user: str) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "stream": False,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
        }
        # 部分 OpenAI 兼容服务不认 response_format，关闭时靠 prompt + parse_json_object 兜底
        if self.json_mode:
            body["response_format"] = {"type": "json_object"}
        return body

    def chat(self, system: str, user: str) -> str:
        if not self.api_key:
            raise LLMError("config", "缺少 API Key：请先在「设置 → 云端模型」里配置")
        if not self.endpoint or not self.model:
            raise LLMError("config", "云端模型配置不完整（端点 / 模型名）")
        parts = urlsplit(self.endpoint)
        if parts.scheme not in ("http", "https"):
            raise LLMError("config", "端点协议只支持 http/https")
        cls = HTTPSConnection if parts.scheme == "https" else HTTPConnection
        host = parts.hostname or ""
        port = parts.port or (443 if parts.scheme == "https" else 80)
        path = self._request_path(parts)
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }
        body = json.dumps(self._payload(system, user), ensure_ascii=False).encode("utf-8")
        # 只有 https 目标才值得走隧道；http 目标保持原直连行为（云端端点在校验层已被限定为 https）
        proxy = resolve_proxy(host, port, self.proxy) if parts.scheme == "https" else None
        conn: HTTPConnection | HTTPSConnection
        if proxy:
            proxy_host, proxy_port = proxy
            conn = HTTPSConnection(proxy_host, proxy_port, timeout=self.timeout)
            conn.set_tunnel(host, port)
            self.last_route = f"proxy {proxy_host}:{proxy_port}"
        else:
            conn = cls(host, parts.port, timeout=self.timeout)
            self.last_route = "direct"
        via_proxy = self.last_route.startswith("proxy")
        try:
            conn.request("POST", path, body=body, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            status = resp.status
        except (socket.timeout, TimeoutError) as exc:
            hint = "（走代理仍未连通，请检查代理客户端出口）" if via_proxy else ""
            raise LLMError("timeout", f"云端模型调用超时（{self.timeout}s）：{exc}{hint}") from exc
        except OSError as exc:
            hint = f"（路由={self.last_route}）" if via_proxy else ""
            raise LLMError("connection", f"云端模型连接失败：{exc}{hint}") from exc
        finally:
            conn.close()
        if status != 200:
            detail = _safe_detail(raw, self.api_key)
            raise LLMError("http_error", f"云端模型 HTTP {status}：{detail}")
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise LLMError("invalid_response", f"云端模型返回非 JSON：{exc}") from exc
        content = _extract_content(data)
        if not isinstance(content, str) or not content.strip():
            raise LLMError("empty_content", "云端模型返回空 content")
        return content

    def chat_json(self, system: str, user: str) -> dict[str, Any]:
        return parse_json_object(self.chat(system, user))


def _extract_content(data: Any) -> str | None:
    """OpenAI 兼容响应：`choices[0].message.content`；也容忍 `choices[0].text`。"""
    if not isinstance(data, dict):
        return None
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    first = choices[0]
    if not isinstance(first, dict):
        return None
    message = first.get("message")
    if isinstance(message, dict) and isinstance(message.get("content"), str):
        return message["content"]
    text = first.get("text")
    return text if isinstance(text, str) else None


def _safe_detail(raw: bytes, api_key: str) -> str:
    """错误体截断 + 凭据擦除；不把上游原文原样抛给前端。"""
    text = raw[:MAX_ERROR_BODY].decode("utf-8", "replace").strip()
    if api_key:
        text = text.replace(api_key, "[REDACTED]")
    try:
        data = json.loads(text)
        err = data.get("error") if isinstance(data, dict) else None
        if isinstance(err, dict) and err.get("message"):
            text = str(err["message"])[:MAX_ERROR_BODY]
        elif isinstance(err, str):
            text = err[:MAX_ERROR_BODY]
    except (ValueError, TypeError):
        pass
    return (text or "无错误详情")[:MAX_ERROR_BODY]


def from_config(cfg: dict[str, Any]) -> CloudChatClient:
    """从 `model_settings.client_config()` 的字典构造客户端。"""
    return CloudChatClient(
        endpoint=cfg.get("endpoint", ""),
        chat_path=cfg.get("chat_path", "/v1/chat/completions"),
        model=cfg.get("model", ""),
        api_key=cfg.get("api_key", ""),
        timeout=float(cfg.get("timeout", DEFAULT_TIMEOUT)),
        temperature=float(cfg.get("temperature", 0.0)),
        max_tokens=int(cfg.get("max_tokens", 256)),
        json_mode=bool(cfg.get("json_mode", False)),
        proxy=str(cfg.get("proxy", "") or ""),
    )


def test_connection(client: CloudChatClient) -> dict[str, Any]:
    """连通性探测：一次极简 JSON 往返，不写库、不落盘、不改业务状态。"""
    started = time.time()
    out: dict[str, Any] = {
        "ok": False, "model": client.model, "endpoint": client.endpoint,
        "latency_ms": 0, "content_preview": "", "usage": {}, "route": "",
    }
    try:
        data = client.chat_json(
            "你是一个连通性探针。只输出一个 JSON 对象，不要任何解释文字。",
            '请严格返回：{"ok": true}',
        )
    except LLMError as exc:
        out.update({"error": str(exc), "kind": exc.kind, "route": client.last_route,
                    "latency_ms": int((time.time() - started) * 1000)})
        return out
    out["ok"] = True
    out["route"] = client.last_route
    out["content_preview"] = json.dumps(data, ensure_ascii=False)[:200]
    out["latency_ms"] = int((time.time() - started) * 1000)
    return out
