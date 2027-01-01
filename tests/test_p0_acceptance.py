"""P0 验收：无真实平台调用即可跑通全链路。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from src import errors, router
from src.adapters.fake import FakeReadAdapter
from src.dao import DAO
from src.registry import build_registry

SAMPLE = {
    "platform": "fake",
    "creator_id": "10001",
    "homepage_url": "https://fake.example.com/u/10001",
    "strategy": "A",
    "nickname": "设计工作室阿岚",
    "qualified": 1,
    "evidence": "品牌视觉设计，接中小企业单",
    "source_url": "https://fake.example.com/p/7001",
    "source_id": "p-7001",
    "notes": "定位与需求匹配；缺项为预算区间",
}


class P0Acceptance(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dao = DAO(Path(self._tmp.name) / "lead.db")
        self.dao.init_db()
        self.reg = build_registry(self.dao, FakeReadAdapter())

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_check_creator_before_and_after(self) -> None:
        key = {"platform": "fake", "creator_id": "10001"}
        before = self.reg.call("lead.check_creator", key)
        self.assertTrue(before.ok)
        self.assertFalse(before.data["exists"])
        self.reg.call("lead.record_creator", SAMPLE)
        after = self.reg.call("lead.check_creator", key)
        self.assertTrue(after.data["exists"])

    def test_repeat_record_is_upsert(self) -> None:
        first = self.reg.call("lead.record_creator", SAMPLE)
        second = self.reg.call("lead.record_creator", SAMPLE)
        self.assertTrue(first.ok, first.to_json())
        self.assertTrue(second.ok, second.to_json())
        self.assertEqual(first.data["action"], "inserted")
        self.assertEqual(second.data["action"], "updated")
        self.assertEqual(first.data["id"], second.data["id"])
        self.assertEqual(self.dao.count_leads(), 1)

    def test_unknown_tool_rejected(self) -> None:
        result = self.reg.call("no.such.tool", {})
        self.assertFalse(result.ok)
        self.assertEqual(result.error["code"], errors.UNKNOWN_TOOL)

    def test_unknown_param_rejected(self) -> None:
        result = self.reg.call("lead.check_creator",
                               {"platform": "fake", "creator_id": "10001", "typo": 1})
        self.assertFalse(result.ok)
        self.assertEqual(result.error["code"], errors.INVALID_PARAMS)

    def test_limit_cap_for_strategy_a(self) -> None:
        base = {"platform": "fake", "creator_id": "10001"}
        over = self.reg.call("hunter.list_works", dict(base, limit=12))
        self.assertFalse(over.ok)
        self.assertEqual(over.error["code"], errors.INVALID_PARAMS)
        ok = self.reg.call("hunter.list_works", dict(base, limit=10))
        self.assertTrue(ok.ok)
        self.assertEqual(len(ok.data["works"]), 10)

    def test_rate_limit_reported_separately(self) -> None:
        failing = build_registry(self.dao, FakeReadAdapter(fail_with=errors.RATE_LIMITED))
        result = failing.call("hunter.search", {"platform": "fake", "keyword": "品牌设计"})
        self.assertFalse(result.ok)
        self.assertEqual(result.error["code"], errors.RATE_LIMITED)
        self.assertNotIn("无潜客", result.error["message"])

    def test_post_record_idempotent(self) -> None:
        payload = {"platform": "fake", "post_url": "https://fake.example.com/p/7001", "strategy": "B"}
        a = self.reg.call("lead.record_post", payload)
        b = self.reg.call("lead.record_post", payload)
        self.assertTrue(a.ok and b.ok)
        self.assertEqual(a.data["id"], b.data["id"])
        self.assertEqual(a.data["replied"], 0)

    def test_descriptions_are_prompt_sized(self) -> None:
        for item in self.reg.descriptions():
            self.assertEqual(set(item), {"name", "description", "capability"})

    def test_router_loads_p1_p2_packs_and_reports_gap(self) -> None:
        hit = router.route("帮我找客户的线索")
        self.assertEqual(hit["capability"], "workflow")
        self.assertEqual(hit["phase"], "P1")
        self.assertIn("Lead Hunting", router.load_pack("workflows/lead_hunting.md"))
        self.assertEqual(router.route("回复客户私信")["phase"], "P2")
        self.assertIn("Interaction", router.load_pack("workflows/interaction.md"))
        self.assertIn("能力缺口", router.load_pack("workflows/p3_cron.md"))


if __name__ == "__main__":
    unittest.main()
