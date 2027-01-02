"""W1 真实读适配器：公开 RSS 2.0 / Atom 1.0 订阅源。

零第三方依赖、只读、无凭据、无平台写动作。实现 `ReadAdapter` 契约，
替换 `main.build_stack()` 的装配后，注册表 / guard / 报告 / 状态机一律不改。

契约映射（不创作任何字段）：
- `search`      → feed 条目按关键词过滤，item_id/url/title/published_at 全部来自原文
- `get_profile` → 条目级身份，homepage_url 必须是 feed 中真实出现的 link
- `list_works`  → 该条目的 title + summary 原文（仅去 HTML 标签）
- `list_comments`→ RSS/Atom 无评论语义，显式报 `CAPABILITY_MISSING`，不编造评论

**意向源口径**：默认源是「有人公开表达需求」的社区订阅源（求推荐 / 哪家好 / 预算 /
外包），不是技术周刊等内容源。内容型 feed 的条目没有采购意向，判定器再准也只会判
「不合格」。可选源清单与覆盖方式见 `docs/USER-GUIDE.md`；`--rss-feed` 可重复，
`--rss-file` 用本地快照离线复现。

**creator_id 粒度**：从 feed 的 host 下沉到条目级。旧口径把所有条目都记成 host，
撞上 `UNIQUE(platform, creator_id)` 后一个源终身只出 1 条线索；现在由条目稳定 ID
（`<id>` / `<guid>` / `<link>` 原文）派生 sha256 前 16 位，带 host 前缀防跨源冲突，
可复核、跨轮稳定、不同条目互不合并。
网络不可达 / 限频 / 需登录分别上报错误码，绝不折叠成「无潜客」；多源时单源失败
不拖垮整轮，失败明细进 evidence。

**代理**：`proxy` 显式覆盖 urllib 的默认代理行为（缺省沿用它读取的环境变量）。
某些网络里系统级 `HTTPS_PROXY` 不转发特定公开源，此时用 `--rss-proxy` / `RSS_PROXY`
指定可达节点即可，不改全局配置、不猜测端口；失败证据里记录本轮实际使用的代理。
"""
from __future__ import annotations

import hashlib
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

DEFAULT_FEEDS: tuple[str, ...] = ("https://www.v2ex.com/index.xml",)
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


def _item_creator(host: str, entry_id: str) -> str:
    """条目级可复核身份：host + 条目稳定 ID 的 sha256 前缀，不猜账号 ID。

    用 `.` 分隔而非 `/`：`guard.assert_recordable_creator` 拒绝含 `/` 的 creator_id
    （会被当成 URL / 短链），导致写入直接被 INVALID_PARAMS 挡下。
    """
    digest = hashlib.sha256(entry_id.encode("utf-8")).hexdigest()[:16]
    return f"{host}.item.{digest}"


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
    creator_id: str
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
                 fail_with: str | None = None,
                 proxy: str | None = None) -> None:
        self.feed_urls = tuple(feeds or DEFAULT_FEEDS)
        self.feed_file = Path(feed_file) if feed_file else None
        self.timeout = timeout
        self.fail_with = fail_with
        self.proxy = proxy
        # 显式代理优先；未配置时 build_opener() 的 ProxyHandler 仍读取环境变量。
        self._opener = (urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
            if proxy else urllib.request.build_opener())
        self._cache: dict[str, _Feed] = {}
        self._failures: list[Result] = []

    # ---- 拉取与解析 ----------------------------------------------------

    def _evidence(self, ref: str | list[str]) -> dict[str, Any]:
        ev: dict[str, Any] = {"captured_at": _now(), "source": "rss", "raw_ref": ref,
                              "proxy": self.proxy or "env"}
        if self._failures:
            ev["source_errors"] = [
                {"code": (f.error or {}).get("code"),
                 "message": (f.error or {}).get("message")}
                for f in self._failures
            ]
        return ev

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
            with self._opener.open(req, timeout=self.timeout) as resp:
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
            # Atom: <author><name>…</name></author>；RSS 2.0: <author>文本</author>
            # 另有 <dc:creator>（_children 按 local name 匹配，命名空间已剥离）。
            author = ""
            for a in _children(node, "author"):
                author = _child_text(a, "name") or _text("".join(a.itertext()))
                if author:
                    break
            if not author:
                author = _child_text(node, "creator")
            if not entry_id:
                continue  # 缺稳定 ID 直接跳过，不猜测编号
            entries.append(_Entry(entry_id=entry_id,
                                  creator_id=_item_creator(host, entry_id),
                                  url=entry_url,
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
        failures: list[Result] = []
        for url in self.feed_urls:
            if url in self._cache:
                feeds.append(self._cache[url])
                continue
            raw, failure = self._fetch(url)
            if failure is not None:
                failures.append(failure)
                continue
            ref = str(self.feed_file) if self.feed_file else url
            feed, failure = self._parse(raw or b"", ref)
            if failure is not None:
                failures.append(failure)
                continue
            self._cache[url] = feed  # type: ignore[assignment]
            feeds.append(feed)  # type: ignore[arg-type]
        self._failures = failures
        # 全部源都失败才上报错误码（单源行为不变）；部分失败时其余源照常出线索，
        # 失败明细随 evidence 的 source_errors 一起留下，不静默吞掉。
        if not feeds and failures:
            return failures[0]
        return feeds

    # ---- ReadAdapter 契约 ------------------------------------------------

    def _find_entry(self, creator_id: str,
                    feeds: list[_Feed]) -> tuple[_Feed | None, _Entry | None]:
        for feed in feeds:
            for entry in feed.entries:
                if entry.creator_id == creator_id:
                    return feed, entry
        return None, None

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
                    "creator_id": entry.creator_id,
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
        feed, entry = self._find_entry(creator_id, loaded)
        if feed is not None and entry is not None:
            # 意向源里「线索主体」是帖子本身：主页取帖子的真实 link，
            # 昵称/简介取原文作者与正文，不创作字段。
            return Result.success(
                {"profile": {"platform": self.platform, "creator_id": entry.creator_id,
                            "nickname": entry.author or entry.title,
                            "homepage_url": entry.url or feed.homepage_url,
                            "bio": entry.summary or entry.title}},
                evidence=self._evidence(feed.source_ref))
        return Result.failure(
            errors.NO_DATA, f"RSS 来源中没有可复核的账号：{creator_id}",
            evidence=self._evidence([f.source_ref for f in loaded]))

    def list_works(self, creator_id: str, limit: int = 10) -> Result:
        loaded = self._load_all()
        if isinstance(loaded, Result):
            return loaded
        feed, entry = self._find_entry(creator_id, loaded)
        if feed is not None and entry is not None:
            # 条目级身份下，「作品」就是该帖子的标题 + 正文；保证判定器
            # 拿得到「求推荐 / 预算 / 外包」这些意向原文作为 context。
            works = [{"work_id": entry.entry_id, "title": entry.title,
                      "summary": entry.summary, "published_at": entry.published_at}]
            return Result.success(
                {"works": works[:max(1, limit)], "total": 1, "creator_id": creator_id},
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
