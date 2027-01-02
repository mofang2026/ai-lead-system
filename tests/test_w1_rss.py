"""W1 验收：真实读适配器（RSS/Atom 公开订阅源）。

全部基于本地真实快照，不依赖网络、不发起任何平台写动作。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

from src import errors
from src.adapters.fake import FakeReadAdapter
from src.adapters.rss import DEFAULT_FEEDS, RssReadAdapter
from src.main import build, make_read_adapter
from src.result import Result
from src.workflows import lead_hunting as hunting

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "tests" / "fixtures" / "ruanyifeng-atom.xml"
INTENT_FIXTURE = ROOT / "tests" / "fixtures" / "v2ex-intent-rss.xml"


def adapter(**kwargs):
    return RssReadAdapter(feed_file=FIXTURE, **kwargs)


class W1RssAdapter(unittest.TestCase):
    def test_snapshot_is_real_atom(self):
        root = ET.fromstring(FIXTURE.read_bytes())
        ns = "{http://www.w3.org/2005/Atom}"
        self.assertEqual(root.findtext(ns + "title"), "阮一峰的网络日志")
        self.assertGreaterEqual(len(root.findall(ns + "entry")), 3)

    def test_search_returns_real_fields(self):
        r = adapter().search("", 10)
        self.assertTrue(r.ok)
        items = r.data["items"]
        self.assertEqual(len(items), 3)
        for it in items:
            self.assertEqual(it["platform"], "rss")
            self.assertTrue(it["creator_id"].startswith("www.ruanyifeng.com.item."))
            self.assertNotIn("/", it["creator_id"])
            self.assertTrue(it["item_id"] and it["url"] and it["title"])
            self.assertTrue(it["url"].startswith("http://www.ruanyifeng.com/blog/"))
        # 条目级身份：同一 feed 的 3 条 entry 不再被压成 1 个 host
        self.assertEqual(len({it["creator_id"] for it in items}), 3)
        self.assertEqual(r.evidence["source"], "rss")
        self.assertIn("ruanyifeng-atom.xml", str(r.evidence["raw_ref"]))

    def test_keyword_filter_and_limit(self):
        a = adapter()
        self.assertEqual(len(a.search("密码学", 10).data["items"]), 1)
        self.assertEqual(len(a.search("不存在的词", 10).data["items"]), 0)
        self.assertEqual(len(a.search("周刊", 2).data["items"]), 2)

    def test_profile_uses_real_homepage(self):
        a = adapter()
        cid = a.search("", 10).data["items"][0]["creator_id"]
        r = a.get_profile(cid)
        self.assertTrue(r.ok)
        p = r.data["profile"]
        # 意向源口径：主页是帖子的真实 link，不再是 channel 的栏目主页
        self.assertEqual(p["homepage_url"],
                         "http://www.ruanyifeng.com/blog/2026/12/weekly-issue-425.html")
        self.assertEqual(p["nickname"], "阮一峰")
        self.assertTrue(a.get_profile("unknown.example.com").ok is False)

    def test_works_are_original_text(self):
        a = adapter()
        cid = a.search("", 10).data["items"][0]["creator_id"]
        r = a.list_works(cid, 10)
        self.assertTrue(r.ok)
        works = r.data["works"]
        self.assertEqual(len(works), 1)
        self.assertTrue(works[0]["title"].startswith("科技爱好者周刊"))
        self.assertTrue(works[0]["summary"])
        self.assertNotIn("<", works[0]["summary"])

    def test_comments_report_capability_gap(self):
        r = adapter().list_comments("http://www.ruanyifeng.com/blog/2026/12/weekly-issue-425.html")
        self.assertFalse(r.ok)
        self.assertEqual(r.error["code"], errors.CAPABILITY_MISSING)
        self.assertIn("不编造评论", r.error["message"])

    def test_injected_error_code_not_folded_into_no_result(self):
        for code in (errors.RATE_LIMITED, errors.LOGIN_REQUIRED, errors.CONNECTION_ERROR):
            r = adapter(fail_with=code).search("周刊", 10)
            self.assertFalse(r.ok)
            self.assertEqual(r.error["code"], code)
            self.assertIn("不是线索结论", r.error["message"])

    def test_http_errors_are_classified(self):
        a = RssReadAdapter(feeds=["https://example.test/feed.xml"])
        for status, expected in ((429, errors.RATE_LIMITED),
                                 (401, errors.LOGIN_REQUIRED),
                                 (500, errors.CONNECTION_ERROR)):
            with patch.object(a._opener, "open",
                              side_effect=urllib.error.HTTPError("u", status, "err", {}, None)):
                r = a.search("x", 5)
            self.assertEqual(r.error["code"], expected)
        with patch.object(a._opener, "open", side_effect=TimeoutError("slow")):
            self.assertEqual(a.search("x", 5).error["code"], errors.CONNECTION_ERROR)

    def test_bad_xml_reports_capability_missing(self):
        with patch.object(RssReadAdapter, "_fetch", return_value=(b"not xml", None)):
            r = RssReadAdapter(feeds=["https://example.test/feed.xml"]).search("x", 5)
        self.assertEqual(r.error["code"], errors.CAPABILITY_MISSING)

    def test_end_to_end_counts_match_manual_check(self):
        """3 条真实 entry、条目级去重 → 探索 3 / 匹配 3 / 跳过 0 / 不可核实 0。

        旧口径按 host 去重时只有 1 条线索（另 2 条 skipped）；修 creator_id 后
        一个 feed 终于能出 3 条互不合并的线索，这是本次修复要锁定的行为。
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "reports"
            dao, reg = build(Path(tmp) / "w1.db", read_adapter=adapter(), report_root=root)
            scope = hunting.Scope(platform="rss", strategy="A", keyword="周刊",
                                  match_terms=("周刊", "科技"))
            result = hunting.run(scope, dao, reg, report_root=root)
            self.assertTrue(result.ok)
            self.assertEqual(result.data["counts"],
                             {"explored": 3, "matched": 3, "skipped": 0, "unverifiable": 0})
            md = Path(result.data["md_path"]).read_text(encoding="utf-8")
            payload = json.loads(Path(result.data["json_path"]).read_text(encoding="utf-8"))
            self.assertIn("| platform | rss |", md)
            self.assertNotIn("无潜客", md)
            self.assertEqual(payload["collection_status"][0]["status"], "ok")
            self.assertEqual(len(payload["leads"]), 3)
            self.assertEqual(len({l["creator_id"] for l in payload["leads"]}), 3)
            self.assertIn("www.ruanyifeng.com", payload["leads"][0]["creator_id"])
            self.assertIn("科技爱好者周刊", payload["leads"][0]["evidence"])

    def test_default_factory_stays_fake(self):
        self.assertIsInstance(make_read_adapter(), FakeReadAdapter)
        self.assertIsInstance(make_read_adapter("rss"), RssReadAdapter)

    def test_cli_switch_reads_real_source(self):
        cmd = [sys.executable, "-m", "src.main", "--read-adapter", "rss",
               "--rss-file", str(FIXTURE), "call", "hunter.search",
               "--params", '{"platform":"rss","keyword":"周刊","limit":3}']
        proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True,
                              encoding="utf-8", timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        d = json.loads(proc.stdout)
        self.assertTrue(d["ok"])
        self.assertEqual(len(d["data"]["items"]), 3)
        self.assertEqual(d["evidence"]["source"], "rss")


class IntentSourceRss(unittest.TestCase):
    """意向源口径：内容型周刊换成有人问「求推荐 / 预算 / 外包」的社区订阅源。"""

    def setUp(self):
        self.a = RssReadAdapter(feed_file=INTENT_FIXTURE)

    def test_default_feed_is_intent_source(self):
        self.assertEqual(DEFAULT_FEEDS, ("https://www.v2ex.com/index.xml",))
        self.assertNotIn("ruanyifeng", " ".join(DEFAULT_FEEDS))

    def test_each_post_has_own_creator_id(self):
        items = self.a.search("", 10).data["items"]
        self.assertEqual(len(items), 3)
        self.assertEqual(len({i["creator_id"] for i in items}), 3)
        for i in items:
            self.assertTrue(i["creator_id"].startswith("www.v2ex.com.item."))
            self.assertNotIn("/", i["creator_id"])  # guard 拒绝 URL / 短链形态

    def test_profile_points_to_post_and_intent_reaches_context(self):
        cid = self.a.search("", 10).data["items"][0]["creator_id"]
        p = self.a.get_profile(cid).data["profile"]
        self.assertEqual(p["homepage_url"], "https://www.v2ex.com/t/1010001")
        self.assertEqual(p["nickname"], "xiaobei_dev")
        self.assertIn("预算 3 万", p["bio"])
        works = self.a.list_works(cid).data["works"]
        self.assertEqual(len(works), 1)
        self.assertIn("有没有推荐的团队", works[0]["summary"])

    def test_keyword_filters_for_intent_posts(self):
        self.assertEqual(len(self.a.search("求推荐", 10).data["items"]), 2)
        self.assertEqual(len(self.a.search("不存在的词", 10).data["items"]), 0)

    def test_intent_source_yields_multiple_leads_and_excludes_review_post(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "reports"
            dao, reg = build(Path(tmp) / "intent.db", read_adapter=self.a, report_root=root)
            scope = hunting.Scope(platform="rss", strategy="A", keyword="",
                                  match_terms=("品牌", "设计", "求推荐", "预算"))
            result = hunting.run(scope, dao, reg, report_root=root)
            self.assertTrue(result.ok)
            self.assertEqual(result.data["counts"],
                             {"explored": 3, "matched": 2, "skipped": 1, "unverifiable": 0})
            payload = json.loads(Path(result.data["json_path"]).read_text(encoding="utf-8"))
            self.assertEqual(len(payload["leads"]), 2)
            self.assertEqual(len({l["creator_id"] for l in payload["leads"]}), 2)
            for lead in payload["leads"]:
                self.assertIn("v2ex.com", lead["homepage_url"])
                self.assertIn("v2ex.com", lead["source_url"])

    def test_partial_source_failure_does_not_kill_round(self):
        a = RssReadAdapter(feeds=["https://good.example/feed.xml",
                                  "https://bad.example/feed.xml"])
        good = FIXTURE.read_bytes()

        def fake_fetch(url):
            if "bad" in url:
                return None, Result.failure(errors.CONNECTION_ERROR, "RSS 源不可达：bad")
            return good, None

        with patch.object(RssReadAdapter, "_fetch", side_effect=fake_fetch):
            r = a.search("", 10)
        self.assertTrue(r.ok)
        self.assertEqual(len(r.data["items"]), 3)
        self.assertEqual(r.data["source_count"], 1)
        self.assertEqual(len(r.evidence["source_errors"]), 1)
        self.assertEqual(r.evidence["source_errors"][0]["code"], errors.CONNECTION_ERROR)

    def test_cli_switch_reads_intent_source(self):
        cmd = [sys.executable, "-m", "src.main", "--read-adapter", "rss",
               "--rss-file", str(INTENT_FIXTURE), "call", "hunter.search",
               "--params", '{"platform":"rss","keyword":"求推荐","limit":3}']
        proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True,
                              encoding="utf-8", timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        d = json.loads(proc.stdout)
        self.assertTrue(d["ok"])
        self.assertEqual(len(d["data"]["items"]), 2)
        self.assertEqual(len({i["creator_id"] for i in d["data"]["items"]}), 2)


class W1RssProxy(unittest.TestCase):
    """代理是显式覆盖，不猜端口、不改全局配置；失败证据里留本轮使用的代理。"""

    def test_explicit_proxy_builds_dedicated_opener(self):
        proxy = "http://127.0.0.1:7897"
        a = adapter(proxy=proxy)
        self.assertEqual(a.proxy, proxy)
        handlers = [h for h in a._opener.handlers
                    if isinstance(h, urllib.request.ProxyHandler)]
        self.assertEqual(len(handlers), 1)
        self.assertEqual(handlers[0].proxies, {"http": proxy, "https": proxy})
        self.assertEqual(a._evidence("ref")["proxy"], proxy)

    def test_no_proxy_keeps_urllib_env_behavior(self):
        a = adapter()
        self.assertIsNone(a.proxy)
        self.assertEqual(a._evidence("ref")["proxy"], "env")

    def test_fetch_uses_configured_opener(self):
        a = RssReadAdapter(feeds=["https://example.test/feed.xml"],
                           proxy="http://127.0.0.1:7897")
        seen: dict = {}

        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b"<rss/>"

        class FakeOpener:
            def open(self, req, timeout=None):
                seen["url"] = req.full_url
                seen["timeout"] = timeout
                return FakeResp()

        a._opener = FakeOpener()  # type: ignore[assignment]
        raw, failure = a._fetch("https://example.test/feed.xml")
        self.assertIsNone(failure)
        self.assertEqual(raw, b"<rss/>")
        self.assertEqual(seen, {"url": "https://example.test/feed.xml",
                                "timeout": a.timeout})

    def test_env_and_factory_wire_proxy(self):
        with patch.dict(os.environ, {"RSS_PROXY": "http://127.0.0.1:7897"}):
            self.assertEqual(make_read_adapter("rss").proxy, "http://127.0.0.1:7897")
        self.assertEqual(
            make_read_adapter("rss", rss_proxy="http://127.0.0.1:1").proxy,
            "http://127.0.0.1:1")

    def test_cli_flag_reaches_evidence(self):
        cmd = [sys.executable, "-m", "src.main", "--read-adapter", "rss",
               "--rss-proxy", "http://127.0.0.1:7897",
               "--rss-file", str(INTENT_FIXTURE), "call", "hunter.search",
               "--params", '{"platform":"rss","keyword":"求推荐","limit":2}']
        proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True,
                              encoding="utf-8", timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        d = json.loads(proc.stdout)
        self.assertTrue(d["ok"])
        self.assertEqual(d["evidence"]["proxy"], "http://127.0.0.1:7897")


if __name__ == "__main__":
    unittest.main()
