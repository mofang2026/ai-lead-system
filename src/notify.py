"""巡检通知的独立出口：邮件 / IM webhook / dry-run，默认关闭。

三条硬约束（与项目既有口径一致）：

1. **默认不发**：`NOTIFY_CHANNEL` 未设置时为 `none`，调度只写收件箱与报告，
   不做任何网络请求；面板也**不**把它列为可执行命令。
2. **不泄漏凭据**：配置只从环境变量读取，密码/token 不入日志、不入 outbox、
   不回显；投递记录里的 target 只保留主机名与收件人数。
3. **不阻断调度**：任何发送异常都被收敛成 `status=failed` 的一条投递记录，
   不影响 discover 收尾与巡检结果；
4. **失败不丢**：重试耗尽仍失败的消息进 `logs/notifications/queue.json`，下一轮
   tick 先重投（每轮限速、同组 ref 去重、7 天过期、上限 20 条），成功后才写冷却。

支持的渠道：

- `dry-run`：只写 outbox，用于联调与测试；
- `email`：STDLIB `smtplib`（465 走 SSL，其余端口走 STARTTLS）；
- `webhook`：STDLIB `urllib` POST JSON，`feishu` / `slack` / `generic` 三种载荷。

环境变量：

```
NOTIFY_CHANNEL        none | dry-run | email | webhook   （默认 none）
NOTIFY_TIMEOUT        秒，默认 5
NOTIFY_RETRIES        失败后最多重试几次（0–3，默认 2）
NOTIFY_BACKOFF        指数退避基数秒（0–5，默认 0.5；第 n 次等 0.5×2^(n-1)）
NOTIFY_COOLDOWN_HOURS 同一通知的冷却窗口小时数（0–168，默认 24；0 = 关闭去重）

# email
NOTIFY_SMTP_HOST      smtp.example.com
NOTIFY_SMTP_PORT      465（SSL）或 587（STARTTLS）
NOTIFY_SMTP_USER      登录名，可空（内网中继）
NOTIFY_SMTP_PASSWORD  授权码 / 密码
NOTIFY_MAIL_FROM      ops@example.com
NOTIFY_MAIL_TO        a@example.com,b@example.com

# webhook
NOTIFY_WEBHOOK_URL    https://open.feishu.cn/open-apis/bot/v2/hook/xxx
NOTIFY_WEBHOOK_KIND   feishu | slack | generic
```
"""

from __future__ import annotations

import hashlib
import json
import os
import smtplib
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlparse

from src import privacy

OUTBOX_FILE = "outbox.jsonl"
SENT_FILE = "sent.json"
QUEUE_FILE = "queue.json"
CHANNELS = ("none", "dry-run", "email", "webhook")
WEBHOOK_KINDS = ("feishu", "slack", "generic")
MAX_ITEMS_IN_MESSAGE = 10
MAX_RETRIES = 3          # 最多再试 3 次（总 4 次）；默认 2 次
MAX_BACKOFF = 5.0        # 单次退避上限，避免拖住调度
DEFAULT_BACKOFF = 0.5
DEFAULT_COOLDOWN_HOURS = 24.0
MAX_COOLDOWN_HOURS = 168.0   # 最长 7 天，再长等于关掉
SENT_KEEP_DAYS = 30.0
MAX_QUEUE = 20           # 最多保留 20 条待重投消息
MAX_FLUSH_PER_TICK = 2   # 每轮最多重投 2 条，避免拖慢 discover
QUEUE_TTL_DAYS = 7.0     # 超过 7 天仍未送达就过期丢弃


@dataclass(frozen=True)
class Settings:
    channel: str = "none"
    timeout: float = 5.0
    retries: int = 2
    backoff: float = DEFAULT_BACKOFF
    cooldown_hours: float = DEFAULT_COOLDOWN_HOURS
    smtp_host: str = ""
    smtp_port: int = 465
    smtp_user: str = ""
    smtp_password: str = ""
    mail_from: str = ""
    mail_to: tuple[str, ...] = ()
    webhook_url: str = ""
    webhook_kind: str = "generic"

    @property
    def enabled(self) -> bool:
        return self.channel in ("email", "webhook")

    def target(self) -> str:
        """投递目标摘要：只留主机与数量，绝不带凭据。"""
        if self.channel == "email":
            return f"{self.smtp_host}:{self.smtp_port} → {len(self.mail_to)} 个收件人"
        if self.channel == "webhook":
            parsed = urlparse(self.webhook_url)
            return f"{parsed.scheme}://{parsed.netloc} ({self.webhook_kind})"
        return self.channel


def _split(value: str | None) -> tuple[str, ...]:
    return tuple(x.strip() for x in (value or "").split(",") if x.strip())


def from_env(env: Mapping[str, str] | None = None) -> Settings:
    e = os.environ if env is None else env
    channel = (e.get("NOTIFY_CHANNEL") or "none").strip().lower()
    if channel not in CHANNELS:
        channel = "none"
    kind = (e.get("NOTIFY_WEBHOOK_KIND") or "generic").strip().lower()
    if kind not in WEBHOOK_KINDS:
        kind = "generic"
    try:
        port = int(e.get("NOTIFY_SMTP_PORT") or 465)
    except ValueError:
        port = 465
    try:
        timeout = float(e.get("NOTIFY_TIMEOUT") or 5)
    except ValueError:
        timeout = 5.0
    try:
        retries = int(e.get("NOTIFY_RETRIES") if e.get("NOTIFY_RETRIES") not in (None, "")
                      else 2)
    except ValueError:
        retries = 2
    try:
        backoff = float(e.get("NOTIFY_BACKOFF") or DEFAULT_BACKOFF)
    except ValueError:
        backoff = DEFAULT_BACKOFF
    try:
        cooldown = float(e.get("NOTIFY_COOLDOWN_HOURS") or DEFAULT_COOLDOWN_HOURS)
    except ValueError:
        cooldown = DEFAULT_COOLDOWN_HOURS
    return Settings(
        channel=channel, timeout=max(1.0, timeout),
        retries=max(0, min(retries, MAX_RETRIES)),
        backoff=max(0.0, min(backoff, MAX_BACKOFF)),
        cooldown_hours=max(0.0, min(cooldown, MAX_COOLDOWN_HOURS)),
        smtp_host=(e.get("NOTIFY_SMTP_HOST") or "").strip(),
        smtp_port=port,
        smtp_user=(e.get("NOTIFY_SMTP_USER") or "").strip(),
        smtp_password=e.get("NOTIFY_SMTP_PASSWORD") or "",
        mail_from=(e.get("NOTIFY_MAIL_FROM") or "").strip(),
        mail_to=_split(e.get("NOTIFY_MAIL_TO")),
        webhook_url=(e.get("NOTIFY_WEBHOOK_URL") or "").strip(),
        webhook_kind=kind,
    )


def validate(settings: Settings) -> str | None:
    """发送前的配置检查；返回错误文案（None 表示通过），不发起任何网络请求。"""
    if settings.channel in ("none", "dry-run"):
        return None
    if settings.channel == "email":
        if not settings.smtp_host:
            return "缺少 NOTIFY_SMTP_HOST"
        if not settings.mail_from:
            return "缺少 NOTIFY_MAIL_FROM"
        if not settings.mail_to:
            return "缺少 NOTIFY_MAIL_TO"
        return None
    if not settings.webhook_url:
        return "缺少 NOTIFY_WEBHOOK_URL"
    if urlparse(settings.webhook_url).scheme not in ("http", "https"):
        return "NOTIFY_WEBHOOK_URL 必须是 http(s) 地址"
    return None


def compose(summary: Mapping[str, Any], *, at: datetime) -> tuple[str, str]:
    """把收件箱状态压成一条纯文本消息：只含 code / 标题 / 计数，不含线索原文。"""
    items = list(summary.get("items") or [])
    resolved = list(summary.get("resolved") or [])
    subject = f"[ai-lead] 巡检待办 {len(items)} 条"
    opened = int(summary.get("opened") or 0)
    updated = int(summary.get("updated") or 0)
    lines = [
        f"巡检时间：{at:%Y-%m-%d %H:%M}",
        f"本轮：新开 {opened} · 仍在 {updated} · 恢复 {len(resolved)} · 当前待办 {len(items)}",
        "",
    ]
    for item in items[:MAX_ITEMS_IN_MESSAGE]:
        lines.append(f"- [{item.get('level')}] {item.get('title')} · {item.get('count', 0)} 条")
    if len(items) > MAX_ITEMS_IN_MESSAGE:
        lines.append(f"… 还有 {len(items) - MAX_ITEMS_IN_MESSAGE} 条，见收件箱 open.json")
    if resolved:
        lines.append("")
        lines.append("已恢复：" + "、".join(str(r.get("ref")) for r in resolved[:MAX_ITEMS_IN_MESSAGE]))
    report = summary.get("report")
    lines.append("")
    if report:
        lines.append(f"巡检报告：{report}")
    weekly = summary.get("weekly")
    if weekly:
        lines.append(f"周报：{weekly}")
    lines.append("收件箱：logs/notifications/open.json")
    return subject, "\n".join(lines)


def _retryable(exc: Exception) -> bool:
    """只重试瞬时故障；配置错误、认证失败、业务码失败重试也没用，直接落库。"""
    if isinstance(exc, (ValueError, ssl.SSLError)):
        return False
    if isinstance(exc, urllib.error.HTTPError):
        return 500 <= int(exc.code or 0) < 600
    if isinstance(exc, (smtplib.SMTPServerDisconnected, smtplib.SMTPConnectError)):
        return True
    if isinstance(exc, (smtplib.SMTPAuthenticationError, smtplib.SMTPRecipientsRefused,
                        smtplib.SMTPException)):
        return False
    if isinstance(exc, RuntimeError):
        return False        # webhook 业务码失败（飞书 code != 0）
    if isinstance(exc, (urllib.error.URLError, TimeoutError, ConnectionError, OSError)):
        return True
    return False


def dispatch(settings: Settings, subject: str, text: str, *, log_root: str | Path,
             at: datetime, meta: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """执行一次投递（含指数退避重试）并写一条 outbox；异常收敛为 failed，绝不向上抛。

    消息出口统一过隐私脱敏（邮箱 / 带查询串 URL / 已知文本兜底），凭据仍只从环境变量取。
    """
    subject = privacy.scrub_text(subject)
    text = privacy.scrub_text(text)
    started = time.monotonic()
    status, error, attempts = "ok", None, 0
    if settings.channel == "none":
        status = "disabled"
    elif settings.channel == "dry-run":
        status = "dry-run"
    else:
        total = 1 + settings.retries
        last: Exception | None = None
        for index in range(total):
            attempts += 1
            try:
                if settings.channel == "email":
                    _send_email(settings, subject, text)
                else:
                    _send_webhook(settings, subject, text)
                last = None
                break
            except Exception as exc:
                last = exc
                if index + 1 >= total or not _retryable(exc):
                    break
                time.sleep(min(settings.backoff * (2 ** index), MAX_BACKOFF))
        if last is not None:
            status, error = "failed", f"{type(last).__name__}: {last}"
    entry = {
        "at": at.strftime("%Y-%m-%d %H:%M:%S"),
        "channel": settings.channel,
        "status": status,
        "target": settings.target(),
        "subject": subject,
        "latency_ms": int((time.monotonic() - started) * 1000),
    }
    if attempts:
        entry["attempts"] = attempts
    for key in ("opened", "updated", "resolved", "open", "run_id", "suppressed",
                "queued", "queue_attempts"):
        if meta and key in meta:
            entry[key] = meta[key]
    if error:
        entry["error"] = error
    _append_outbox(Path(log_root) / "notifications" / OUTBOX_FILE, entry)
    return entry


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _load_sent(log_root: str | Path) -> dict[str, datetime]:
    """读冷却窗口状态；文件缺失/损坏都退化为空（宁可多提醒一次，不漏提醒）。"""
    try:
        raw = json.loads((Path(log_root) / "notifications" / SENT_FILE)
                         .read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    sent: dict[str, datetime] = {}
    for ref, value in raw.items():
        ts = value.get("last_sent_at") if isinstance(value, dict) else value
        parsed = _parse_ts(ts)
        if parsed is not None:
            sent[str(ref)] = parsed
    return sent


def _save_sent(log_root: str | Path, sent: dict[str, datetime], at: datetime) -> None:
    directory = Path(log_root) / "notifications"
    directory.mkdir(parents=True, exist_ok=True)
    cutoff = at - timedelta(days=SENT_KEEP_DAYS)
    kept = {ref: ts for ref, ts in sent.items() if ts >= cutoff}
    body = {ref: {"last_sent_at": ts.strftime("%Y-%m-%d %H:%M:%S")}
            for ref, ts in kept.items()}
    tmp = directory / (SENT_FILE + ".tmp")
    tmp.write_text(json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, directory / SENT_FILE)


def _split_cooldown(log_root: str | Path, items: list[dict[str, Any]], at: datetime,
                    hours: float) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """把待办拆成「该发」和「冷却中」：同一 ref 在窗口内已发过就不再发。"""
    if hours <= 0:
        return list(items), []
    sent = _load_sent(log_root)
    due: list[dict[str, Any]] = []
    suppressed: list[dict[str, Any]] = []
    for item in items:
        last = sent.get(str(item.get("ref") or ""))
        if last is not None and (at - last).total_seconds() < hours * 3600:
            suppressed.append(item)
        else:
            due.append(item)
    return due, suppressed


def _mark_sent(log_root: str | Path, refs: list[str], at: datetime) -> None:
    refs = [ref for ref in refs if ref]
    if not refs:
        return
    sent = _load_sent(log_root)
    for ref in refs:
        sent[ref] = at
    _save_sent(log_root, sent, at)


def _queue_key(item_refs: list[str], resolved_refs: list[str]) -> str:
    payload = ",".join(sorted(item_refs)) + "#" + ",".join(sorted(resolved_refs))
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]


def _load_queue(log_root: str | Path) -> list[dict[str, Any]]:
    try:
        raw = json.loads((Path(log_root) / "notifications" / QUEUE_FILE)
                         .read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(raw, list):
        return []
    return [entry for entry in raw if isinstance(entry, dict)][:MAX_QUEUE]


def _save_queue(log_root: str | Path, entries: list[dict[str, Any]]) -> None:
    directory = Path(log_root) / "notifications"
    directory.mkdir(parents=True, exist_ok=True)
    tmp = directory / (QUEUE_FILE + ".tmp")
    tmp.write_text(json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, directory / QUEUE_FILE)


def _enqueue(log_root: str | Path, *, subject: str, text: str, item_refs: list[str],
             resolved_refs: list[str], error: str, at: datetime) -> int:
    """失败消息入队；同一组 ref 只留一条，重复失败累加 attempts。入队前同样脱敏。"""
    subject = privacy.scrub_text(subject)
    text = privacy.scrub_text(text)
    stamp = at.strftime("%Y-%m-%d %H:%M:%S")
    queue = _load_queue(log_root)
    key = _queue_key(item_refs, resolved_refs)
    existing = next((entry for entry in queue if entry.get("key") == key), None)
    if existing is not None:
        existing.update({"subject": subject, "text": text,
                         "attempts": int(existing.get("attempts") or 0) + 1,
                         "last_error": error, "last_attempt_at": stamp})
    else:
        queue.append({"key": key, "subject": subject, "text": text,
                      "item_refs": [r for r in item_refs if r],
                      "resolved_refs": [r for r in resolved_refs if r],
                      "created_at": stamp, "attempts": 1, "last_error": error,
                      "last_attempt_at": stamp})
    if len(queue) > MAX_QUEUE:
        queue = queue[-MAX_QUEUE:]
    _save_queue(log_root, queue)
    return len(queue)


def flush_queue(settings: Settings, log_root: str | Path, *, at: datetime,
                limit: int | None = None, apply: bool = True,
                stop_on_failure: bool = False) -> dict[str, Any]:
    """重投队列。

    - 调度内用 `limit=MAX_FLUSH_PER_TICK`（每轮限速，不拖慢 discover）；
    - CLI `--flush` 用 `limit=None` 全量重投；
    - `apply=False` 只预览：dry-run 手动清队列时**绝不改动**真实队列；
    - `stop_on_failure=True` 遇失败即停，避免同一网关故障空耗重试。
    """
    queue = _load_queue(log_root)
    if not queue:
        return {"delivered": 0, "failed": 0, "expired": 0, "remaining": 0,
                "results": [], "preview": not apply}
    stamp = at.strftime("%Y-%m-%d %H:%M:%S")
    total = len(queue) if limit is None else max(1, min(limit, len(queue)))

    def is_expired(entry: dict[str, Any]) -> bool:
        created = _parse_ts(entry.get("created_at"))
        return created is not None and (at - created).total_seconds() > QUEUE_TTL_DAYS * 86400

    results: list[dict[str, Any]] = []
    if not apply:
        for entry in queue[:total]:
            results.append({"subject": str(entry.get("subject") or ""),
                            "status": "expired" if is_expired(entry) else "pending",
                            "attempts": int(entry.get("attempts") or 0),
                            "error": str(entry.get("last_error") or "")})
        return {"delivered": 0, "failed": 0,
                "expired": sum(1 for row in results if row["status"] == "expired"),
                "remaining": len(queue), "results": results, "preview": True}

    delivered = failed = expired_count = 0
    keep: list[dict[str, Any]] = []
    stopped = False
    for index, entry in enumerate(queue[:total]):
        created = _parse_ts(entry.get("created_at"))
        if is_expired(entry):
            expired_count += 1
            _append_outbox(Path(log_root) / "notifications" / OUTBOX_FILE, {
                "at": stamp, "channel": settings.channel, "status": "expired",
                "target": settings.target(), "subject": str(entry.get("subject") or ""),
                "latency_ms": 0,
                "queue_age_days": round((at - created).total_seconds() / 86400, 1),
            })
            results.append({"subject": str(entry.get("subject") or ""), "status": "expired"})
            continue
        result = dispatch(settings, str(entry.get("subject") or ""),
                          str(entry.get("text") or ""), log_root=log_root, at=at,
                          meta={"queued": True,
                                "queue_attempts": int(entry.get("attempts") or 0) + 1})
        if result["status"] in ("ok", "dry-run"):
            delivered += 1
            _mark_sent(log_root, [str(ref) for ref in entry.get("item_refs") or []], at)
            results.append({"subject": str(entry.get("subject") or ""),
                            "status": result["status"]})
        else:
            failed += 1
            keep.append({**entry, "attempts": int(entry.get("attempts") or 0) + 1,
                         "last_error": result.get("error", ""), "last_attempt_at": stamp})
            results.append({"subject": str(entry.get("subject") or ""), "status": "failed",
                            "error": str(result.get("error") or "")})
            if stop_on_failure:
                stopped = True
                keep.extend(queue[index + 1:])
                break
    if not stopped:
        keep.extend(queue[total:])
    _save_queue(log_root, keep)
    return {"delivered": delivered, "failed": failed, "expired": expired_count,
            "remaining": len(keep), "results": results, "preview": False}


def _flush_queue(settings: Settings, log_root: str | Path, at: datetime) -> dict[str, int]:
    """调度内部：每轮最多重投 MAX_FLUSH_PER_TICK 条，整体不阻塞调度。"""
    result = flush_queue(settings, log_root, at=at, limit=MAX_FLUSH_PER_TICK)
    return {key: result[key] for key in ("delivered", "failed", "expired", "remaining")}


def deliver_from_env(summary: Mapping[str, Any], *, log_root: str | Path,
                     at: datetime, force: bool = False) -> dict[str, Any]:
    """调度入口：先重投历史失败，再按「新变化 + 冷却 + 去重」决定是否发本轮。"""
    settings = from_env()
    if settings.channel == "none":
        return {"channel": "none", "status": "disabled", "target": ""}
    stamp = at.strftime("%Y-%m-%d %H:%M:%S")
    items = list(summary.get("items") or [])
    resolved = list(summary.get("resolved") or [])

    flushed = _flush_queue(settings, log_root, at)
    pending = _load_queue(log_root)
    pending_refs = {str(ref) for entry in pending for ref in entry.get("item_refs") or []}
    queued = [item for item in items if str(item.get("ref")) in pending_refs]
    items = [item for item in items if str(item.get("ref")) not in pending_refs]

    meta = {"opened": int(summary.get("opened") or 0),
            "updated": int(summary.get("updated") or 0),
            "resolved": len(resolved), "open": len(items) + len(queued),
            "run_id": summary.get("run_id")}
    base: dict[str, Any] = {
        "at": stamp, "channel": settings.channel, "target": settings.target(),
        "latency_ms": 0, "subject": f"[ai-lead] 巡检待办 {meta['open']} 条",
        "flushed": flushed["delivered"], "queue": len(pending),
    }
    base.update({k: v for k, v in meta.items() if v is not None})

    def done(status: str, **extra: Any) -> dict[str, Any]:
        entry = {**base, "status": status, **extra}
        _append_outbox(Path(log_root) / "notifications" / OUTBOX_FILE, entry)
        return entry

    if not force and not meta["opened"] and not meta["resolved"]:
        if flushed["delivered"]:
            return done("ok")
        return done("queued" if pending else "skipped")

    due, suppressed = (items, []) if force else _split_cooldown(
        log_root, items, at, settings.cooldown_hours)
    suppressed = suppressed + queued
    if not force and suppressed and not due and not resolved:
        if flushed["delivered"]:
            return done("ok", suppressed=len(suppressed))
        return done("queued" if pending else "cooldown", suppressed=len(suppressed))

    subject, text = compose({**summary, "items": due}, at=at)
    if suppressed:
        subject += f"（{len(suppressed)} 条暂缓）"
        text = f"另有 {len(suppressed)} 条在冷却窗口或等待重投，未重复发送。\n\n{text}"
    meta["suppressed"] = len(suppressed)
    entry = dispatch(settings, subject, text, log_root=log_root, at=at, meta=meta)
    entry["flushed"] = flushed["delivered"]
    if entry["status"] in ("ok", "dry-run"):
        _mark_sent(log_root, [str(item.get("ref") or "") for item in due], at)
        entry["queue"] = len(_load_queue(log_root))
    elif entry["status"] == "failed" and (due or resolved):
        entry["queue"] = _enqueue(
            log_root, subject=subject, text=text,
            item_refs=[str(item.get("ref") or "") for item in due],
            resolved_refs=[str(item.get("ref") or "") for item in resolved],
            error=str(entry.get("error") or ""), at=at)
    else:
        entry["queue"] = len(pending)
    return entry


def _send_email(settings: Settings, subject: str, text: str) -> None:
    if not settings.smtp_host or not settings.mail_from or not settings.mail_to:
        raise ValueError("邮件渠道缺少 NOTIFY_SMTP_HOST / NOTIFY_MAIL_FROM / NOTIFY_MAIL_TO")
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = settings.mail_from
    message["To"] = ", ".join(settings.mail_to)
    message.set_content(text)
    context = ssl.create_default_context()
    if settings.smtp_port == 465:
        client: smtplib.SMTP = smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port,
                                                timeout=settings.timeout, context=context)
    else:
        client = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=settings.timeout)
    with client:
        if settings.smtp_port != 465:
            client.starttls(context=context)
        if settings.smtp_user:
            client.login(settings.smtp_user, settings.smtp_password)
        client.send_message(message)


def _send_webhook(settings: Settings, subject: str, text: str) -> None:
    if not settings.webhook_url:
        raise ValueError("webhook 渠道缺少 NOTIFY_WEBHOOK_URL")
    body = f"{subject}\n\n{text}"
    payload: dict[str, Any]
    if settings.webhook_kind == "feishu":
        payload = {"msg_type": "text", "content": {"text": body}}
    elif settings.webhook_kind == "slack":
        payload = {"text": f"*{subject}*\n{text}"}
    else:
        payload = {"subject": subject, "text": text}
    request = urllib.request.Request(
        settings.webhook_url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(request, timeout=settings.timeout) as response:
        raw = response.read(2000).decode("utf-8", "replace")
        if response.status >= 300:
            raise RuntimeError(f"webhook 返回 {response.status}: {raw[:200]}")
    # 飞书/钉钉式返回体是 200 + code != 0，必须单独判
    try:
        parsed = json.loads(raw)
    except ValueError:
        return
    if isinstance(parsed, dict):
        code = parsed.get("code", parsed.get("StatusCode", 0))
        if isinstance(code, int) and code != 0:
            raise RuntimeError(f"webhook 业务失败 code={code}: {parsed.get('msg') or raw[:200]}")


def _append_outbox(path: Path, entry: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def last_delivery(log_root: str | Path) -> dict[str, Any] | None:
    """读 outbox 最后一条；用于面板展示投递状态。"""
    path = Path(log_root) / "notifications" / OUTBOX_FILE
    try:
        lines = path.read_text(encoding="utf-8").strip().splitlines()
    except OSError:
        return None
    for line in reversed(lines[-5:]):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            return entry
    return None
