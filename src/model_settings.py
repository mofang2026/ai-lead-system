"""云端模型设置：预设、配置读写与读出口脱敏（0.6.0 云端模型设置）。

边界（延续本仓既有口径）：
- 配置只落在本地 `config/model_settings.json`，**明文 API Key 永不离开服务端**：
  `public_view()` 只给 `api_key_masked` / `has_api_key`，面板前端与审计都拿不到明文；
- 云端端点只允许 `https://` 公网地址：拒绝 http、回环 / 内网 / 链路本地 IP、
  userinfo、query、fragment，避免把本机面板当成打内网的代理；本地 Ollama 仍走
  `adapters/llm.py`，不经这里；
- 环境变量可覆盖密钥（`LEAD_CLOUD_API_KEY` 或预设的 `key_env`），便于 CI / CLI
  不落盘使用；环境变量优先级高于配置文件，但同样不回显；
- 校验失败在写文件之前，原子替换（临时文件 + os.replace），不产生半成品配置。
"""
from __future__ import annotations

import copy
import ipaddress
import json
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

SETTINGS_REL = Path("config") / "model_settings.json"
ENV_API_KEY = "LEAD_CLOUD_API_KEY"

# 预设即「一份可编辑的默认值」：选择 provider 会把这些值填进表单，用户仍可覆盖。
# chat_path 是 OpenAI 兼容的会话补全路径；各家略有差异，故单列而非硬编码。
PROVIDERS: dict[str, dict[str, Any]] = {
    "deepseek": {
        "label": "DeepSeek",
        "note": "深度求索官方 API，OpenAI 兼容；支持 JSON 输出模式",
        "endpoint": "https://api.deepseek.com",
        "chat_path": "/chat/completions",
        "model": "deepseek-chat",
        "key_env": "DEEPSEEK_API_KEY",
        "json_mode": True,
        "site": "https://platform.deepseek.com",
    },
    "siliconflow": {
        "label": "硅基流动 SiliconFlow",
        "note": "聚合多家开源模型，OpenAI 兼容；模型名带厂商前缀",
        "endpoint": "https://api.siliconflow.cn",
        "chat_path": "/v1/chat/completions",
        "model": "Qwen/Qwen2.5-7B-Instruct",
        "key_env": "SILICONFLOW_API_KEY",
        "json_mode": True,
        "site": "https://cloud.siliconflow.cn",
    },
    "custom": {
        "label": "自定义（OpenAI 兼容）",
        "note": "任意 OpenAI 兼容的云端服务：自填 https 端点、补全路径与模型名",
        "endpoint": "",
        "chat_path": "/v1/chat/completions",
        "model": "",
        "key_env": "",
        "json_mode": False,
        "site": "",
    },
}

FIELDS = ("provider", "endpoint", "chat_path", "model", "api_key", "timeout",
          "temperature", "max_tokens", "json_mode", "enabled", "key_source")
PUBLIC_FIELDS = tuple(f for f in FIELDS if f != "api_key")
# 密钥来源策略：auto=环境变量优先（历史行为）；file=忽略环境变量、只用落盘值；
# env=只读环境变量。显式策略用于阻止「用户级环境变量被所有进程自动继承」。
KEY_SOURCES = ("auto", "file", "env")
DEFAULT_TIMEOUT = 60.0
MIN_TIMEOUT, MAX_TIMEOUT = 5.0, 300.0
MIN_TOKENS, MAX_TOKENS = 16, 4096
MODEL_RE = re.compile(r"^[A-Za-z0-9._:/\-]+$")
PATH_RE = re.compile(r"^/[A-Za-z0-9._/~\-]*$")


def settings_path(root: str | Path) -> Path:
    return Path(root) / SETTINGS_REL


def provider_list() -> list[dict[str, Any]]:
    """给前端的预设清单：不含任何密钥环境变量的**值**，只给变量名占位。"""
    return [
        {"id": key, "label": p["label"], "note": p["note"], "site": p["site"],
         "key_env": p["key_env"], "json_mode": p["json_mode"],
         "defaults": {k: p[k] for k in ("endpoint", "chat_path", "model")}}
        for key, p in PROVIDERS.items()
    ]


def _defaults(provider: str) -> dict[str, Any]:
    p = PROVIDERS[provider]
    return {
        "provider": provider,
        "endpoint": p["endpoint"],
        "chat_path": p["chat_path"],
        "model": p["model"],
        "api_key": "",
        "timeout": DEFAULT_TIMEOUT,
        "temperature": 0.0,
        "max_tokens": 256,
        "json_mode": bool(p["json_mode"]),
        "enabled": False,
        "key_source": "auto",
        "updated_at": "",
        "updated_by": "",
    }


def preset_defaults(provider: str) -> dict[str, Any]:
    """给面板 / CLI 的预设默认值（不含任何密钥值）。"""
    if provider not in PROVIDERS:
        raise ValueError(f"未知 provider：{provider}")
    return _defaults(provider)


def normalize(raw: Any) -> dict[str, Any]:
    """以 provider 预设为底叠加已登记字段；未登记键一律丢弃。"""
    raw = raw if isinstance(raw, dict) else {}
    provider = raw.get("provider")
    if provider not in PROVIDERS:
        provider = "deepseek"
    cfg = _defaults(provider)
    for key in FIELDS:
        if key in raw:
            cfg[key] = raw[key]
    return cfg


def _validate_endpoint(value: str) -> tuple[str, str | None]:
    if not isinstance(value, str) or not value.strip():
        return "", "端点不能为空（自定义服务需填 https 地址）"
    value = value.strip().rstrip("/")
    parts = urlsplit(value)
    if parts.scheme != "https":
        return "", "云端端点只允许 https://（本地 Ollama 请走原有本地判定器）"
    if parts.username or parts.password:
        return "", "端点不允许带用户名 / 口令"
    if parts.query or parts.fragment:
        return "", "端点不允许带查询串或片段"
    if parts.path not in ("", "/"):
        return "", "端点只填主机（补全路径在「补全路径」里单独配置）"
    host = (parts.hostname or "").strip().lower()
    if not host:
        return "", "端点缺少主机名"
    if host in ("localhost", "localhost.localdomain") or host.endswith(".localhost"):
        return "", "端点不能指向本机"
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None and (ip.is_private or ip.is_loopback or ip.is_link_local
                           or ip.is_reserved or ip.is_multicast):
        return "", "端点不能指向内网 / 回环 / 保留地址"
    port = parts.port
    if port is not None and not (1 <= port <= 65535):
        return "", "端点端口不合法"
    return f"https://{host}" + (f":{port}" if port else ""), None


def validate_patch(patch: Any) -> tuple[dict[str, Any], str | None]:
    """严格校验界面 / CLI 提交的配置片段；返回 (已登记字段, 错误原因)。"""
    if not isinstance(patch, dict):
        return {}, "设置必须是 JSON 对象"
    unknown = sorted(set(patch) - set(FIELDS) - {"clear_key"})
    if unknown:
        return {}, f"未知字段：{unknown}"
    out: dict[str, Any] = {}
    if "provider" in patch:
        value = patch["provider"]
        if value not in PROVIDERS:
            return {}, f"provider 只能是 {list(PROVIDERS)}"
        out["provider"] = value
    if "endpoint" in patch:
        value, err = _validate_endpoint(patch["endpoint"])
        if err:
            return {}, err
        out["endpoint"] = value
    if "chat_path" in patch:
        value = patch["chat_path"]
        if (not isinstance(value, str) or not value.strip() or len(value) > 120
                or not PATH_RE.fullmatch(value.strip())):
            return {}, "补全路径须以 / 开头，只含字母数字与 . _ / ~ -，长度 ≤ 120"
        out["chat_path"] = value.strip()
    if "model" in patch:
        value = patch["model"]
        if (not isinstance(value, str) or not value.strip() or len(value) > 120
                or not MODEL_RE.fullmatch(value.strip())):
            return {}, "模型名长度 1~120，只含字母数字与 . _ : / -"
        out["model"] = value.strip()
    if "api_key" in patch:
        value = patch["api_key"]
        if not isinstance(value, str):
            return {}, "api_key 必须是字符串"
        if value.strip():
            key = value.strip()
            if len(key) > 300 or any(ch.isspace() for ch in key):
                return {}, "api_key 须为单行且不超过 300 字符"
            out["api_key"] = key
        # 空串表示「沿用已存密钥」，由 save_settings 处理，不进 out
    for key, lo, hi in (("timeout", MIN_TIMEOUT, MAX_TIMEOUT),
                        ("temperature", 0.0, 2.0)):
        if key in patch:
            value = patch[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return {}, f"{key} 必须是数字"
            if not (lo <= float(value) <= hi):
                return {}, f"{key} 取值范围 {lo}~{hi}"
            out[key] = float(value)
    if "max_tokens" in patch:
        value = patch["max_tokens"]
        if isinstance(value, bool) or not isinstance(value, int):
            return {}, "max_tokens 必须是整数"
        if not (MIN_TOKENS <= value <= MAX_TOKENS):
            return {}, f"max_tokens 取值范围 {MIN_TOKENS}~{MAX_TOKENS}"
        out["max_tokens"] = value
    for key in ("json_mode", "enabled", "clear_key"):
        if key in patch:
            if not isinstance(patch[key], bool):
                return {}, f"{key} 必须是布尔值"
            out[key] = patch[key]
    if "key_source" in patch:
        value = patch["key_source"]
        if not isinstance(value, str) or value.strip() not in KEY_SOURCES:
            return {}, f"key_source 只能是 {list(KEY_SOURCES)}"
        out["key_source"] = value.strip()
    return out, None


def load_settings(root: str | Path) -> dict[str, Any]:
    """服务端内部用：返回含明文 api_key 的完整配置；文件缺失时给未启用的缺省值。"""
    path = settings_path(root)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        raw = {}
    return normalize(raw)


def _env_api_key(cfg: dict[str, Any], e: dict[str, str]) -> tuple[str, str]:
    """返回 (环境变量里的密钥, 生效变量名)；变量名只取预设声明，不拼接、不猜测。"""
    override = e.get(ENV_API_KEY, "").strip()
    if override:
        return override, ENV_API_KEY
    key_env = PROVIDERS.get(cfg["provider"], {}).get("key_env", "")
    if key_env:
        from_env = e.get(key_env, "").strip()
        if from_env:
            return from_env, key_env
    return "", key_env or ENV_API_KEY


def key_source_mode(cfg: dict[str, Any]) -> str:
    mode = str(cfg.get("key_source") or "auto").strip().lower()
    return mode if mode in KEY_SOURCES else "auto"


def resolve_api_key(cfg: dict[str, Any], env: dict[str, str] | None = None) -> str:
    """按 key_source 策略解析密钥；auto 保持历史行为（环境变量 > 配置文件）。

    file 模式下完全忽略环境变量——这是「不再自动继承用户级环境变量」的开关。
    """
    e = os.environ if env is None else env
    mode = key_source_mode(cfg)
    from_env, _ = _env_api_key(cfg, e)
    file_key = str(cfg.get("api_key") or "").strip()
    if mode == "file":
        return file_key
    if mode == "env":
        return from_env
    return from_env or file_key


def save_settings(root: str | Path, patch: Any, *, operator: str = "") -> tuple[dict[str, Any], str | None]:
    """校验 → 合并 → 原子落盘。返回 (完整配置, 错误原因)；不返回脱敏视图。"""
    clean, err = validate_patch(patch)
    if err:
        return {}, err
    cfg = load_settings(root)
    if "provider" in clean:
        # 切换 provider 时，未显式给出的字段回到新预设默认值，避免把上一家的
        # endpoint / model 串到下一家（前端也会整表提交，这里再兜一层）
        defaults = _defaults(clean["provider"])
        for key in ("endpoint", "chat_path", "model", "json_mode"):
            if key not in clean:
                cfg[key] = defaults[key]
    cfg.update(clean)
    if clean.get("clear_key"):
        cfg["api_key"] = ""
    # api_key 未在 out 里（空串 / 未提供）即沿用原值，已在 load_settings 中保留
    cfg["provider"] = clean.get("provider", cfg["provider"])
    cfg["updated_at"] = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
    cfg["updated_by"] = operator or ""
    path = settings_path(root)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({k: cfg[k] for k in FIELDS} | {
            "updated_at": cfg["updated_at"], "updated_by": cfg["updated_by"]},
            ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass                      # Windows 上 ACL 与 POSIX 语义不同，不阻断写入
        os.replace(tmp, path)
    except OSError as exc:
        return {}, f"写入设置失败：{exc}"
    return cfg, None


def mask_key(key: str) -> str:
    """只留前 3 后 4 位；短密钥一律 `****`。"""
    value = str(key or "").strip()
    if len(value) < 10:
        return "****" if value else ""
    return f"{value[:3]}****{value[-4:]}"


def public_view(cfg: dict[str, Any], env: dict[str, str] | None = None) -> dict[str, Any]:
    """读出口唯一形态：不含 api_key 明文字段。"""
    e = os.environ if env is None else env
    key = resolve_api_key(cfg, e)
    from_env, env_name = _env_api_key(cfg, e)
    mode = key_source_mode(cfg)
    view = {k: copy.deepcopy(cfg.get(k)) for k in PUBLIC_FIELDS}
    view["has_api_key"] = bool(key)
    view["api_key_masked"] = mask_key(key)
    if not key:
        source = "none"
    elif mode in ("file", "env"):
        source = mode
    else:
        source = "env" if key == from_env else "file"
    view["api_key_source"] = source
    view["key_source"] = mode
    view["key_env_name"] = env_name
    view["env_key_present"] = bool(from_env)
    view["updated_at"] = cfg.get("updated_at", "")
    view["updated_by"] = cfg.get("updated_by", "")
    return view


def client_config(cfg: dict[str, Any], env: dict[str, str] | None = None) -> dict[str, Any]:
    """给 CloudChatClient 的完整参数；只在服务端进程内传递。"""
    return {
        "endpoint": cfg["endpoint"],
        "chat_path": cfg["chat_path"],
        "model": cfg["model"],
        "api_key": resolve_api_key(cfg, env),
        "timeout": float(cfg["timeout"]),
        "temperature": float(cfg["temperature"]),
        "max_tokens": int(cfg["max_tokens"]),
        "json_mode": bool(cfg["json_mode"]),
    }


def ready(cfg: dict[str, Any], env: dict[str, str] | None = None) -> tuple[bool, str | None]:
    """发起调用前的完整性检查：缺什么说什么，不抛异常。"""
    if not bool(cfg.get("enabled")):
        return False, "云端模型未启用（勾选「启用云端模型」后再测试）"
    if not str(cfg.get("endpoint") or "").strip():
        return False, "缺少端点地址"
    if not str(cfg.get("chat_path") or "").strip():
        return False, "缺少补全路径"
    if not str(cfg.get("model") or "").strip():
        return False, "缺少模型名"
    if not resolve_api_key(cfg, env):
        return False, "缺少 API Key（可填在设置里，或用环境变量提供）"
    return True, None
