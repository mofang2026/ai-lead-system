"""第 2 步验收：周报指标（评分中位数 / A 档转化率 / 回复率 / 平均首次联络时长）、
趋势阈值巡检（连续两轮 unscored、积压超期）、通知摘要带周报路径。

口径约定（与 README 第 2 步一致）：
- 周 = ISO 周（周一 ~ 周日），周标识 `YYYY-Www`；
- 样本为 0 的指标一律 `None` → 报告显示「无样本」，不以 0 代替；
- 只聚合本地事实：不推断因果、不查平台、不写昵称/邮箱/正文等 PII。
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

from src import guard, health, metrics, notify
from src.adapters.fake import FakeReadAdapter
from src.dao import DAO
from src.main import build_stack, main
from src.registry import build_registry


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / "metrics.db"
        self.reports = self.root / "reports"
        self.reports.mkdir()
        self.dao = DAO(self.db)
        self.dao.init_db()
        self._seq = 0

    # ---- 最小夹具（原始 SQL，只构造聚合所需列）------------------------
    def add_lead(self, *, created_at="2026-12-28 10:00:00", qualified=1,
                 score=None, grade="D", scored_at=None, stage="new", nickname=None,
                 first_seen_at=None):
        self._seq += 1
        nickname = nickname or f"线索{self._seq}"
        with self.dao.connect() as conn:
            cur = conn.execute(
                "INSERT INTO lead_creators (platform, creator_id, nickname, homepage_url,"
                " strategy, qualified, evidence, stage, score, grade, scored_at,"
                " first_seen_at, created_at)"
                " VALUES ('fake', ?, ?, 'https://fake.example.com/u/x', 'A', ?, '证据', ?, ?, ?, ?, ?, ?)",
                (f"c{self._seq}", nickname, qualified, stage, score if score is not None else 0,
                 grade, scored_at, first_seen_at or created_at, created_at))
            return cur.lastrowid

    def add_draft(self, draft_id, lead_id, *, created_at="2026-12-28 11:00:00"):
        with self.dao.connect() as conn:
            conn.execute(
                "INSERT INTO contact_drafts (draft_id, lead_id, content, content_hash, basis,"
                " evidence_hash, prompt_version, review_state, created_by, created_at)"
                " VALUES (?, ?, '您好，想介绍我们的方案。', 'h', '[\"证据\"]', 'eh',"
                " 'draft-v1', 'approved', 'test', ?)", (draft_id, lead_id, created_at))

    def add_request(self, request_id, *, state="authorized", draft_id=None,
                    created_at="2026-12-28 12:00:00", authorized_at="2026-12-28 14:00:00",
                    submitted_at="2026-12-28 14:05:00", updated_at=None):
        with self.dao.connect() as conn:
            conn.execute(
                "INSERT INTO contact_requests (request_id, platform, account_id, target_id,"
                " target_type, channel, content_hash, content, state, draft_id,"
                " created_at, authorized_at, submitted_at, updated_at)"
                " VALUES (?, 'fake', 'me@example.com', ?, 'creator', 'dm', 'h', '正文', ?, ?,"
                " ?, ?, ?, ?)",
                (request_id, f"t-{request_id}", state, draft_id, created_at,
                 authorized_at, submitted_at, updated_at or created_at))

    def add_reply(self, reply_id, *, request_id=None, match_status="matched",
                  intent="positive", received_at="2026-12-29 10:00:00"):
        with self.dao.connect() as conn:
            conn.execute(
                "INSERT INTO inbound_replies (reply_id, platform, channel, external_id,"
                " request_id, target_id, match_status, body, body_hash, intent, received_at)"
                " VALUES (?, 'fake', 'dm', ?, ?, 't-1', ?, '回复正文', 'h2', ?, ?)",
                (reply_id, f"ext-{reply_id}", request_id, match_status, intent, received_at))

    def add_conversion(self, conversion_id, lead_id, *, outcome="won", amount=None,
                       occurred_at="2026-12-30 10:00:00", grade_at_record="A",
                       request_id=None):
        with self.dao.connect() as conn:
            conn.execute(
                "INSERT INTO conversions (conversion_id, lead_id, request_id, outcome, amount,"
                " operator, occurred_at, grade_at_record)"
                " VALUES (?, ?, ?, ?, ?, 'tester', ?, ?)",
                (conversion_id, lead_id, request_id, outcome, amount, occurred_at,
                 grade_at_record))

    def seed_full_week(self):
        """构造 2026-W53（2026-12-28 ~ 2027-01-03）的一周数据。"""
        lead_a = self.add_lead(created_at="2026-12-28 10:00:00", score=80, grade="A",
                               scored_at="2026-12-29 10:00:00")
        lead_b = self.add_lead(created_at="2026-12-29 00:00:00", score=60, grade="B",
                               scored_at="2026-12-30 10:00:00")
        lead_c = self.add_lead(created_at="2026-12-28 23:00:00")      # 合格但未评分
        lead_e = self.add_lead(created_at="2026-12-15 10:00:00", score=90, grade="A",
                               scored_at="2026-12-20 10:00:00")      # 上周评分（累计口径）
        self.add_draft("d1", lead_a)
        self.add_draft("d2", lead_b)
        self.add_request("r1", state="platform_ack", draft_id="d1",
                         created_at="2026-12-28 12:00:00",
                         authorized_at="2026-12-28 14:00:00",
                         submitted_at="2026-12-28 14:05:00")
        self.add_request("r2", state="business_response", draft_id="d2",
                         created_at="2026-12-29 08:00:00",
                         authorized_at="2026-12-29 09:00:00",
                         submitted_at="2026-12-29 09:10:00")
        self.add_request("r3", state="authorized", created_at="2026-12-29 20:00:00",
                         authorized_at="2026-12-29 21:00:00", submitted_at=None)
        self.add_reply("p1", request_id="r1")
        self.add_reply("p2", request_id=None, match_status="unmatched", intent="neutral",
                       received_at="2026-12-30 10:00:00")
        self.add_conversion("c1", lead_a, outcome="won", amount=12000.0,
                            occurred_at="2026-12-30 10:00:00", grade_at_record="A")
        self.add_conversion("c2", lead_b, outcome="lost", amount=None,
                            occurred_at="2026-12-31 10:00:00", grade_at_record="B")
        self.add_conversion("c3", lead_a, outcome="opportunity", amount=None,
                            occurred_at="2027-01-04 10:00:00", grade_at_record="A")  # 次周
        return {"lead_a": lead_a, "lead_b": lead_b, "lead_c": lead_c, "lead_e": lead_e}


class ParseWeekTest(unittest.TestCase):
    def test_iso_week_date_and_last(self):
        now = datetime(2027, 1, 6, 12, 0)   # 周三，属于 2027-W01
        self.assertEqual(metrics.parse_week("2027-W01", now=now),
                         (datetime(2027, 1, 4).date(), datetime(2027, 1, 10).date(), "2027-W01"))
        self.assertEqual(metrics.parse_week("2026-12-30", now=now)[2], "2026-W53")
        self.assertEqual(metrics.parse_week("last", now=now)[2], "2026-W53")
        self.assertEqual(metrics.parse_week(None, now=now)[2], "2027-W01")

    def test_invalid_week_raises_guard_error(self):
        for bad in ("2027-W99", "2027-W00", "2027/01/01", "下周"):
            with self.assertRaises(guard.GuardError, msg=bad):
                metrics.parse_week(bad)

    def test_write_weekly_invalid_returns_invalid_params(self):
        with tempfile.TemporaryDirectory() as tmp:
            dao = DAO(Path(tmp) / "x.db")
            dao.init_db()
            result = metrics.write_weekly(dao, week="2027-W99", root=tmp)
        self.assertFalse(result.ok)
        self.assertEqual(result.error["code"], "INVALID_PARAMS")


class SnapshotMathTest(_Base):
    def test_median_odd_even_and_empty(self):
        self.assertEqual(metrics._median([80]), 80.0)
        self.assertEqual(metrics._median([60, 80]), 70.0)
        self.assertEqual(metrics._median([60, 70, 90]), 70.0)
        self.assertIsNone(metrics._median([]))

    def test_empty_db_rates_are_none_not_zero(self):
        raw = self.dao.weekly_snapshot("2026-12-28", "2027-01-03")
        snap = metrics.build_snapshot(raw, start_day="2026-12-28", end_day="2027-01-03")
        self.assertIsNone(snap["leads"]["score_median_week"])
        self.assertIsNone(snap["replies"]["rate"]["rate"])
        self.assertEqual(snap["replies"]["rate"]["numerator"], 0)
        self.assertEqual(snap["replies"]["rate"]["denominator"], 0)
        self.assertIsNone(snap["conversions"]["a_grade"]["rate"])
        self.assertIsNone(snap["conversions"]["current_a"]["rate"])
        self.assertIsNone(snap["contacts"]["first_contact"]["avg_hours"])
        self.assertEqual(snap["contacts"]["first_contact"]["samples"], 0)
        self.assertEqual(snap["leads"]["grade_counts"], {"A": 0, "B": 0, "C": 0, "D": 0})
        self.assertEqual(snap["replies"]["by_match"], {"matched": 0, "unmatched": 0, "ambiguous": 0})

    def test_full_week_metrics(self):
        self.seed_full_week()
        raw = self.dao.weekly_snapshot("2026-12-28", "2027-01-03")
        snap = metrics.build_snapshot(raw, start_day="2026-12-28", end_day="2027-01-03")

        leads = snap["leads"]
        self.assertEqual(leads["new"], 3, "上周线索不计入本周新增")
        self.assertEqual(leads["qualified_new"], 3)
        self.assertEqual(leads["scored_in_week"], 2)
        self.assertEqual(leads["score_median_week"], 70.0)
        self.assertEqual(leads["scored_cumulative"], 3)
        self.assertEqual(leads["score_median_cumulative"], 80.0)
        self.assertEqual(leads["grade_counts"], {"A": 2, "B": 1, "C": 0, "D": 0})
        self.assertEqual(leads["unscored_qualified"], 1)

        contacts = snap["contacts"]
        self.assertEqual(contacts["created"], 3)
        self.assertEqual(contacts["authorized"], 3)
        self.assertEqual(contacts["submitted"], 2)
        self.assertEqual(contacts["by_state"],
                         {"authorized": 1, "platform_ack": 1, "business_response": 1})
        first = contacts["first_contact"]
        self.assertEqual(first["samples"], 2)
        self.assertEqual(first["avg_hours"], 6.5)   # (4h + 9h) / 2
        self.assertEqual(first["excluded_negative"], 0)

        replies = snap["replies"]
        self.assertEqual(replies["total"], 2)
        self.assertEqual(replies["by_match"], {"matched": 1, "unmatched": 1, "ambiguous": 0})
        self.assertEqual(replies["by_intent"]["positive"], 1)
        self.assertEqual(replies["by_intent"]["neutral"], 1)
        self.assertEqual(replies["rate"],
                         {"numerator": 1, "denominator": 2, "rate": 0.5})

        conv = snap["conversions"]
        self.assertEqual(conv["total"], 2, "次周登记的转化不计入本周")
        self.assertEqual(conv["by_outcome"], {"opportunity": 0, "won": 1, "lost": 1})
        self.assertEqual(conv["won_amount"], 12000.0)
        self.assertEqual(conv["won_amount_missing"], 0)
        self.assertEqual(conv["a_grade"], {"total": 1, "won": 1, "rate": 1.0})
        self.assertEqual(conv["current_a"], {"leads": 2, "won": 1, "rate": 0.5})

    def test_negative_first_contact_sample_excluded_and_counted(self):
        """授权早于线索入库属于先后矛盾：不计入平均，但单列计数，不悄悄吞掉。"""
        lead = self.add_lead(created_at="2026-12-30 10:00:00", score=80, grade="A",
                             scored_at="2026-12-30 11:00:00")
        self.add_draft("d1", lead)
        self.add_request("r1", draft_id="d1", created_at="2026-12-28 12:00:00",
                         authorized_at="2026-12-28 14:00:00",
                         submitted_at="2026-12-28 14:05:00")
        raw = self.dao.weekly_snapshot("2026-12-28", "2027-01-03")
        snap = metrics.build_snapshot(raw, start_day="2026-12-28", end_day="2027-01-03")
        first = snap["contacts"]["first_contact"]
        self.assertEqual(first["samples"], 0)
        self.assertIsNone(first["avg_hours"])
        self.assertEqual(first["excluded_negative"], 1)

    def test_first_contact_falls_back_to_conversion_lead_link(self):
        """请求没绑草稿时，用 conversion.request_id 反查 lead_id 计算首次联络。"""
        lead = self.add_lead(created_at="2026-12-28 10:00:00", score=80, grade="A",
                             scored_at="2026-12-28 11:00:00")
        self.add_request("r1", draft_id=None, created_at="2026-12-28 12:00:00",
                         authorized_at="2026-12-28 15:00:00",
                         submitted_at="2026-12-28 15:05:00")
        self.add_conversion("c1", lead, outcome="won", amount=100.0,
                            occurred_at="2026-12-29 10:00:00", request_id="r1")
        raw = self.dao.weekly_snapshot("2026-12-28", "2027-01-03")
        snap = metrics.build_snapshot(raw, start_day="2026-12-28", end_day="2027-01-03")
        first = snap["contacts"]["first_contact"]
        self.assertEqual(first["samples"], 1)
        self.assertEqual(first["avg_hours"], 5.0)


class WeeklyReportFileTest(_Base):
    def test_report_written_with_sections_and_no_pii(self):
        self.seed_full_week()
        result = metrics.write_weekly(self.dao, week="2026-W53", root=self.reports,
                                      now=datetime(2027, 1, 4, 10, 0))
        self.assertTrue(result.ok, result.to_json())
        data = result.data
        path = Path(data["md_path"])
        self.assertTrue(path.is_file())
        self.assertEqual(path.parent.name, "weekly")
        self.assertEqual(path.name, "2026-W53.md")
        self.assertFalse(data["partial"], "已结束的周不标部分周")
        md = path.read_text(encoding="utf-8")
        for title in ("一、线索与评分", "二、联络", "三、回复", "四、转化", "五、口径说明"):
            self.assertIn(title, md)
        self.assertIn("评分中位数：70", md)
        self.assertIn("回复率：1/2 = 50.0%", md)
        self.assertIn("A 档转化率（本周登记转化，grade_at_record=A）：成交 1/1 = 100.0%", md)
        self.assertIn("平均首次联络时长：6.5 小时（样本 2 条", md)
        self.assertIn("不推断因果", md)
        self.assertNotIn("部分周", md)
        for leaked in ("线索1", "fake.example.com", "想介绍我们的方案", "@example.com"):
            self.assertNotIn(leaked, md, "周报不得写入 PII")

    def test_partial_week_is_flagged(self):
        self.seed_full_week()
        result = metrics.write_weekly(self.dao, week=None, root=self.reports,
                                      now=datetime(2027, 1, 1, 12, 0))
        self.assertTrue(result.ok)
        self.assertEqual(result.data["week"], "2026-W53")
        self.assertTrue(result.data["partial"])
        md = Path(result.data["md_path"]).read_text(encoding="utf-8")
        self.assertIn("本周尚未结束", md)
        self.assertIn("部分周", md)

    def test_empty_db_renders_no_sample_not_zero_rate(self):
        result = metrics.write_weekly(self.dao, week="2026-W53", root=self.reports,
                                      now=datetime(2027, 1, 4, 10, 0))
        self.assertTrue(result.ok)
        md = Path(result.data["md_path"]).read_text(encoding="utf-8")
        self.assertIn("无样本", md)
        self.assertIn("0/0 = 无样本", md)
        self.assertNotIn("0.0%", md)

    def test_negative_sample_note_shown(self):
        lead = self.add_lead(created_at="2026-12-30 10:00:00", score=80, grade="A",
                             scored_at="2026-12-30 11:00:00")
        self.add_draft("d1", lead)
        self.add_request("r1", draft_id="d1")
        result = metrics.write_weekly(self.dao, week="2026-W53", root=self.reports,
                                      now=datetime(2027, 1, 4, 10, 0))
        md = Path(result.data["md_path"]).read_text(encoding="utf-8")
        self.assertIn("已排除、不计入平均", md)

    def test_regeneration_overwrites_same_file(self):
        self.seed_full_week()
        first = metrics.write_weekly(self.dao, week="2026-W53", root=self.reports,
                                     now=datetime(2027, 1, 4, 10, 0))
        second = metrics.write_weekly(self.dao, week="2026-W53", root=self.reports,
                                      now=datetime(2027, 1, 4, 10, 0))
        self.assertEqual(first.data["md_path"], second.data["md_path"])
        self.assertEqual(len(list((self.reports / "weekly").glob("*.md"))), 1)

    def test_latest_weekly_returns_none_when_absent(self):
        self.assertIsNone(metrics.latest_weekly(self.reports))
        (self.reports / "weekly").mkdir()
        (self.reports / "weekly" / "2026-W52.md").write_text("a", encoding="utf-8")
        (self.reports / "weekly" / "2026-W53.md").write_text("b", encoding="utf-8")
        self.assertEqual(Path(metrics.latest_weekly(self.reports)).name, "2026-W53.md")


class RegistryAndCliTest(_Base):
    def test_registry_has_41_tools_and_report_weekly_spec(self):
        reg = build_registry(self.dao, FakeReadAdapter(), report_root=self.reports)
        self.assertEqual(len(reg.names), 41)
        spec = reg.spec("report.weekly")
        self.assertIsNotNone(spec)
        self.assertTrue(spec.write)
        self.assertIn("week", spec.params)
        result = reg.call("report.weekly", {"week": "2026-W53"})
        self.assertTrue(result.ok, result.to_json())
        self.assertTrue(Path(result.data["md_path"]).is_file())

    def test_cli_weekly_json_and_human_output(self):
        self.seed_full_week()
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = main(["--db", str(self.db), "weekly", "--week", "2026-W53",
                         "--report-dir", str(self.reports), "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["data"]["week"], "2026-W53")

        buf = io.StringIO()
        with redirect_stdout(buf):
            code = main(["--db", str(self.db), "weekly", "--week", "2026-W53",
                         "--report-dir", str(self.reports)])
        self.assertEqual(code, 0)
        out = buf.getvalue()
        self.assertIn("周报 2026-W53（2026-12-28 ~ 2027-01-03）", out)
        self.assertIn("文件：", out)
        self.assertIn("回复率：1/2 = 50.0%", out)

    def test_cli_weekly_bad_week_returns_1(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = main(["--db", str(self.db), "weekly", "--week", "2027-W99",
                         "--report-dir", str(self.reports), "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(buf.getvalue())["error"]["code"], "INVALID_PARAMS")


class NotifyWeeklyTest(_Base):
    def test_compose_includes_weekly_path_only_when_present(self):
        subject, text = notify.compose({"items": []}, at=datetime(2027, 1, 4, 9, 0))
        self.assertNotIn("周报：", text)
        subject, text = notify.compose(
            {"items": [], "weekly": "reports/weekly/2026-W53.md"},
            at=datetime(2027, 1, 4, 9, 0))
        self.assertIn("周报：reports/weekly/2026-W53.md", text)

    def test_notify_cli_summary_carries_latest_weekly(self):
        logs = self.root / "logs"
        weekly = self.reports / "weekly"
        weekly.mkdir(parents=True)
        target = weekly / "2026-W53.md"
        target.write_text("# 周报", encoding="utf-8")
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = main(["--db", str(self.db), "notify", "--channel", "dry-run",
                         "--log-root", str(logs), "--reports-dir", str(self.reports),
                         "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertIn(f"周报：{target}", payload["text"])
        self.assertEqual(payload["entry"]["status"], "dry-run")

    def test_scheduler_payload_carries_weekly_path(self):
        reports = self.root / "sched-reports"
        (reports / "weekly").mkdir(parents=True)
        target = reports / "weekly" / "2026-W52.md"
        target.write_text("# 周报", encoding="utf-8")
        dao, reg, sched = build_stack(self.root / "s.db", report_root=reports,
                                      log_root=self.root / "logs")
        reg.call("schedule.register", {"task_type": "discover", "scope": {"strategy": "A"},
                                       "user_confirmed": True})
        ticked = sched.tick(datetime(2026, 12, 28, 9, 0))
        detail = ticked.data["runs"][0]["detail"]["health"]
        self.assertEqual(detail["weekly"], str(target))

    def test_scheduler_dry_run_digest_mentions_weekly(self):
        reports = self.root / "sched-reports"
        (reports / "weekly").mkdir(parents=True)
        target = reports / "weekly" / "2026-W52.md"
        target.write_text("# 周报", encoding="utf-8")
        dao, reg, sched = build_stack(self.root / "s2.db", report_root=reports,
                                      log_root=self.root / "logs")
        with dao.connect() as conn:
            conn.execute(
                "INSERT INTO lead_creators (platform, creator_id, nickname, homepage_url,"
                " strategy, qualified, evidence, stage)"
                " VALUES ('fake', 'c1', '未评分线索', 'https://fake.example.com/u/1', 'A', 1,"
                " '证据', 'new')")
        reg.call("schedule.register", {"task_type": "discover", "scope": {"strategy": "A"},
                                       "user_confirmed": True})
        with mock.patch.dict(os.environ, {"NOTIFY_CHANNEL": "dry-run",
                                          "NOTIFY_COOLDOWN_HOURS": "0"}), \
                mock.patch("src.notify.dispatch", wraps=notify.dispatch) as spy:
            ticked = sched.tick(datetime(2026, 12, 28, 9, 0))
        detail = ticked.data["runs"][0]["detail"]["health"]
        self.assertEqual(detail["weekly"], str(target))
        self.assertTrue(spy.called, "配置 dry-run 后应触发一次投递")
        sent_text = spy.call_args.args[2]
        self.assertIn(f"周报：{target}", sent_text)


class HealthTrendTest(_Base):
    def write_report(self, name, *, scheduled_at, codes):
        directory = self.reports / "health"
        directory.mkdir(parents=True, exist_ok=True)
        payload = {"task": "discover", "scheduled_at": scheduled_at, "run_id": 1,
                   "failing": [{"code": c, "level": "warn", "count": 2} for c in codes]}
        (directory / name).write_text(json.dumps(payload), encoding="utf-8")

    def level_of(self, code, **kwargs):
        checks = {c.code: c for c in health.run_checks(self.dao, report_root=self.reports,
                                                      **kwargs)}
        return checks[code].level, checks[code]

    def test_total_is_18_with_unique_codes(self):
        checks = health.run_checks(self.dao, report_root=self.reports)
        self.assertEqual(len(checks), 18)
        self.assertEqual(len({c.code for c in checks}), 18)
        codes = [c.code for c in checks]
        self.assertIn("trend-unscored", codes)
        self.assertIn("backlog-overdue", codes)

    def test_single_round_unscored_is_not_escalated(self):
        self.add_lead()      # qualified=1 且未评分 → unscored 已 warn
        self.write_report("discover-20261228-090000-run1.json",
                          scheduled_at="2026-12-28 09:00:00", codes=["unscored"])
        level, checks = self.level_of("trend-unscored")
        self.assertEqual(level, "ok", "只有一轮历史，不构成连续趋势")
        unscored_level = {c.code: c for c in health.run_checks(
            self.dao, report_root=self.reports)}["unscored"].level
        self.assertEqual(unscored_level, "warn")

    def test_two_consecutive_rounds_escalate_to_error(self):
        self.add_lead()
        self.write_report("discover-20261228-090000-run1.json",
                          scheduled_at="2026-12-28 09:00:00", codes=["unscored"])
        self.write_report("discover-20261229-090000-run2.json",
                          scheduled_at="2026-12-29 09:00:00", codes=["unscored", "stale-report"])
        level, check = self.level_of("trend-unscored")
        self.assertEqual(level, "error")
        self.assertEqual(len(check.items), 2)
        self.assertIn("unscored 2 条", check.items[0].detail)
        # 连续两轮只在最近两轮判断：再加一轮没命中，就恢复 ok
        self.write_report("discover-20261230-090000-run3.json",
                          scheduled_at="2026-12-30 09:00:00", codes=["stale-report"])
        self.assertEqual(self.level_of("trend-unscored")[0], "ok")

    def test_corrupt_health_reports_are_ignored(self):
        directory = self.reports / "health"
        directory.mkdir(parents=True)
        (directory / "discover-20261228-090000-run1.json").write_text("{bad", encoding="utf-8")
        (directory / "discover-20261229-090000-run2.json").write_text("[]", encoding="utf-8")
        self.assertEqual(self.level_of("trend-unscored")[0], "ok")

    def test_backlog_overdue_flags_unknown_todo_and_idle_hot_lead(self):
        now = datetime(2027, 1, 10, 9, 0)
        old = (now - timedelta(days=8)).strftime("%Y-%m-%d %H:%M:%S")
        self.add_request("r-unknown", state="unknown", created_at=old,
                         authorized_at=old, submitted_at=old, updated_at=old)
        self.add_lead(created_at=old, score=85, grade="A", scored_at=old, stage="scored")
        with self.dao.connect() as conn:
            conn.execute(
                "INSERT INTO todos (follow_up_id, target_id, due_at, reason, state, run_id)"
                " VALUES (9001, 'lead-1', ?, '客户说再联系', 'pending', 1)",
                ((now - timedelta(days=9)).strftime("%Y-%m-%d %H:%M"),))
        level, check = self.level_of("backlog-overdue", now=now)
        self.assertEqual(level, "warn")
        details = " | ".join(item.detail for item in check.items)
        self.assertIn("unknown 8 天未核对", details)
        self.assertIn("到期已超 9 天未结", details)
        self.assertIn("A 档 scored 后 8 天仍停在 stage=scored", details)

    def test_backlog_overdue_ok_when_within_grace(self):
        now = datetime(2027, 1, 10, 9, 0)
        recent = (now - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
        self.add_request("r-unknown", state="unknown", created_at=recent,
                         authorized_at=recent, submitted_at=recent, updated_at=recent)
        self.add_lead(created_at=recent, score=85, grade="A", scored_at=recent, stage="scored")
        level, check = self.level_of("backlog-overdue", now=now)
        self.assertEqual(level, "ok")
        self.assertEqual(check.items, [])


if __name__ == "__main__":
    unittest.main()
