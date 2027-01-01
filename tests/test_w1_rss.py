"""W1 验收：真实读适配器（RSS/Atom 公开订阅源）。

全部基于本地真实快照，不依赖网络、不发起任何平台写动作。
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

from src import errors
from src.adapters.fake import FakeReadAdapter
from src.adapters.rss import RssReadAdapter
from src.main import build, make_read_adapter
from src.workflows import lead_hunting as hunting

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "tests" / "fixtures" / "ruanyifeng-atom.xml"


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
            self.assertEqual(it["creator_id"], "www.ruanyifeng.com")
            self.assertTrue(it["item_id"] and it["url"] and it["title"])
            self.assertTrue(it["url"].startswith("http://www.ruanyifeng.com/blog/"))
        self.assertEqual(r.evidence["source"], "rss")
        self.assertIn("ruanyifeng-atom.xml", str(r.evidence["raw_ref"]))

    def test_keyword_filter_and_limit(self):
        a = adapter()
        self.assertEqual(len(a.search("密码学", 10).data["items"]), 1)
        self.assertEqual(len(a.search("不存在的词", 10).data["items"]), 0)
        self.assertEqual(len(a.search("周刊", 2).data["items"]), 2)

    def test_profile_uses_real_homepage(self):
        r = adapter().get_profile("www.ruanyifeng.com")
        self.assertTrue(r.ok)
        p = r.data["profile"]
        self.assertEqual(p["homepage_url"], "http://www.ruanyifeng.com/blog/")
        self.assertEqual(p["nickname"], "阮一峰的网络日志")
        self.assertTrue(adapter().get_profile("unknown.example.com").ok is False)

    def test_works_are_original_text(self):
        r = adapter().list_works("www.ruanyifeng.com", 10)
        self.assertTrue(r.ok)
        works = r.data["works"]
        self.assertLessEqual(len(works), 10)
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
            with patch("urllib.request.urlopen",
                       side_effect=urllib.error.HTTPError("u", status, "err", {}, None)):
                r = a.search("x", 5)
            self.assertEqual(r.error["code"], expected)
        with patch("urllib.request.urlopen", side_effect=TimeoutError("slow")):
            self.assertEqual(a.search("x", 5).error["code"], errors.CONNECTION_ERROR)

    def test_bad_xml_reports_capability_missing(self):
        with patch.object(RssReadAdapter, "_fetch", return_value=(b"not xml", None)):
            r = RssReadAdapter(feeds=["https://example.test/feed.xml"]).search("x", 5)
        self.assertEqual(r.error["code"], errors.CAPABILITY_MISSING)

    def test_end_to_end_counts_match_manual_check(self):
        """3 条真实 entry、同一 host 去重 → 探索 3 / 匹配 1 / 跳过 2 / 不可核实 0。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "reports"
            dao, reg = build(Path(tmp) / "w1.db", read_adapter=adapter(), report_root=root)
            scope = hunting.Scope(platform="rss", strategy="A", keyword="周刊",
                                  match_terms=("周刊", "科技"))
            result = hunting.run(scope, dao, reg, report_root=root)
            self.assertTrue(result.ok)
            self.assertEqual(result.data["counts"],
                             {"explored": 3, "matched": 1, "skipped": 2, "unverifiable": 0})
            md = Path(result.data["md_path"]).read_text(encoding="utf-8")
            payload = json.loads(Path(result.data["json_path"]).read_text(encoding="utf-8"))
            self.assertIn("| platform | rss |", md)
            self.assertNotIn("无潜客", md)
            self.assertEqual(payload["collection_status"][0]["status"], "ok")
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


if __name__ == "__main__":
    unittest.main()
