"""W1 真实读适配器：公开 RSS 2.0 / Atom 1.0 订阅源。

零第三方依赖、只读、无凭据、无平台写动作。实现 `ReadAdapter` 契约，
替换 `main.build_stack()` 的装配后，注册表 / guard / 报告 / 状态机一律不改。

契约映射（不创作任何字段）：
- `search`      → feed 条目按关键词过滤，item_id/url/title/published_at 全部来自原文
- `get_profile` → feed 的 channel 元数据，homepage_url 必须是 feed 中真实出现的 link
- `list_works`  → 同一 feed 的条目（title + summary 原文，仅去 HTML 标签）
- `list_comments`→ RSS/Atom 无评论语义，显式报 `CAPABILITY_MISSING`，不编造评论

`creator_id` 取 feed 主页的 host（从真实 link 派生、可复核），不猜账号 ID。
网络不可达 / 限频 / 需登录分别上报错误码，绝不折叠成「无潜客」。
"""
from __future__ import annotations

import html
import re
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from src import errors
from src.result import Result

DEFAULT_FEEDS: tuple[str, ...] = ("https://www.ruanyifeng.com/blog/atom.xml",)
_TAG = re.compile(r"<[^>]+>")


def _now() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _text(value: str | None) -> str:
    """只做规范化：去标签 + 反转义，不创作内容。"""
    return " ".join(html.unescape(_TAG.sub(" ", value or "")).split())


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _children(node: ET.Element, name: str) -> list[ET.Element]:
    return [c for c in node if _local(c.tag) == name]


def _child_text(node: ET.Element, name: str) -> str:
    for child in _children(node, name):
        return _text("".join(child.itertext()))
    return ""


def _link_href(node: ET.Element, prefer_alternate: bool = True) -> str:
    links = _children(node, "link")
    if prefer_alternate:
        for link in links:
            rel = link.get("rel", "alternate")
            href = link.get("href") or _text("".join(link.itertext()))
            if rel == "alternate" and href:
                return href
    for link in links:
        href = link.get("href") or _text("".join(link.itertext()))
        if href:
            return href
    return ""


@dataclass(frozen=True)
class _Entry:
    entry_id: str
    url: str
    title: str
    summary: str
    published_at: str
    author: str


@dataclass(frozen=True)
class _Feed:
    host: str
    title: str
    homepage_url: str
    bio: str
    entries: tuple[_Entry, ...]
    source_ref: str


class RssReadAdapter:
    platform = "rss"

    def __init__(self, feeds: list[str] | tuple[str, ...] | None = None, *,
                 feed_file: str | Path | None = None,
                 timeout: float = 8.0,
                 fail_with: str | None = None) -> None:
        self.feed_urls = tuple(feeds or DEFAULT_FEEDS)
        self.feed_file = Path(feed_file) if feed_file else None
        self.timeout = timeout
        self.fail_with = fail_with
        self._cache: dict[str, _Feed] = {}

    # ---- 拉取与解析 ----------------------------------------------------

    def _evidence(self, ref: str | list[str]) -> dict[str, Any]:
        return {"captured_at": _now(), "source": "rss", "raw_ref": ref}

    def _fetch(self, url: str) -> tuple[bytes | None, Result | None]:
        if self.feed_file is not None:
            try:
                return self.feed_file.read_bytes(), None
            except OSError as exc:
                return None, Result.failure(
                    errors.CONNECTION_ERROR, f"RSS 快照不可读：{exc}",
                    evidence=self._evidence(str(self.feed_file)))
        req = urllib.request.Request(
            url, headers={"User-Agent": "ai-lead-system/W1 (public feed reader)"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.read(), None
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 503):
                code = errors.RATE_LIMITED
            elif exc.code in (401, 403):
                code = errors.LOGIN_REQUIRED
            else:
                code = errors.CONNECTION_ERROR
            return None, Result.failure(
                code, f"RSS 源 HTTP {exc.code}：{url}", evidence=self._evidence(url))
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return None, Result.failure(
                errors.CONNECTION_ERROR, f"RSS 源不可达（{type(exc).__name__}）：{url}",
                evidence=self._evidence(url))

    def _parse(self, raw: bytes, ref: str) -> tuple[_Feed | None, Result | None]:
        try:
            root = ET.fromstring(raw)
        except ET.ParseError as exc:
            return None, Result.failure(
                errors.CAPABILITY_MISSING, f"不是合法 RSS/Atom XML：{exc}",
                evidence=self._evidence(ref))
        kind = _local(root.tag)
        if kind == "feed":
            channel = root
            item_tag = "entry"
        elif kind == "rss":
            channels = _children(root, "channel")
            if not channels:
                return None, Result.failure(
                    errors.CAPABILITY_MISSING, "RSS 缺少 channel 节点",
                    evidence=self._evidence(ref))
            channel = channels[0]
            item_tag = "item"
        else:
            return None, Result.failure(
                errors.CAPABILITY_MISSING, f"不支持的 feed 根元素：{kind}",
                evidence=self._evidence(ref))

        title = _child_text(channel, "title")
        homepage = _link_href(channel)
        host = urlparse(homepage or ref).netloc or urlparse(ref).netloc
        bio = _child_text(channel, "subtitle") or _child_text(channel, "description") or title

        entries: list[_Entry] = []
        for node in _children(channel, item_tag):
            entry_url = _link_href(node)
            entry_id = _child_text(node, "id") or _child_text(node, "guid") or entry_url
            published = (_child_text(node, "updated") or _child_text(node, "published")
                         or _child_text(node, "pubDate"))
            summary = (_child_text(node, "summary") or _child_text(node, "content")
                       or _child_text(node, "description"))
            author = ""
            for a in _children(node, "author"):
                author = _child_text(a, "name")
                if author:
                    break
            if not entry_id:
                continue  # 缺稳定 ID 直接跳过，不猜测编号
            entries.append(_Entry(entry_id=entry_id, url=entry_url,
                                  title=_child_text(node, "title"), summary=summary,
                                  published_at=published, author=author))
        return _Feed(host=host, title=title, homepage_url=homepage, bio=bio,
                     entries=tuple(entries), source_ref=ref), None

    def _load_all(self) -> list[_Feed] | Result:
        if self.fail_with:
            return Result.failure(
                self.fail_with, f"真实读适配器注入错误 {self.fail_with}；这是采集状态，不是线索结论",
                evidence=self._evidence(list(self.feed_urls)))
        feeds: list[_Feed] = []
        for url in self.feed_urls:
            if url in self._cache:
                feeds.append(self._cache[url])
                continue
            raw, failure = self._fetch(url)
            if failure is not None:
                return failure
            ref = str(self.feed_file) if self.feed_file else url
            feed, failure = self._parse(raw or b"", ref)
            if failure is not None:
                return failure
            self._cache[url] = feed  # type: ignore[assignment]
            feeds.append(feed)  # type: ignore[arg-type]
        return feeds

    # ---- ReadAdapter 契约 ------------------------------------------------

    def search(self, keyword: str, limit: int = 20) -> Result:
        loaded = self._load_all()
        if isinstance(loaded, Result):
            return loaded
        items: list[dict[str, Any]] = []
        for feed in loaded:
            for entry in feed.entries:
                blob = f"{entry.title} {entry.summary}"
                if keyword and keyword not in blob:
                    continue
                items.append({
                    "platform": self.platform,
                    "item_id": entry.entry_id,
                    "url": entry.url,
                    "title": entry.title,
                    "published_at": entry.published_at,
                    "creator_id": feed.host,
                })
                if len(items) >= limit:
                    break
            if len(items) >= limit:
                break
        return Result.success(
            {"items": items[:limit], "captured_at": _now(), "keyword": keyword,
             "source_count": len(loaded)},
            evidence=self._evidence([f.source_ref for f in loaded]))

    def get_profile(self, creator_id: str) -> Result:
        loaded = self._load_all()
        if isinstance(loaded, Result):
            return loaded
        for feed in loaded:
            if feed.host == creator_id:
                return Result.success(
                    {"profile": {"platform": self.platform, "creator_id": feed.host,
                                "nickname": feed.title, "homepage_url": feed.homepage_url,
                                "bio": feed.bio}},
                    evidence=self._evidence(feed.source_ref))
        return Result.failure(
            errors.NO_DATA, f"RSS 来源中没有可复核的账号：{creator_id}",
            evidence=self._evidence([f.source_ref for f in loaded]))

    def list_works(self, creator_id: str, limit: int = 10) -> Result:
        loaded = self._load_all()
        if isinstance(loaded, Result):
            return loaded
        for feed in loaded:
            if feed.host == creator_id:
                works = [{"work_id": e.entry_id, "title": e.title, "summary": e.summary,
                          "published_at": e.published_at}
                         for e in feed.entries[:limit]]
                return Result.success(
                    {"works": works, "total": len(feed.entries), "creator_id": creator_id},
                    evidence=self._evidence(feed.source_ref))
        return Result.failure(
            errors.NO_DATA, f"RSS 来源中没有可复核的账号：{creator_id}",
            evidence=self._evidence([f.source_ref for f in loaded]))

    def list_comments(self, post_url: str, limit: int = 20) -> Result:
        # RSS/Atom 契约不含评论读取；策略 B 需接入带评论语义的公开来源，能力缺口显式上报
        return Result.failure(
            errors.CAPABILITY_MISSING,
            "RSS/Atom 来源不提供评论读取；策略 B 需另接带评论语义的来源，不编造评论",
            evidence=self._evidence(post_url))
