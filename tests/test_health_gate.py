"""一致性巡检的门禁语义：只读、确定性、退出码即结论。

这里刻意用原始 SQL 构造"正常流程不可能产生"的脏数据（stage=won 无转化、
matched 回复却停在 platform_ack）——正是巡检要抓的那类矛盾。
"""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from src import health, notifications
from src.dao import DAO
from src.main import build_stack, main


class HealthGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / "health.db"
        self.reports = self.root / "reports"
        self.reports.mkdir()
        self.dao = DAO(self.db)
        self.dao.init_db()
        self._seq = 0

    # ---- helpers -------------------------------------------------------
    def add_lead(self, **over):
        self._seq += 1
        values = {
            "platform": "fake", "creator_id": f"c{self._seq}", "nickname": f"线索{self._seq}",
            "homepage_url": f"https://fake.example.com/u/{self._seq}",
            "strategy": "A", "qualified": 1, "evidence": "我在找品牌设计服务",
            "stage": "new", "score": 0, "grade": "D",
        }
        values.update(over)
        columns = ", ".join(values)
        marks = ", ".join("?" for _ in values)
        with self.dao.connect() as conn:
            cur = conn.execute(f"INSERT INTO lead_creators ({columns}) VALUES ({marks})",
                               list(values.values()))
            return cur.lastrowid

    def add_request(self, request_id, *, state="platform_ack", draft_id=None):
        with self.dao.connect() as conn:
            conn.execute(
                "INSERT INTO contact_requests (request_id, platform, account_id, target_id,"
                " target_type, channel, content_hash, content, state, draft_id)"
                " VALUES (?, 'fake', 'me@example.com', 'c1', 'creator', 'dm', 'h', 'c', ?, ?)",
                (request_id, state, draft_id))

    def add_reply(self, reply_id, request_id, *, match_status="matched"):
        with self.dao.connect() as conn:
            conn.execute(
                "INSERT INTO inbound_replies (reply_id, platform, channel, external_id,"
                " request_id, target_id, match_status, body, body_hash, intent)"
                " VALUES (?, 'fake', 'dm', ?, ?, 'c1', ?, '你好', 'h2', 'positive')",
                (reply_id, f"ext-{reply_id}", request_id, match_status))

    def add_draft(self, draft_id, lead_id, *, state="pending", created_at=None):
        created = created_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self.dao.connect() as conn:
            conn.execute(
                "INSERT INTO contact_drafts (draft_id, lead_id, content, content_hash, basis,"
                " evidence_hash, prompt_version, review_state, created_by, created_at)"
                " VALUES (?, ?, '您好，想介绍我们的方案。', 'h', '[\"证据\"]', 'eh',"
                " 'draft-v1', ?, 'test', ?)",
                (draft_id, lead_id, state, created))

    def run_cli(self, *argv):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = main(["--db", str(self.db), "health", *argv])
        return code, buf.getvalue()

    def checks(self, **kwargs):
        kwargs.setdefault("report_root", self.reports)
        return health.run_checks(self.dao, **kwargs)

    # ---- 干净库 --------------------------------------------------------
    def test_clean_db_shape_and_pass(self):
        checks = self.checks()
        self.assertEqual(len(checks), 18)
        self.assertEqual(len({c.code for c in checks}), 18, "检查项 code 必须唯一")
        self.assertEqual(checks[0].code, "won-no-conv")
        self.assertFalse([c.code for c in checks if c.level == "error"])
        code, out = self.run_cli("--fail-on", "error")
        self.assertEqual(code, 0, out)
        self.assertIn("PASS", out)
        self.assertIn("18 项", out)

    def test_json_contract(self):
        code, out = self.run_cli("--json", "--fail-on", "error")
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["summary"]["total"], 18)
        levels = sum(payload["summary"][k] for k in ("error", "warn", "info", "ok"))
        self.assertEqual(levels, 18)
        self.assertEqual(len(payload["checks"]), 18)
        for check in payload["checks"]:
            self.assertEqual(set(check) >= {"code", "level", "title", "why", "items"}, True)

    # ---- B 档：账号 / 角色 / 审计 --------------------------------------
    def test_active_operators_without_admin_blocks_gate(self):
        from src import auth
        store = auth.AuthStore(self.db)
        store.create("alice", "reviewer", password="alicepass1")
        checks = {c.code: c for c in self.checks()}
        self.assertEqual(checks["auth-no-admin"].level, "error")
        self.assertEqual(self.run_cli("--fail-on", "error")[0], 1)

        store.create("root", "admin", password="rootpass12")
        checks = {c.code: c for c in self.checks()}
        self.assertEqual(checks["auth-no-admin"].level, "ok")

    def test_many_denied_calls_raise_warning(self):
        from src import auth
        store = auth.AuthStore(self.db)
        for _ in range(5):
            store.audit("draft.review", operator="eve", outcome="denied",
                        code=auth.errors.AUTH_DENIED)
        checks = {c.code: c for c in self.checks()}
        self.assertEqual(checks["auth-denied"].level, "warn")
        self.assertEqual(len(checks["auth-denied"].items), 5)

    def test_write_tool_without_permission_mapping_is_error(self):
        """auth-perm：写工具未在 TOOL_PERMISSIONS 声明权限点必须是 error。"""
        from src import auth

        self.assertEqual({c.code: c for c in self.checks()}["auth-perm"].level, "ok")
        saved = auth.TOOL_PERMISSIONS.pop("lead.score")
        try:
            checks = {c.code: c for c in self.checks()}
            self.assertEqual(checks["auth-perm"].level, "error")
            self.assertEqual([i.label for i in checks["auth-perm"].items], ["lead.score"])
            self.assertEqual(self.run_cli("--fail-on", "error")[0], 1)
        finally:
            auth.TOOL_PERMISSIONS["lead.score"] = saved

    # ---- 异常必须挡住 --------------------------------------------------
    def test_won_lead_without_conversion_fails_gate(self):
        self.add_lead(stage="won", score=90, grade="A", scored_at="2026-12-30 00:00:00",
                      score_reason='{"total": 90}')
        checks = {c.code: c for c in self.checks()}
        self.assertEqual(checks["won-no-conv"].level, "error")
        self.assertEqual(len(checks["won-no-conv"].items), 1)
        code, out = self.run_cli("--fail-on", "error")
        self.assertEqual(code, 1)
        self.assertIn("FAIL", out)

        code, out = self.run_cli("--json")
        self.assertEqual(code, 1)
        payload = json.loads(out)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["summary"]["error"], 1)

    def test_matched_reply_stuck_at_platform_ack_fails_gate(self):
        self.add_request("req-stuck", state="platform_ack")
        self.add_reply("rpl-stuck", "req-stuck", match_status="matched")
        checks = {c.code: c for c in self.checks()}
        self.assertEqual(checks["reply-not-advanced"].level, "error")
        self.assertEqual(self.run_cli("--fail-on", "error")[0], 1)

    def test_unmatched_reply_is_not_an_error(self):
        self.add_request("req-ok", state="platform_ack")
        self.add_reply("rpl-unmatched", "req-ok", match_status="unmatched")
        checks = {c.code: c for c in self.checks()}
        self.assertEqual(checks["reply-not-advanced"].level, "ok")
        self.assertEqual(self.run_cli("--fail-on", "error")[0], 0)

    # ---- 阈值语义 ------------------------------------------------------
    def test_fail_on_none_never_blocks(self):
        self.add_lead(stage="won")
        self.assertEqual(self.run_cli("--fail-on", "none")[0], 0)

    def test_fail_on_warn_blocks_on_warning_only_db(self):
        # 干净库仍有 warn（未登记调度 / 报告目录为空）
        code, out = self.run_cli("--fail-on", "warn")
        self.assertEqual(code, 1, out)

    # ---- 时间相关 ------------------------------------------------------
    def test_overdue_reports_warn_retention(self):
        """第 1 步：保留期超期派生文件只报 warn（不删文件，删除要显式 prune --apply）。"""
        old = self.reports / "2020-01-01"
        old.mkdir()
        stale = old / "leads-old.md"
        stale.write_text("旧报告", encoding="utf-8")
        past = (datetime.now() - timedelta(days=90)).timestamp()
        os.utime(stale, (past, past))
        checks = {c.code: c for c in self.checks()}
        self.assertEqual(checks["retention-overdue"].level, "warn")
        self.assertIn("reports", checks["retention-overdue"].items[0].label)
        self.assertTrue(stale.exists(), "巡检只统计，不得删除文件")
        self.assertEqual(self.run_cli("--fail-on", "warn")[0], 1)

    def test_overdue_inbound_reply_warns_retention(self):
        """第 3 步：超期 inbound_replies 正文纳入保留期巡检（只报 warn，不自动抹）。"""
        old_at = (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d %H:%M:%S")
        with self.dao.connect() as conn:
            conn.execute(
                "INSERT INTO inbound_replies (reply_id, platform, channel, external_id,"
                " target_id, match_status, body, body_hash, intent, received_at)"
                " VALUES ('rpl-old', 'email', 'email', 'ext-old', 'c1', 'unmatched',"
                " '旧回复正文', 'h', 'neutral', ?)", (old_at,))
        checks = {c.code: c for c in self.checks()}
        self.assertEqual(checks["retention-overdue"].level, "warn")
        labels = [i.label for i in checks["retention-overdue"].items]
        self.assertTrue(any("inbound_replies" in label for label in labels), labels)
        self.assertEqual(self.dao.get_reply("rpl-old")["body"], "旧回复正文",
                         "巡检只统计，不得改动正文")

    def test_stale_pending_draft_warns(self):
        lead_id = self.add_lead()
        old = (datetime.now() - timedelta(days=10)).strftime("%Y-%m-%d %H:%M:%S")
        self.add_draft("draft-old", lead_id, state="pending", created_at=old)
        checks = {c.code: c for c in self.checks()}
        self.assertEqual(checks["stale-drafts"].level, "warn")
        self.assertIn("10 天", checks["stale-drafts"].items[0].detail)

    def test_report_staleness_uses_now(self):
        (self.reports / "2026-01-01").mkdir()
        fresh = self.checks(now=datetime(2026, 1, 2, 9, 0))
        self.assertEqual({c.code: c for c in fresh}["stale-report"].level, "ok")
        stale = self.checks(now=datetime(2026, 1, 10, 9, 0))
        self.assertEqual({c.code: c for c in stale}["stale-report"].level, "warn")

    def test_latest_report_date(self):
        self.assertIsNone(health.latest_report_date(self.reports))
        for name in ("2026-01-01", "2026-02-03", "not-a-date", "2026-13-99"):
            (self.reports / name).mkdir()
        self.assertEqual(health.latest_report_date(self.reports).isoformat(), "2026-02-03")

    # ---- 与本项目现状对齐 ----------------------------------------------
    def test_all_checks_have_reason_and_known_level(self):
        for check in self.checks():
            self.assertIn(check.level, health.LEVELS, check.code)
            self.assertTrue(check.why.strip(), check.code)
            self.assertTrue(check.title.strip(), check.code)

    def test_cli_rejects_bad_now(self):
        code, out = self.run_cli("--now", "not-a-time")
        self.assertEqual(code, 2)
        self.assertIn("--now", out)


class SchedulerHealthGateTest(unittest.TestCase):
    """discover 收尾必须留下 warn 阈值的巡检结论；门禁失败不改变运行状态。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.reports = self.root / "reports"
        self.dao, self.reg, self.sched = build_stack(
            self.root / "lead.db", report_root=self.reports, log_root=self.root / "logs")
        registered = self.reg.call("schedule.register", {
            "task_type": "discover", "scope": {"strategy": "A"},
            "cron_expr": "0 9 * * *", "user_confirmed": True})
        self.assertTrue(registered.ok, registered.error)

    def test_discover_attaches_health_and_keeps_status(self):
        at = datetime(2026, 12, 28, 9, 0)
        ticked = self.sched.tick(at)
        run = ticked.data["runs"][0]
        self.assertEqual(run["status"], "ok", "巡检不改运行状态")
        detail = run["detail"]
        self.assertIn("health", detail, "discover 收尾必须留下巡检结论")

        result = detail["health"]
        self.assertEqual(result["fail_on"], "warn")
        self.assertIn(result["gate"], ("pass", "fail"))
        self.assertIn("summary", result)
        self.assertEqual(result["summary"]["total"], 18)

        report_path = Path(result["report"])
        self.assertTrue(report_path.is_file(), "巡检报告必须落盘")
        self.assertIn("reports", str(report_path).replace("\\", "/"))
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(report["task"], "discover")
        self.assertEqual(report["run_id"], run["run_id"])
        self.assertEqual(report["fail_on"], "warn")
        self.assertEqual(len(report["checks"]), 18)

    def test_gate_matches_cli_semantics(self):
        at = datetime(2026, 12, 28, 9, 0)
        ticked = self.sched.tick(at)
        result = ticked.data["runs"][0]["detail"]["health"]
        checks = health.run_checks(self.dao, report_root=self.reports, now=at)
        expected = "fail" if health.gate_failed(checks, "warn") else "pass"
        self.assertEqual(result["gate"], expected)
        failing = sorted(c.code for c in checks if c.level in ("error", "warn"))
        self.assertEqual(sorted(item["code"] for item in result["failing"]), failing)

    def test_warn_level_issue_fails_gate_but_not_run(self):
        with self.dao.connect() as conn:
            cur = conn.execute(
                "INSERT INTO lead_creators (platform, creator_id, nickname, homepage_url,"
                " strategy, qualified, evidence, stage)"
                " VALUES ('fake','c9','旧线索','https://fake.example.com/u/9','A',1,'证据','new')")
            conn.execute(
                "INSERT INTO contact_drafts (draft_id, lead_id, content, content_hash, basis,"
                " evidence_hash, prompt_version, review_state, created_by, created_at)"
                " VALUES ('draft-stale', ?, '您好', 'h', '[]', 'eh', 'draft-v1', 'pending',"
                " 'test', '2026-12-01 00:00:00')", (cur.lastrowid,))

        ticked = self.sched.tick(datetime(2026, 12, 28, 9, 0))
        run = ticked.data["runs"][0]
        result = run["detail"]["health"]
        self.assertEqual(result["gate"], "fail", "warn 级问题在 discover 收尾就应判失败")
        self.assertEqual(run["status"], "ok")
        self.assertIn("stale-drafts", [item["code"] for item in result["failing"]])

    def test_health_crash_does_not_break_run(self):
        from unittest import mock
        with mock.patch("src.scheduler.health.run_checks", side_effect=RuntimeError("boom")):
            ticked = self.sched.tick(datetime(2026, 12, 28, 9, 0))
        run = ticked.data["runs"][0]
        self.assertEqual(run["status"], "ok")
        self.assertEqual(run["detail"]["health"]["gate"], "error")
        self.assertIn("boom", run["detail"]["health"]["message"])

    # ---- 回灌待办 ------------------------------------------------------
    def seed_stale_draft(self):
        with self.dao.connect() as conn:
            cur = conn.execute(
                "INSERT INTO lead_creators (platform, creator_id, nickname, homepage_url,"
                " strategy, qualified, evidence, stage)"
                " VALUES ('fake','c9','旧线索','https://fake.example.com/u/9','A',0,'证据','new')")
            conn.execute(
                "INSERT INTO contact_drafts (draft_id, lead_id, content, content_hash, basis,"
                " evidence_hash, prompt_version, review_state, created_by, created_at)"
                " VALUES ('draft-stale', ?, '您好', 'h', '[]', 'eh', 'draft-v1', 'pending',"
                " 'test', '2026-12-01 00:00:00')", (cur.lastrowid,))

    def test_failing_items_become_notifications(self):
        self.seed_stale_draft()
        detail = self.sched.tick(datetime(2026, 12, 28, 9, 0)).data["runs"][0]["detail"]
        note = detail["health"]["notifications"]
        self.assertGreaterEqual(note["opened"], 1)
        self.assertTrue(Path(note["file"]).is_file())
        self.assertTrue(Path(note["digest"]).is_file())

        inbox = json.loads(Path(note["file"]).read_text(encoding="utf-8"))
        refs = [item["ref"] for item in inbox["items"]]
        self.assertIn("stale-drafts", refs, "warn 级命中必须回灌成待办")
        self.assertEqual(note["open"], len(refs))

        digest = Path(note["digest"]).read_text(encoding="utf-8")
        self.assertIn("stale-drafts", json.dumps(inbox, ensure_ascii=False) + digest)
        self.assertIn("待审草稿积压", digest)
        self.assertNotIn("旧线索", json.dumps(inbox, ensure_ascii=False) + digest,
                         "通知不得复制线索原文")

        # 下一轮：不重复开单，只累加
        again = self.sched.tick(datetime(2026, 12, 29, 9, 0)).data["runs"][0]["detail"]["health"]
        self.assertEqual(again["notifications"]["opened"], 0)
        items = json.loads(Path(again["notifications"]["file"]).read_text(encoding="utf-8"))["items"]
        self.assertEqual(len([i for i in items if i["ref"] == "stale-drafts"]), 1)

    def test_notifications_resolve_after_fix(self):
        self.seed_stale_draft()
        self.sched.tick(datetime(2026, 12, 28, 9, 0))
        with self.dao.connect() as conn:
            conn.execute("DELETE FROM contact_drafts WHERE draft_id = 'draft-stale'")
        note = self.sched.tick(datetime(2026, 12, 29, 9, 0)).data["runs"][0]["detail"]["health"]["notifications"]
        self.assertEqual(note["resolved"], 1)
        inbox = json.loads(Path(note["file"]).read_text(encoding="utf-8"))
        self.assertEqual([i["ref"] for i in inbox["items"]], [])
        self.assertIn("已恢复", Path(note["digest"]).read_text(encoding="utf-8"))

    # ---- 独立出口 ------------------------------------------------------
    def test_delivery_disabled_by_default(self):
        detail = self.sched.tick(datetime(2026, 12, 28, 9, 0)).data["runs"][0]["detail"]
        self.assertEqual(detail["health"]["delivery"]["status"], "disabled")
        self.assertFalse((self.root / "logs" / "notifications" / "outbox.jsonl").exists(),
                         "未配置 NOTIFY_CHANNEL 时不允许产生投递记录")

    def test_delivery_dry_run_via_env(self):
        self.seed_stale_draft()
        with mock.patch.dict(os.environ, {"NOTIFY_CHANNEL": "dry-run"}):
            detail = self.sched.tick(datetime(2026, 12, 28, 9, 0)).data["runs"][0]["detail"]
        delivery = detail["health"]["delivery"]
        self.assertEqual(delivery["status"], "dry-run")
        outbox = self.root / "logs" / "notifications" / "outbox.jsonl"
        self.assertTrue(outbox.is_file())
        row = json.loads(outbox.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(row["status"], "dry-run")
        self.assertEqual(row["open"], delivery["open"])
        self.assertNotIn("旧线索", outbox.read_text(encoding="utf-8"))

    def test_failed_delivery_is_queued_and_retried_next_tick(self):
        self.seed_stale_draft()
        env = {"NOTIFY_CHANNEL": "webhook",
               "NOTIFY_WEBHOOK_URL": "https://h.example.com/x",
               "NOTIFY_RETRIES": "0"}
        with mock.patch.dict(os.environ, env), \
                mock.patch("urllib.request.urlopen", side_effect=OSError("down")):
            first = self.sched.tick(datetime(2026, 12, 28, 9, 0)).data["runs"][0]["detail"]["health"]["delivery"]
        self.assertEqual(first["status"], "failed")
        self.assertEqual(first["queue"], 1)
        queue_path = self.root / "logs" / "notifications" / "queue.json"
        self.assertTrue(queue_path.is_file())

        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.__exit__.return_value = False
        response.status = 200
        response.read.return_value = b'{"code":0}'
        with mock.patch.dict(os.environ, env), \
                mock.patch("urllib.request.urlopen", return_value=response):
            second = self.sched.tick(datetime(2026, 12, 29, 9, 0)).data["runs"][0]["detail"]["health"]["delivery"]
        self.assertEqual(second["flushed"], 1)
        self.assertEqual(json.loads(queue_path.read_text(encoding="utf-8")), [])


class NotificationInboxTest(unittest.TestCase):
    """收件箱本身：幂等、累加、恢复、损坏容错。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.logs = Path(self.tmp.name) / "logs"
        self.failing = [{"code": "stale-drafts", "level": "warn", "count": 2,
                         "title": "待审草稿积压", "why": "pending 超过 3 天"}]

    def test_open_then_update_then_resolve(self):
        first = notifications.sync(self.logs, self.failing, at=datetime(2026, 12, 28, 9, 0),
                                   run_id=1, report="r1.json")
        self.assertEqual((first["opened"], first["updated"], first["resolved"], first["open"]),
                         (1, 0, 0, 1))
        item = notifications.load_open(self.logs)["items"][0]
        self.assertEqual(item["first_seen_at"], "2026-12-28 09:00:00")

        second = notifications.sync(self.logs, self.failing, at=datetime(2026, 12, 28, 10, 0),
                                    run_id=2, report="r2.json")
        self.assertEqual((second["opened"], second["updated"]), (0, 1))
        items = notifications.load_open(self.logs)["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["first_seen_at"], "2026-12-28 09:00:00")
        self.assertEqual(items[0]["last_seen_at"], "2026-12-28 10:00:00")

        third = notifications.sync(self.logs, [], at=datetime(2026, 12, 28, 11, 0),
                                   run_id=3, report="r3.json")
        self.assertEqual(third["resolved"], 1)
        self.assertEqual(notifications.load_open(self.logs)["items"], [])
        digest = Path(third["digest"]).read_text(encoding="utf-8")
        self.assertIn("已恢复", digest)

    def test_error_before_warn_and_caps(self):
        result = notifications.sync(self.logs, [
            {"code": "b-warn", "level": "warn", "count": 1},
            {"code": "a-error", "level": "error", "count": 3},
        ], at=datetime(2026, 12, 28, 9, 0), run_id=1, report="r.json")
        self.assertEqual(result["open"], 2)
        items = notifications.load_open(self.logs)["items"]
        self.assertEqual([i["ref"] for i in items], ["a-error", "b-warn"], "error 排在前")

    def test_corrupt_inbox_is_tolerated(self):
        directory = notifications.notif_dir(self.logs)
        directory.mkdir(parents=True)
        (directory / notifications.OPEN_FILE).write_text("{not json", encoding="utf-8")
        self.assertEqual(notifications.load_open(self.logs)["items"], [])
        result = notifications.sync(self.logs, self.failing, at=datetime(2026, 12, 28, 9, 0),
                                    run_id=9, report="r.json")
        self.assertEqual(result["open"], 1)
        json.loads((directory / notifications.OPEN_FILE).read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
