"""W2b 本地 LLM 客户端：Ollama /api/chat，零第三方依赖（只用标准库 http.client）。

连接由本模块显式持有并在 finally 中 close：原先 urllib.request.urlopen 在读响应超时时
拿不到响应对象、底层 http.client 连接只能等 GC，会留一条 `ResourceWarning: unclosed
<socket.socket ...>`（工程化清单「修 llm.py socket 泄漏」）。

只做一件事：发一条 system + user 消息，要求模型返回严格 JSON，并把响应解析成 dict。
任何超时 / 连接失败 / HTTP 错误 / 非 JSON / 空内容都抛 `LLMError(kind=...)`，
由上层 `FallbackJudge` 显式降级并上报，不静默重试、不伪造答案。

注意（实测 qwen3.5:4b）：
- 思考型模型默认会先输出 thinking，短 num_predict 下 content 为空；请求里必须显式
  `think: false` 才会直接返回 JSON；
- 首次调用包含模型冷加载，可能数十秒到数分钟；`timeout` 可配，超时按错误分类上报。
"""
from __future__ import annotations

import json
import os
import socket
from urllib.parse import urlsplit
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPSConnection
from typing import Any
from urllib.parse import urlsplit

DEFAULT_ENDPOINT = "http://127.0.0.1:11434"
DEFAULT_PORT = urlsplit(DEFAULT_ENDPOINT).port or 11434
DEFAULT_MODEL = "qwen3.5:4b"
DEFAULT_TIMEOUT = 60.0
DEFAULT_NUM_PREDICT = 256


class LLMError(RuntimeError):
    """模型调用或输出解析失败；`kind` 用于降级统计里的错误分类。"""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


def parse_json_object(content: str) -> dict[str, Any]:
    """把模型输出解析为 JSON 对象；容忍 ```json 代码围栏，其他一律报错。"""
    text = (content or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
        text = text.strip()
    candidates = [text]
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start:end + 1])
    for item in candidates:
        try:
            data = json.loads(item)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            return data
    raise LLMError("invalid_json", f"模型输出不是 JSON 对象：{text[:200]!r}")


def _normalize_endpoint(value: str) -> str:
    value = (value or "").strip() or DEFAULT_ENDPOINT
    if not value.startswith(("http://", "https://")):
        value = "http://" + value
    # Ollama 在 Windows 上常把 OLLAMA_HOST 设为 0.0.0.0[:port]（服务端监听所有
    # 网卡，合法），但客户端直连 0.0.0.0 会得到 WinError 10049（地址无效）。
    # IPv6 通配 :: / [::] 同理。翻译为回环地址；原值未写端口时补默认端口
    # （否则 http://127.0.0.1 会落到 80 端口，连接被拒）。
    parts = urlsplit(value)
    host = (parts.hostname or "").strip().lower()
    netloc = (parts.netloc or "").strip().lower()
    wildcard = host in ("0.0.0.0", "::") or netloc.startswith("::")
    if wildcard:
        try:
            port = f":{parts.port}" if parts.port else f":{DEFAULT_PORT}"
        except ValueError:
            # 裸 ::[:port]：urlsplit 解析不出端口，从 netloc 尾段手工取
            tail = netloc[2:]
            port = f":{tail}" if tail and tail.isdigit() else f":{DEFAULT_PORT}"
        value = f"{parts.scheme}://127.0.0.1{port}{parts.path}"
    return value.rstrip("/")


@dataclass
class OllamaClient:
    model: str = DEFAULT_MODEL
    endpoint: str = DEFAULT_ENDPOINT
    timeout: float = DEFAULT_TIMEOUT
    num_predict: int = DEFAULT_NUM_PREDICT
    temperature: float = 0.0
    think: bool = False

    def __post_init__(self) -> None:
        self.endpoint = _normalize_endpoint(self.endpoint)

    def _payload(self, system: str, user: str) -> dict[str, Any]:
        return {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "stream": False,
            "format": "json",
            "think": self.think,
            "options": {"temperature": self.temperature, "num_predict": self.num_predict},
        }

    def chat(self, system: str, user: str) -> str:
        parts = urlsplit(self.endpoint)
        cls = HTTPSConnection if parts.scheme == "https" else HTTPConnection
        path = ((parts.path.rstrip("/") if parts.path not in ("", "/") else "") + "/api/chat")
        conn = cls(parts.hostname or "127.0.0.1", parts.port, timeout=self.timeout)
        body = json.dumps(self._payload(system, user), ensure_ascii=False).encode("utf-8")
        try:
            conn.request("POST", path, body=body,
                         headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            raw = resp.read()
            status = resp.status
            if status != 200:
                detail = raw[:300].decode("utf-8", "replace")
                raise LLMError("http_error", f"模型接口 HTTP {status}：{detail}".strip())
        except (socket.timeout, TimeoutError) as exc:
            raise LLMError("timeout", f"模型调用超时（{self.timeout}s）：{exc}") from exc
        except OSError as exc:
            raise LLMError("connection", f"模型接口连接失败：{exc}") from exc
        finally:
            # 超时 / 连接失败时同样关闭连接，不留未关闭 socket 等 GC
            conn.close()
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise LLMError("invalid_response", f"模型接口返回非 JSON：{exc}") from exc
        message = data.get("message") if isinstance(data, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str) or not content.strip():
            raise LLMError(
                "empty_content",
                "模型返回空 content（思考型模型需在请求里关闭思考）",
            )
        return content

    def chat_json(self, system: str, user: str) -> dict[str, Any]:
        return parse_json_object(self.chat(system, user))


def ollama_from_env() -> OllamaClient:
    """从环境变量构造客户端；CLI 参数优先级更高，由调用方覆盖。"""
    endpoint = _normalize_endpoint(
        os.environ.get("LEAD_LLM_ENDPOINT") or os.environ.get("OLLAMA_HOST")
        or DEFAULT_ENDPOINT)
    raw_timeout = os.environ.get("LEAD_LLM_TIMEOUT", "")
    try:
        timeout = float(raw_timeout) if raw_timeout else DEFAULT_TIMEOUT
    except ValueError:
        timeout = DEFAULT_TIMEOUT
    return OllamaClient(
        model=os.environ.get("LEAD_LLM_MODEL") or DEFAULT_MODEL,
        endpoint=endpoint,
        timeout=timeout,
    )
