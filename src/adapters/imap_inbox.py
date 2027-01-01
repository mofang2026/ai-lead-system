"""第 3 步：只读 IMAP 回复入口（真实收件箱回执）。

边界（与 `src/replies.py` 的平台口径一致）：
- **只读**：`SELECT ... (readonly=True)` + `BODY.PEEK[]`，不改已读标记、不删信、不移动、
  不发送、不自动回复；轮询结束只 `logout`；
- **凭据只从环境变量读取**（或显式构造参数，供测试注入）：`INBOX_IMAP_HOST` /
  `INBOX_IMAP_USER` / `INBOX_IMAP_PASSWORD` 等，**不进日志、结果、证据或报告**；
  错误文案做凭据替换后再返回；
- **只取业务字段**：platform / account_id / channel / target_id / external_id / body /
  received_at；不读附件、不把主题或收件人当正文；
- **发件人过滤**：只返回发件人命中已知联络目标（`senders`）的邮件；`senders=None`
  表示不过滤（仅供单测/诊断）；未命中、无发件人、空正文计入 `skipped`，不塞进 replies；
- **幂等**：`external_id` 取 `Message-ID`（缺失时 `uid:<n>`），`reply_id` 仍由
  `replies.stable_reply_id` 派生，重复轮询只记 `existing`。

零第三方依赖：只用标准库 `imaplib` / `email` / `html.parser`。
"""
from __future__ import annotations

import hashlib
import imaplib
import os
from datetime import datetime, timedelta
from email import policy
from email.header import decode_header, make_header
from email.parser import BytesParser
from email.utils import parseaddr, parsedate_to_datetime
from html.parser import HTMLParser
from typing import Any, Callable, Iterable

from src import errors
from src.replies import MAX_BODY_CHARS, MAX_EXTERNAL_ID_CHARS, MAX_EVIDENCE_REF_CHARS
from src.result import Result

ENV_HOST = "INBOX_IMAP_HOST"
ENV_PORT = "INBOX_IMAP_PORT"
ENV_USER = "INBOX_IMAP_USER"
ENV_PASSWORD = "INBOX_IMAP_PASSWORD"
ENV_FOLDER = "INBOX_IMAP_FOLDER"
ENV_SSL = "INBOX_IMAP_SSL"
ENV_SINCE_DAYS = "INBOX_IMAP_SINCE_DAYS"
ENV_TIMEOUT = "INBOX_IMAP_TIMEOUT"
ENV_ACCOUNT = "INBOX_IMAP_ACCOUNT"
ENV_PLATFORM = "INBOX_IMAP_PLATFORM"
ENV_VERIFY_SSL = "INBOX_IMAP_VERIFY_SSL"

DEFAULT_PORT = 993
DEFAULT_FOLDER = "INBOX"
DEFAULT_SINCE_DAYS = 7
DEFAULT_TIMEOUT = 15.0
DEFAULT_PLATFORM = "email"
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
          "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_TRUTHY = ("1", "true", "yes", "on")
_FALSY = ("0", "false", "no", "off")


def _now() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _env_flag(name: str, default: bool) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if raw in _TRUTHY:
        return True
    if raw in _FALSY:
        return False
    return default


def _env_int(name: str, default: int, *, low: int, high: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(low, min(high, value))


def _env_float(name: str, default: float, *, low: float, high: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return max(low, min(high, value))


class _HtmlText(HTMLParser):
    """极简 HTML → 文本：跳过脚本/样式/头部，块级标签换行，实体自动解码。"""

    _SKIP = ("script", "style", "head", "title")
    _BREAK = ("br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6")

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._SKIP:
            self._skip += 1
        elif tag in self._BREAK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP and self._skip:
            self._skip -= 1
        elif tag in self._BREAK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def _html_to_text(markup: str) -> str:
    parser = _HtmlText()
    try:
        parser.feed(markup)
        parser.close()
    except Exception:
        return markup
    return "".join(parser.parts)


def _decode_text(value: str | None) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return str(value)


def _part_text(part: Any) -> str:
    try:
        payload = part.get_payload(decode=True)
    except Exception:
        payload = None
    if payload is None:
        try:
            content = part.get_content()
        except Exception:
            return ""
        return content if isinstance(content, str) else ""
    if isinstance(payload, str):
        return payload
    charset = (part.get_content_charset() or "").strip().lower()
    for encoding in (charset, "utf-8", "gb18030", "latin-1"):
        if not encoding:
            continue
        try:
            return payload.decode(encoding, "strict")
        except (LookupError, UnicodeDecodeError):
            continue
    return payload.decode("utf-8", "replace")


def _clean_body(text: str) -> str:
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip() for line in text.split("\n")]
    cleaned: list[str] = []
    blanks = 0
    for line in lines:
        if line:
            cleaned.append(line)
            blanks = 0
        elif blanks < 1:
            cleaned.append("")
            blanks += 1
    text = "\n".join(cleaned).strip()
    if len(text) > MAX_BODY_CHARS:
        text = text[:MAX_BODY_CHARS - 6].rstrip() + "…[截断]"
    return text


def _extract_body(msg: Any) -> str:
    """优先 text/plain（正文段），无纯文本时回退 text/html；附件一律跳过。"""
    plain: list[str] = []
    html: list[str] = []
    parts = list(msg.walk()) if msg.is_multipart() else [msg]
    for part in parts:
        if part.is_multipart():
            continue
        disposition = (part.get_content_disposition() or "").lower()
        if disposition == "attachment":
            continue
        ctype = part.get_content_type()
        if ctype == "text/plain":
            plain.append(_part_text(part))
        elif ctype == "text/html":
            html.append(_part_text(part))
    text = "\n".join(t for t in plain if t.strip())
    if not text.strip() and html:
        text = "\n".join(_html_to_text(h) for h in html if h.strip())
    return _clean_body(text)


def _received_at(msg: Any) -> str | None:
    raw = msg.get("Date")
    if not raw:
        return None
    try:
        dt = parsedate_to_datetime(str(raw))
    except (TypeError, ValueError, IndexError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone()
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _message_id(msg: Any) -> str:
    raw = str(msg.get("Message-ID") or "").strip()
    if not raw:
        return ""
    if len(raw) <= MAX_EXTERNAL_ID_CHARS:
        return raw
    return "mid:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def parse_message(raw: bytes, *, uid: str, platform: str = DEFAULT_PLATFORM,
                  account_id: str = "") -> tuple[dict[str, Any] | None, str | None]:
    """把原始 RFC822 字节解析为收件箱条目；返回 (item, skip_reason)。"""
    try:
        msg = BytesParser(policy=policy.default).parsebytes(raw)
    except Exception:
        return None, "parse_failed"
    sender = parseaddr(_decode_text(str(msg.get("From") or "")))[1].strip().lower()
    if not sender:
        return None, "no_sender"
    body = _extract_body(msg)
    if not body:
        return None, "empty_body"
    item: dict[str, Any] = {
        "platform": platform,
        "account_id": account_id,
        "channel": "email",
        "external_id": _message_id(msg) or f"uid:{uid}",
        "target_id": sender,
        "body": body,
    }
    received = _received_at(msg)
    if received:
        item["received_at"] = received
    return item, None


class ImapInboxAdapter:
    """只读 IMAP 收件箱适配器（ImapInboxAdapter.poll 契约同 Fake/File）。"""

    def __init__(self, *, host: str | None = None, port: int | None = None,
                 user: str | None = None, password: str | None = None,
                 folder: str | None = None, ssl: bool | None = None,
                 since_days: int | None = None, timeout: float | None = None,
                 account: str | None = None, platform: str | None = None,
                 verify_ssl: bool | None = None,
                 senders: Iterable[str] | None = None,
                 fail_with: str | None = None,
                 client_factory: Callable[..., Any] | None = None) -> None:
        env = os.environ
        self.host = (host if host is not None else env.get(ENV_HOST) or "").strip()
        self.port = int(port if port is not None
                        else _env_int(ENV_PORT, DEFAULT_PORT, low=1, high=65535))
        self.user = (user if user is not None else env.get(ENV_USER) or "").strip()
        self._password = (password if password is not None
                          else env.get(ENV_PASSWORD) or "")
        self.folder = (folder if folder is not None
                       else env.get(ENV_FOLDER) or DEFAULT_FOLDER).strip() or DEFAULT_FOLDER
        self.ssl = bool(ssl) if ssl is not None else _env_flag(ENV_SSL, True)
        self.verify_ssl = (bool(verify_ssl) if verify_ssl is not None
                           else _env_flag(ENV_VERIFY_SSL, True))
        self.since_days = int(since_days if since_days is not None
                              else _env_int(ENV_SINCE_DAYS, DEFAULT_SINCE_DAYS,
                                            low=0, high=365))
        self.timeout = float(timeout if timeout is not None
                             else _env_float(ENV_TIMEOUT, DEFAULT_TIMEOUT,
                                             low=1.0, high=120.0))
        self.platform = (platform if platform is not None
                         else env.get(ENV_PLATFORM) or DEFAULT_PLATFORM).strip() or DEFAULT_PLATFORM
        self.account = (account if account is not None
                        else env.get(ENV_ACCOUNT) or "").strip() or self.user
        self.senders: frozenset[str] | None = (
            None if senders is None
            else frozenset(str(s).strip().lower() for s in senders if str(s).strip()))
        self.fail_with = fail_with
        self._client_factory = client_factory
        self.poll_calls = 0

    # ---- 安全开关 ------------------------------------------------------
    def __repr__(self) -> str:  # 凭据永不出现在 repr
        return (f"ImapInboxAdapter(host={self.host!r}, port={self.port}, user={self.user!r}, "
                f"folder={self.folder!r}, ssl={self.ssl})")

    def _missing_config(self) -> list[str]:
        missing: list[str] = []
        if not self.host:
            missing.append(ENV_HOST)
        if not self.user:
            missing.append(ENV_USER)
        if not self._password:
            missing.append(ENV_PASSWORD)
        return missing

    def _safe(self, exc: BaseException) -> str:
        text = f"{type(exc).__name__}: {exc}"[:160]
        if self._password:
            text = text.replace(self._password, "***")
        return text

    def _new_client(self) -> Any:
        if self._client_factory is not None:
            return self._client_factory(self.host, self.port, self.timeout)
        if self.ssl:
            kwargs: dict[str, Any] = {}
            if not self.verify_ssl:
                import ssl as ssl_module
                context = ssl_module.create_default_context()
                context.check_hostname = False
                context.verify_mode = ssl_module.CERT_NONE
                kwargs["ssl_context"] = context
            return imaplib.IMAP4_SSL(self.host, self.port, timeout=self.timeout, **kwargs)
        return imaplib.IMAP4(self.host, self.port, timeout=self.timeout)

    def _since_date(self) -> str:
        day = (datetime.now() - timedelta(days=self.since_days)).date()
        return f"{day.day:02d}-{MONTHS[day.month - 1]}-{day.year}"

    def poll(self, *, limit: int = 50) -> Result:
        self.poll_calls += 1
        if self.fail_with:
            return Result.failure(self.fail_with, f"注入的收件箱读取失败：{self.fail_with}")
        missing = self._missing_config()
        if missing:
            return Result.failure(
                errors.CAPABILITY_MISSING,
                "IMAP 收件箱未配置：缺环境变量 " + " / ".join(missing)
                + "（只读环境变量，凭据不入日志与报告）")
        client: Any = None
        try:
            client = self._new_client()
        except Exception as exc:
            return Result.failure(errors.CONNECTION_ERROR,
                                  f"IMAP 连接失败：{self._safe(exc)}")
        try:
            return self._poll_with(client, limit=limit)
        finally:
            try:
                client.logout()
            except Exception:
                pass

    def _poll_with(self, client: Any, *, limit: int) -> Result:
        try:
            typ, _ = client.login(self.user, self._password)
        except Exception as exc:
            return Result.failure(errors.LOGIN_REQUIRED, f"IMAP 登录失败：{self._safe(exc)}")
        if isinstance(typ, str) and typ.upper() != "OK":
            return Result.failure(errors.LOGIN_REQUIRED, "IMAP 登录未通过（服务器未受理）")
        try:
            typ, _ = client.select(self.folder, readonly=True)
        except Exception as exc:
            return Result.failure(errors.CAPABILITY_MISSING,
                                  f"IMAP 收件箱目录不可用：{self._safe(exc)}")
        if isinstance(typ, str) and typ.upper() != "OK":
            return Result.failure(errors.CAPABILITY_MISSING,
                                  f"IMAP 收件箱目录不可用：{self.folder}")
        since = self._since_date()
        try:
            typ, data = client.uid("search", None, "SINCE", since)
        except Exception as exc:
            return Result.failure(errors.CONNECTION_ERROR,
                                  f"IMAP 搜索失败：{self._safe(exc)}")
        if isinstance(typ, str) and typ.upper() != "OK":
            return Result.failure(errors.CONNECTION_ERROR,
                                  f"IMAP 搜索未成功：{self.folder}")
        uids = _parse_uids(data)
        max_items = max(1, min(int(limit), 200))
        selected = uids[-max_items:]
        source_ref = f"imap:{self.folder}"[:MAX_EVIDENCE_REF_CHARS]
        items: list[dict[str, Any]] = []
        skipped: dict[str, int] = {}
        scanned = 0

        def skip(reason: str) -> None:
            skipped[reason] = skipped.get(reason, 0) + 1

        for uid in selected:
            scanned += 1
            try:
                typ, payload = client.uid("fetch", uid, "(BODY.PEEK[])")
            except Exception:
                skip("fetch_failed")
                continue
            if isinstance(typ, str) and typ.upper() != "OK":
                skip("fetch_failed")
                continue
            raw = _fetch_bytes(payload)
            if raw is None:
                skip("fetch_failed")
                continue
            item, reason = parse_message(raw, uid=str(uid), platform=self.platform,
                                         account_id=self.account)
            if item is None:
                skip(reason or "parse_failed")
                continue
            if self.senders is not None and item["target_id"] not in self.senders:
                skip("sender_filtered")
                continue
            items.append(item)
        return Result.success(
            {"replies": items, "count": len(items), "source": "imap",
             "source_ref": source_ref, "scanned": scanned,
             "skipped": sum(skipped.values()), "skipped_reasons": skipped},
            evidence={"captured_at": _now(), "source": "inbox.imap", "raw_ref": source_ref,
                      "note": "IMAP 只读拉取（readonly + BODY.PEEK，不改已读/不删信/不发送）；"
                              "不回复、不自动退订"})


def _parse_uids(data: Any) -> list[str]:
    uids: list[str] = []
    for chunk in data or []:
        if isinstance(chunk, (bytes, bytearray)):
            text = bytes(chunk).decode("ascii", "ignore")
        elif isinstance(chunk, str):
            text = chunk
        else:
            continue
        uids.extend(part for part in text.replace(",", " ").split() if part.isdigit())
    seen: set[str] = set()
    ordered: list[str] = []
    for uid in uids:
        if uid not in seen:
            seen.add(uid)
            ordered.append(uid)
    return ordered


def _fetch_bytes(payload: Any) -> bytes | None:
    for part in payload or []:
        if isinstance(part, tuple) and len(part) >= 2 and isinstance(part[1], (bytes, bytearray)):
            return bytes(part[1])
    return None
