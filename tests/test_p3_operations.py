"""P3 运营化验收：日报口径、跟进表工具入口、显式闸门与 §10 反向用例。"""
from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from src import errors, guard, router
from src.main import SAMPLE_CREATOR, build_stack

CONTACT = {
    "platform": "fake", "account_id": "me@example.com", "target_id": "ops@example.com",
    "channel": "email", "content": "您好，想介绍我们的方案。",
    "target_type": "email", "authorized": True,
}
FOLLOW_UP = {"target_id": "lead-20001", "due_at": "2026-12-29 09:00",
             "reason": "客户说明天再买"}


class P3Operations(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.dao, self.reg, self.sched = build_stack(
            self.root / "lead.db", report_root=self.root / "reports",
            log_root=self.root / "logs")
        self.today = datetime.now().strftime(guard.DAILY_DATE_FORMAT)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _daily(self, **params):
        return self.reg.call("report.daily", params)

    # ---- 注册与路由 ----

    def test_tools_registered(self) -> None:
        for name in ("report.daily", "followup.add", "followup.list", "followup.resolve"):
            self.assertIsNotNone(self.reg.spec(name))
        self.assertEqual(len(self.reg.names), 41)

    def test_operations_route(self) -> None:
        self.assertEqual(router.route("生成运营日报")["pack"], "workflows/operations.md")
        self.assertEqual(router.route("登记跟进表")["pack"], "workflows/operations.md")
        self.assertEqual(router.route("登记跟进表")["phase"], "P3")
        self.assertIn("Operations", router.load_pack("workflows/operations.md"))
        self.assertEqual(router.route("回复客户私信")["pack"], "workflows/interaction.md")

    # ---- 日报 ----

    def test_daily_written_with_sections(self) -> None:
        result = self._daily(date=self.today)
        self.assertTrue(result.ok, result.to_json())
        path = Path(result.data["md_path"])
        self.assertEqual(path.parent.name, "daily")
        self.assertTrue(path.exists())
        text = path.read_text(encoding="utf-8")
        for title in ("线索发现", "联络状态", "调度与待办"):
            self.assertIn(title, text)

    def test_daily_no_conclusion_or_sensitive_content(self) -> None:
        pv = self.reg.call("contact.preview", CONTACT)
        text = Path(self._daily(date=self.today).data["md_path"]).read_text(encoding="utf-8")
        self.assertTrue(pv.ok)
        self.assertNotIn("无潜客", text)
        self.assertNotIn(CONTACT["content"], text)
        self.assertNotIn(CONTACT["account_id"], text)

    def test_daily_status_columns_and_wording(self) -> None:
        text = Path(self._daily(date=self.today).data["md_path"]).read_text(encoding="utf-8")
        for key in ("rate_limited", "insufficient_sample", "blocked"):
            self.assertIn(key, text)          # 零值也显式列出，不折叠
        self.assertIn("不代表送达或回应", text)
        self.assertIn("平台受理", text)
        self.assertIn("仅两类调度", text)
        self.assertIn("按**当前状态**口径", text)

    def test_daily_snapshot_matches_db_facts(self) -> None:
        self.reg.call("lead.record_creator", SAMPLE_CREATOR)
        self.reg.call("contact.preview", CONTACT)
        snap = self._daily(date=self.today).data["snapshot"]
        self.assertEqual(snap["date"], self.today)
        self.assertEqual(snap["leads"]["new"], 1)
        self.assertEqual(snap["contacts"]["new"], 1)
        self.assertEqual(snap["contacts"]["by_state"].get("authorized"), 1)
        self.assertEqual(snap["contacts"]["by_evidence"].get("none"), 1)
        self.assertIn("by_status", snap["collection"])
        self.assertIn("by_task_type", snap["schedules"])

    def test_daily_bad_date(self) -> None:
        for bad in ("2026/12/28", "2026-13-01", "yesterday"):
            result = self._daily(date=bad)
            self.assertFalse(result.ok)
            self.assertEqual(result.error["code"], errors.INVALID_PARAMS)

    def test_daily_is_not_a_schedule(self) -> None:
        self.assertTrue(self._daily(date=self.today).ok)
        self.assertEqual(self.dao.count_schedules(), 0)
        self.assertEqual(self.dao.list_runs(), [])

    def test_daily_default_date(self) -> None:
        self.assertTrue(self._daily().ok)

    # ---- 跟进表工具入口 ----

    def test_followup_add_explicit(self) -> None:
        result = self.reg.call("followup.add", FOLLOW_UP)
        self.assertTrue(result.ok, result.to_json())
        self.assertEqual(result.data["state"], "pending")
        self.assertEqual(result.data["schedule_created"], 0)
        self.assertEqual(self.dao.count_schedules(), 0)
        self.assertEqual(len(self.dao.list_follow_ups()), 1)

    def test_followup_add_validation(self) -> None:
        cases = (
            dict(FOLLOW_UP, reason="  "),
            dict(FOLLOW_UP, due_at="明天"),
            dict(FOLLOW_UP, reason="a" * 201),
            dict(FOLLOW_UP, reason="line1\nline2"),
            dict(FOLLOW_UP, target_id=""),
        )
        for payload in cases:
            result = self.reg.call("followup.add", payload)
            self.assertFalse(result.ok)
            self.assertEqual(result.error["code"], errors.INVALID_PARAMS)
        self.assertEqual(len(self.dao.list_follow_ups()), 0)

    def test_followup_list_filters(self) -> None:
        self.reg.call("followup.add", FOLLOW_UP)
        self.reg.call("followup.add", dict(FOLLOW_UP, target_id="lead-20002",
                                           due_at="2026-12-27 08:00"))
        pending = self.reg.call("followup.list", {"state": "pending"})
        self.assertEqual(pending.data["count"], 2)
        early = self.reg.call("followup.list", {"due_before": "2026-12-28 00:00:00"})
        self.assertEqual(early.data["count"], 1)
        self.assertEqual(early.data["items"][0]["target_id"], "lead-20002")
        all_items = self.reg.call("followup.list", {})
        self.assertEqual(all_items.data["count"], 2)

    def test_followup_resolve_state_machine(self) -> None:
        fid = self.reg.call("followup.add", FOLLOW_UP).data["id"]
        bad = self.reg.call("followup.resolve", {"id": fid, "state": "pending"})
        self.assertEqual(bad.error["code"], errors.INVALID_PARAMS)
        missing = self.reg.call("followup.resolve", {"id": 999, "state": "done"})
        self.assertEqual(missing.error["code"], errors.INVALID_PARAMS)
        done = self.reg.call("followup.resolve", {"id": fid, "state": "done"})
        self.assertTrue(done.ok)
        self.assertEqual(self.dao.get_follow_up(fid)["state"], "done")
        again = self.reg.call("followup.resolve", {"id": fid, "state": "cancelled"})
        self.assertEqual(again.error["code"], errors.DUPLICATE)

    def test_resolve_does_not_touch_todos(self) -> None:
        fid = self.reg.call("followup.add", FOLLOW_UP).data["id"]
        self.reg.call("schedule.register", {"task_type": "follow_up", "user_confirmed": True})
        self.sched.tick("2026-12-30 09:00")       # 生成待办
        self.reg.call("followup.resolve", {"id": fid, "state": "done"})
        self.assertTrue(all(t["state"] == "pending" for t in self.dao.list_todos()))

    def test_contact_does_not_auto_write_follow_up(self) -> None:
        pv = self.reg.call("contact.preview", CONTACT)
        self.reg.call("contact.confirm", {"request_id": pv.data["request_id"],
                                          "content_hash": pv.data["content_hash"]})
        self.assertEqual(len(self.dao.list_follow_ups()), 0)
        self.assertEqual(self.dao.count_schedules(), 0)

    # ---- guard 与调度片段 ----

    def test_guard_helpers(self) -> None:
        self.assertEqual(guard.parse_date("2026-12-28"), "2026-12-28")
        self.assertEqual(guard.parse_when("2026-12-28 09:00").hour, 9)
        with self.assertRaises(guard.GuardError):
            guard.parse_when("不是时间")
        with self.assertRaises(guard.GuardError):
            guard.assert_follow_up_resolve("pending")
        self.assertEqual(guard.FOLLOW_UP_RESOLVE_STATES, frozenset({"done", "cancelled"}))

    def test_empty_crontab_notice(self) -> None:
        self.assertIn("当前无已启用调度", self.sched.render_crontab())


if __name__ == "__main__":
    unittest.main()
