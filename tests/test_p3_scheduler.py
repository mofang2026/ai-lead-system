"""P3 验收：两类 cron 任务、用户确认闸门、tick 匹配、待办生成与 §10 反向用例。"""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from src import errors, guard, router
from src.main import build_stack
from src.scheduler import cron_matches, parse_cron

DISCOVER = {"task_type": "discover", "scope": {"strategy": "A"},
            "cron_expr": "0 9 * * *", "user_confirmed": True}
FOLLOW_UP = {"task_type": "follow_up", "user_confirmed": True}
CONTACT = {
    "platform": "fake", "account_id": "me@example.com", "target_id": "ops@example.com",
    "channel": "email", "content": "您好，想介绍我们的方案。",
    "target_type": "email", "authorized": True,
}


class P3Scheduler(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.dao, self.reg, self.sched = build_stack(
            self.root / "lead.db", report_root=self.root / "reports",
            log_root=self.root / "logs")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _register(self, **overrides):
        return self.reg.call("schedule.register", dict(DISCOVER, **overrides))

    # ---- cron 表达式 ----

    def test_cron_parse_and_match(self) -> None:
        fields = parse_cron("0 9 * * 1-5")
        self.assertEqual(len(fields), 5)
        monday = datetime(2026, 12, 28, 9, 0)   # 2026-12-28 是周一
        self.assertTrue(cron_matches("0 9 * * 1-5", monday))
        self.assertFalse(cron_matches("0 9 * * 1-5", monday.replace(hour=10)))
        self.assertFalse(cron_matches("0 9 * * 1-5", datetime(2026, 12, 27, 9, 0)))
        self.assertTrue(cron_matches("*/15 * * * *", datetime(2026, 12, 28, 9, 30)))
        with self.assertRaises(ValueError):
            parse_cron("0 9 * *")

    # ---- 注册闸门（§6.4 / §8 #5）----

    def test_only_two_task_types(self) -> None:
        self.assertEqual(guard.SCHEDULE_TASK_TYPES, frozenset({"discover", "follow_up"}))
        bad = self.reg.call("schedule.register",
                            {"task_type": "monitor", "user_confirmed": True})
        self.assertEqual(bad.error["code"], errors.INVALID_PARAMS)
        self.assertEqual(self.dao.count_schedules(), 0)

    def test_user_confirmation_required(self) -> None:
        bad = self.reg.call("schedule.register",
                            {"task_type": "discover", "scope": {"strategy": "A"}})
        self.assertEqual(bad.error["code"], errors.AUTH_MISSING)
        self.assertEqual(self.dao.count_schedules(), 0)
        ok = self._register()
        self.assertTrue(ok.ok, ok.to_json())
        self.assertEqual(ok.data["enabled"], 1)
        self.assertEqual(self.dao.count_schedules(), 1)

    def test_scope_whitelist(self) -> None:
        bad = self._register(scope={"credential": "secret"})
        self.assertEqual(bad.error["code"], errors.INVALID_PARAMS)
        bad2 = self.reg.call("schedule.register", dict(FOLLOW_UP, scope={"strategy": "A"}))
        self.assertEqual(bad2.error["code"], errors.INVALID_PARAMS)
        self.assertEqual(self.dao.count_schedules(), 0)

    def test_invalid_cron_rejected(self) -> None:
        self.assertEqual(self._register(cron_expr="0 9 * *").error["code"],
                         errors.INVALID_PARAMS)
        self.assertEqual(self._register(cron_expr="99 9 * * *").error["code"],
                         errors.INVALID_PARAMS)

    def test_registration_idempotent(self) -> None:
        self._register()
        again = self.reg.call("schedule.register",
                              {"task_type": "discover", "scope": {"strategy": "A"},
                               "user_confirmed": True})
        self.assertEqual(again.data["action"], "existing")
        self.assertEqual(self.dao.count_schedules(), 1)

    def test_run_disabled_schedule_rejected(self) -> None:
        created = self.dao.create_schedule(task_type="follow_up", scope="{}",
                                           cron_expr="0 8 * * *", user_confirmed=False)
        hit = self.reg.call("schedule.run", {"schedule_id": created.data["schedule_id"]})
        self.assertEqual(hit.error["code"], errors.AUTH_MISSING)

    # ---- tick / run ----

    def test_tick_only_matches_enabled_cron(self) -> None:
        self._register()
        at9 = self.sched.tick("2026-12-28 09:00")
        self.assertEqual(at9.data["due"], 1)
        self.assertEqual(at9.data["runs"][0]["task_type"], "discover")
        at10 = self.sched.tick("2026-12-28 10:00")
        self.assertEqual(at10.data["due"], 0)
        self.assertEqual(at10.data["checked"], 1)

    def test_discover_run_writes_report_and_run_record(self) -> None:
        reg = self._register()
        run = self.reg.call("schedule.run", {"schedule_id": reg.data["schedule_id"]})
        self.assertTrue(run.ok, run.to_json())
        self.assertEqual(run.data["status"], "ok")
        detail = run.data["detail"]
        self.assertTrue(Path(detail["md_path"]).exists())
        self.assertIn("counts", detail)
        rows = self.dao.list_runs()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "ok")
        self.assertEqual(json.loads(rows[0]["detail"])["counts"], detail["counts"])

    def test_follow_up_generates_todo_once(self) -> None:
        reg = self.reg.call("schedule.register", FOLLOW_UP)
        sid = reg.data["schedule_id"]
        self.dao.add_follow_up(target_id="lead-20001", due_at="2026-12-27 08:00:00",
                               reason="客户说明天再买")
        self.dao.add_follow_up(target_id="lead-20002", due_at="2099-01-01 08:00:00",
                               reason="未来再谈")
        run = self.reg.call("schedule.run", {"schedule_id": sid})
        self.assertEqual(run.data["detail"]["due_count"], 1)
        self.assertEqual(len(self.dao.list_todos()), 1)
        self.assertTrue(Path(run.data["detail"]["todo_path"]).exists())
        self.assertIn("仅待办", Path(run.data["detail"]["todo_path"]).read_text(encoding="utf-8"))
        self.reg.call("schedule.run", {"schedule_id": sid})
        self.assertEqual(len(self.dao.list_todos()), 1)
        # 待办不等于处理完跟进项
        self.assertEqual(self.dao.due_follow_ups("2026-12-30 00:00:00")[0]["state"], "pending")

    def test_follow_up_tick_at_due_time(self) -> None:
        self.reg.call("schedule.register", FOLLOW_UP)  # 默认 0 8 * * *
        self.dao.add_follow_up(target_id="lead-20001", due_at="2026-12-28 07:00:00",
                               reason="到期")
        tick = self.sched.tick("2026-12-28 08:00")
        self.assertEqual(tick.data["due"], 1)
        self.assertEqual(len(self.dao.list_todos()), 1)

    # ---- §10 反向必测 ----

    def test_contact_does_not_create_schedule(self) -> None:
        pv = self.reg.call("contact.preview", CONTACT)
        self.reg.call("contact.confirm", {"request_id": pv.data["request_id"],
                                          "content_hash": pv.data["content_hash"]})
        self.assertEqual(self.dao.count_schedules(), 0)
        self.assertEqual(self.dao.list_runs(), [])

    def test_crontab_fragment_is_manual_only(self) -> None:
        self._register()
        self.reg.call("schedule.register", FOLLOW_UP)
        text = self.sched.render_crontab()
        self.assertIn("cron tick", text)
        self.assertIn("不自动写 crontab", text)
        self.assertIn("discover", text)
        self.assertIn("follow_up", text)
        self.assertNotIn("monitor", text)

    def test_status_and_router(self) -> None:
        self._register()
        status = self.reg.call("schedule.status", {})
        self.assertEqual(len(status.data["schedules"]), 1)
        self.assertEqual(status.data["task_types"], ["discover", "follow_up"])
        self.assertEqual(router.route("配置定时任务")["phase"], "P3")
        self.assertIn("Scheduler", router.load_pack("workflows/scheduler.md"))

    def test_migration_user_version(self) -> None:
        with self.dao.connect() as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        self.assertEqual(version, 10)


if __name__ == "__main__":
    unittest.main()
