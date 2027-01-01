"""W6 验收：回复检测（真实回执驱动）、advance 收口、成交反查与回流校准。

全离线：收件箱用 FakeInboxAdapter / 本地 JSON 快照，不联网、不调模型、
不写工程内运行态数据库；外部数据写入一律走注册表 → 工作流 → DAO → guard。
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from src import conversion, errors, guard, replies
from src.adapters.fake import FakeReadAdapter
from src.dao import DAO, CONVERSION_COLUMNS, REPLY_COLUMNS
from src.main import build_stack
from src.replies import FakeInboxAdapter, FileInboxAdapter
from src.workflows.reply_conversion import ConversionWorkflow, ReplyWorkflow

ROOT = Path(__file__).resolve().parent.parent
EVIDENCE = "我们想找品牌设计团队，需要报价，预算充足，本周尽快，中小企业获客投放独立站"
CONTENT = "您好，看到您在找品牌设计团队，想了解是否方便进一步沟通。"
REPLY_BODY = "有兴趣，可以聊聊合作方案，方便发个报价吗？"
TARGET = "ops@example.com"


def clean_env(**extra: str) -> dict[str, str]:
    env = dict(os.environ)
    for key in ("LEAD_JUDGE", "READ_ADAPTER", "RSS_FILE", "RSS_FEEDS", "LEAD_DB_PATH",
                "LEAD_LLM_MODEL", "LEAD_LLM_ENDPOINT", "LEAD_LLM_TIMEOUT",
                "INBOX_ADAPTER", "INBOX_FILE"):
        env.pop(key, None)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.update(extra)
    return env


def run_cli(*args: str, timeout: int = 60):
    return subprocess.run(
        [sys.executable, "-m", "src.main", *args], cwd=ROOT,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, env=clean_env(),
    )


def reply_item(**overrides) -> dict:
    base = {
        "external_id": "msg-1", "platform": "fake", "account_id": "me@example.com",
        "channel": "email", "target_id": TARGET, "body": REPLY_BODY,
        "received_at": "2026-12-29 10:00:00",
    }
    base.update(overrides)
    return base


class W6Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "w6.db"
        self.reports = self.root / "reports"
        self.logs = self.root / "logs"
        self.inbox = FakeInboxAdapter()
        self.dao, self.reg, _ = build_stack(
            self.db_path, report_root=self.reports, log_root=self.logs,
            read_adapter=FakeReadAdapter(), inbox_adapter=self.inbox,
            platform_adapter="fake", platform_outcome="accepted")

    def tearDown(self):
        self.tmp.cleanup()

    def _lead(self, creator_id: str = TARGET, *, platform: str = "fake",
              qualified: int = 1) -> int:
        r = self.dao.record_creator(
            platform=platform, creator_id=creator_id,
            homepage_url=f"https://fake.example.com/u/{creator_id}", strategy="A",
            nickname="测试线索", qualified=qualified, evidence=EVIDENCE,
            source_url="https://fake.example.com/p/7001", source_id="p-7001")
        self.assertTrue(r.ok, r.to_json())
        return r.data["id"]

    def _request(self, *, platform: str = "fake", channel: str = "email",
                 target_id: str = TARGET, content: str = CONTENT) -> str:
        pv = self.reg.call("contact.preview", {
            "platform": platform, "account_id": "me@example.com",
            "target_id": target_id, "channel": channel, "content": content,
            "target_type": "email" if channel == "email" else "creator",
            "authorized": True,
        })
        self.assertTrue(pv.ok, pv.to_json())
        cf = self.reg.call("contact.confirm", {
            "request_id": pv.data["request_id"],
            "content_hash": pv.data["content_hash"]})
        self.assertTrue(cf.ok, cf.to_json())
        self.assertEqual(cf.data["state"], "platform_ack")
        return pv.data["request_id"]

    def _responded(self):
        """建立 lead + 请求 + 匹配回复，停在 business_response / responded。"""
        lead_id = self._lead()
        request_id = self._request()
        self.inbox.replies.append(reply_item())
        polled = self.reg.call("reply.poll", {"operator": "tester"})
        self.assertTrue(polled.ok, polled.to_json())
        self.assertEqual(polled.data["advanced"], 1)
        return lead_id, request_id


class TestMigrationAndDomain(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_user_version_and_w6_objects(self):
        dao = DAO(self.root / "m.db")
        dao.init_db()
        dao.init_db()  # 幂等
        with dao.connect() as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 10)
            names = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table','view')")}
            for name in ("inbound_replies", "contact_events", "conversions",
                         "v_conversion_trace"):
                self.assertIn(name, names)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(inbound_replies)")}
            self.assertTrue(set(REPLY_COLUMNS) <= cols)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(conversions)")}
            self.assertTrue(set(CONVERSION_COLUMNS) <= cols)
            self.assertIn("grade_at_record", cols)

    def test_upgrade_from_v6_keeps_existing_rows(self):
        path = self.root / "v6.db"
        conn = sqlite3.connect(path)
        files = sorted((ROOT / "sql").glob("[0-9][0-9][0-9]_*.sql"))
        for index, sql_file in enumerate(files, 1):
            if index > 6:
                break
            conn.executescript(sql_file.read_text(encoding="utf-8"))
        conn.execute("PRAGMA user_version = 6")
        conn.execute(
            "INSERT INTO lead_creators (platform, creator_id, homepage_url, strategy, "
            "qualified, evidence) VALUES ('fake', 'u-old', "
            "'https://fake.example.com/u/old', 'A', 1, '旧线索')")
        conn.commit()
        conn.close()
        dao = DAO(path)
        dao.init_db()
        with dao.connect() as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 10)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM lead_creators").fetchone()[0], 1)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM inbound_replies").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM conversions").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM contact_events").fetchone()[0], 0)

    def test_classify_intent_is_deterministic(self):
        cases = {
            "有兴趣，可以聊聊合作方案": "positive",
            "暂时不需要，谢谢": "negative",
            "请退订，不要再发": "unsubscribe",
            "自动回复：我休假中，下周回": "auto_reply",
            "收到，我看一下": "neutral",
            "": "unknown",
        }
        for body, expected in cases.items():
            self.assertEqual(replies.classify_intent(body), expected, body)

    def test_stable_reply_id(self):
        a = replies.stable_reply_id(platform="fake", account_id="me@example.com",
                                    channel="email", external_id="msg-1")
        b = replies.stable_reply_id(platform="fake", account_id="me@example.com",
                                    channel="email", external_id="msg-1")
        c = replies.stable_reply_id(platform="fake", account_id="me@example.com",
                                    channel="email", external_id="msg-2")
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)
        self.assertTrue(a.startswith("rpl-"))

    def test_normalize_reply_rejects_missing_fields(self):
        good = replies.normalize_reply(reply_item())
        self.assertEqual(good["intent"], "positive")
        self.assertEqual(good["body_hash"], replies.sha256_text(REPLY_BODY))
        for key in ("external_id", "platform", "target_id", "body"):
            bad = reply_item()
            bad.pop(key)
            with self.assertRaises(guard.GuardError, msg=key) as ctx:
                replies.normalize_reply(bad)
            self.assertEqual(ctx.exception.code, errors.INVALID_PARAMS)
        with self.assertRaises(guard.GuardError):
            replies.normalize_reply(reply_item(channel="sms"))
        with self.assertRaises(guard.GuardError):
            replies.normalize_reply(reply_item(body="x" * (replies.MAX_BODY_CHARS + 1)))

    def test_stage_and_conversion_rules(self):
        self.assertTrue(conversion.can_advance_stage("contacted", "responded"))
        self.assertTrue(conversion.can_advance_stage("responded", "won"))
        self.assertTrue(conversion.can_advance_stage("responded", "responded"))
        self.assertFalse(conversion.can_advance_stage("won", "lost"))
        self.assertFalse(conversion.can_advance_stage("responded", "contacted"))
        self.assertEqual(conversion.OUTCOME_STAGE["won"], "won")

    def test_calibration_buckets_and_candidate_labels(self):
        trace = [
            {"conversion_id": "c1", "lead_id": 1, "platform": "fake", "creator_id": "u1",
             "strategy": "A", "evidence": "原文1", "outcome": "won",
             "grade_at_record": "A", "score_at_record": 85, "reply_intent": "positive"},
            {"conversion_id": "c2", "lead_id": 2, "platform": "fake", "creator_id": "u2",
             "strategy": "A", "evidence": "原文2", "outcome": "lost",
             "grade_at_record": "B", "score_at_record": 65, "reply_intent": "negative"},
            {"conversion_id": "c3", "lead_id": 3, "platform": "rss", "creator_id": "u3",
             "strategy": "B", "evidence": "原文3", "outcome": "lost",
             "grade_at_record": "C", "score_at_record": 45, "reply_intent": "neutral"},
            {"conversion_id": "c4", "lead_id": 4, "platform": "rss", "creator_id": "u4",
             "strategy": "B", "evidence": "原文4", "outcome": "opportunity",
             "grade_at_record": "A", "score_at_record": 82, "reply_intent": "positive"},
        ]
        summary = conversion.calibration(trace)
        self.assertEqual(summary["total"]["n"], 4)
        self.assertEqual(summary["total"]["won"], 1)
        self.assertEqual(summary["total"]["lost"], 2)
        self.assertEqual(summary["total"]["opportunity"], 1)
        self.assertEqual(summary["total"]["win_rate"], 0.25)
        self.assertEqual(summary["total"]["close_rate"], round(1 / 3, 4))
        self.assertEqual(summary["by_grade"]["A"]["n"], 2)
        self.assertEqual(summary["by_grade"]["A"]["won"], 1)
        self.assertEqual(summary["by_platform"]["rss"]["n"], 2)
        samples = conversion.candidate_samples(trace)
        self.assertEqual([s["conversion_id"] for s in samples], ["c1", "c2", "c3"])
        self.assertEqual(samples[0]["label_suggestion"], "positive")
        self.assertEqual(samples[1]["label_suggestion"], "negative_candidate")
        self.assertEqual(samples[2]["label_suggestion"], "review_required")
        self.assertTrue(all(s["requires_review"] for s in samples))
        md = conversion.render_markdown(summary, samples, "2026-12-29 21:00:00")
        self.assertIn("不自动修改 score-v1", md)
        self.assertIn("需人工复核", md)

    def test_guard_advance_and_conversion_assertions(self):
        with self.assertRaises(guard.GuardError) as ctx:
            guard.assert_contact_advance("platform_ack", "business_response")
        self.assertEqual(ctx.exception.code, errors.REPLY_EVIDENCE_REQUIRED)
        with self.assertRaises(guard.GuardError) as ctx:
            guard.assert_contact_advance("business_response", "user_confirmed",
                                         operator="alice", user_confirmed=False)
        self.assertEqual(ctx.exception.code, errors.AUTH_MISSING)
        with self.assertRaises(guard.GuardError) as ctx:
            guard.assert_contact_advance("platform_ack", "user_confirmed",
                                         operator="alice", user_confirmed=True)
        self.assertEqual(ctx.exception.code, errors.INVALID_PARAMS)
        guard.assert_contact_advance("platform_ack", "business_response", reply_id="rpl-1")
        guard.assert_contact_advance("business_response", "user_confirmed",
                                     operator="alice", user_confirmed=True)
        with self.assertRaises(guard.GuardError):
            guard.assert_conversion_record("paid", "alice")
        with self.assertRaises(guard.GuardError):
            guard.assert_conversion_record("won", "")
        with self.assertRaises(guard.GuardError):
            guard.assert_conversion_record("won", "alice", amount=-1)


class TestInboxAdapters(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_fake_adapter_and_failure(self):
        adapter = FakeInboxAdapter([reply_item()])
        got = adapter.poll(limit=10)
        self.assertTrue(got.ok)
        self.assertEqual(got.data["count"], 1)
        self.assertEqual(adapter.poll_calls, 1)
        failed = FakeInboxAdapter([reply_item()], fail_with=errors.RATE_LIMITED).poll()
        self.assertFalse(failed.ok)
        self.assertEqual(failed.error["code"], errors.RATE_LIMITED)

    def test_file_adapter_formats_and_errors(self):
        path = self.root / "inbox.json"
        path.write_text(json.dumps([reply_item()], ensure_ascii=False), encoding="utf-8")
        ok = FileInboxAdapter(path).poll()
        self.assertTrue(ok.ok, ok.to_json())
        self.assertEqual(ok.data["source_ref"], "inbox:inbox.json")
        path.write_text(json.dumps({"replies": [reply_item()]}, ensure_ascii=False),
                        encoding="utf-8")
        self.assertTrue(FileInboxAdapter(path).poll().ok)
        missing = FileInboxAdapter(self.root / "missing.json").poll()
        self.assertEqual(missing.error["code"], errors.CAPABILITY_MISSING)
        path.write_text("not json", encoding="utf-8")
        bad = FileInboxAdapter(path).poll()
        self.assertEqual(bad.error["code"], errors.INVALID_PARAMS)
        path.write_text(json.dumps({"replies": "nope"}), encoding="utf-8")
        self.assertEqual(FileInboxAdapter(path).poll().error["code"],
                         errors.INVALID_PARAMS)


class TestReplyFlow(W6Case):
    def test_real_reply_drives_business_response(self):
        lead_id = self._lead()
        request_id = self._request()
        self.inbox.replies.append(reply_item())
        polled = self.reg.call("reply.poll", {"operator": "tester"})
        self.assertTrue(polled.ok, polled.to_json())
        self.assertEqual((polled.data["polled"], polled.data["inserted"],
                          polled.data["advanced"], polled.data["unmatched"]),
                         (1, 1, 1, 0))
        self.assertNotIn(REPLY_BODY, polled.to_json())  # 轮询摘要不回显正文
        request = self.dao.get_request(request_id)
        self.assertEqual(request["state"], "business_response")
        self.assertEqual(request["evidence_level"], "business-response")
        rows = self.dao.list_replies(request_id=request_id)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["match_status"], "matched")
        self.assertEqual(rows[0]["intent"], "positive")
        self.assertEqual(rows[0]["evidence_ref"], "inbox:fake#msg-1")
        events = self.dao.list_contact_events(request_id=request_id)
        self.assertEqual([(e["from_state"], e["to_state"]) for e in events],
                         [("platform_ack", "business_response")])
        self.assertEqual(events[0]["reply_id"], rows[0]["reply_id"])
        lead = self.dao.get_lead(lead_id)
        self.assertEqual(lead["stage"], "responded")
        lead_events = self.dao.list_lead_events(lead_id=lead_id, event_type="restage")
        self.assertEqual(len(lead_events), 1)
        self.assertEqual((lead_events[0]["from_value"], lead_events[0]["to_value"]),
                         ("new", "responded"))

    def test_repeat_poll_is_idempotent(self):
        lead_id, request_id = self._responded()
        again = self.reg.call("reply.poll", {"operator": "tester"})
        self.assertTrue(again.ok)
        self.assertEqual((again.data["inserted"], again.data["existing"],
                          again.data["advanced"]), (0, 1, 0))
        self.assertEqual(len(self.dao.list_replies()), 1)
        self.assertEqual(len(self.dao.list_contact_events()), 1)
        self.assertEqual(len(self.dao.list_lead_events(lead_id=lead_id)), 1)

    def test_unmatched_reply_does_not_guess_or_advance(self):
        lead_id = self._lead()
        request_id = self._request()
        self.inbox.replies.append(reply_item(target_id="someone-else@example.com"))
        polled = self.reg.call("reply.poll", {})
        self.assertTrue(polled.ok)
        self.assertEqual(polled.data["unmatched"], 1)
        self.assertEqual(polled.data["advanced"], 0)
        self.assertEqual(self.dao.get_request(request_id)["state"], "platform_ack")
        self.assertEqual(self.dao.get_lead(lead_id)["stage"], "new")
        rows = self.dao.list_replies(match_status="unmatched")
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0]["request_id"])

    def test_ambiguous_reply_is_not_attached(self):
        lead_id = self._lead()
        request_id = self._request()
        with self.dao.connect() as conn:
            pv = self.reg.call("contact.preview", {
                "platform": "fake", "account_id": "me@example.com",
                "target_id": TARGET, "channel": "email", "content": "第二条不同内容",
                "target_type": "email", "authorized": True})
            # preview 同目标已有 platform_ack 会被 DUPLICATE 拦截：直接插入模拟历史并存
            self.assertFalse(pv.ok)
            self.assertEqual(pv.error["code"], errors.DUPLICATE)
            conn.execute(
                "INSERT INTO contact_requests (request_id, platform, account_id, target_id, "
                "target_type, channel, content_hash, content, state, evidence_level) "
                "VALUES ('req-legacy-2', 'fake', 'me@example.com', ?, 'email', 'email', "
                "'h2', '旧内容', 'platform_ack', 'platform-ack')", (TARGET,))
        self.inbox.replies.append(reply_item())
        polled = self.reg.call("reply.poll", {})
        self.assertTrue(polled.ok, polled.to_json())
        self.assertEqual(polled.data["ambiguous"], 1)
        self.assertEqual(polled.data["advanced"], 0)
        self.assertEqual(self.dao.get_request(request_id)["state"], "platform_ack")
        self.assertEqual(self.dao.get_request("req-legacy-2")["state"], "platform_ack")
        self.assertEqual(self.dao.get_lead(lead_id)["stage"], "new")
        rows = self.dao.list_replies(match_status="ambiguous")
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0]["request_id"])

    def test_invalid_item_reported_not_silently_dropped(self):
        bad = reply_item()
        bad.pop("external_id")
        self.inbox.replies.extend([bad, reply_item()])
        polled = self.reg.call("reply.poll", {})
        self.assertTrue(polled.ok)
        self.assertEqual(polled.data["polled"], 2)
        self.assertEqual(polled.data["invalid"], 1)
        self.assertEqual(polled.data["inserted"], 1)
        self.assertEqual(len(self.dao.list_replies()), 1)

    def test_adapter_failure_is_reported_without_state_change(self):
        lead_id = self._lead()
        request_id = self._request()
        dao, reg, _ = build_stack(
            self.db_path, report_root=self.reports, log_root=self.logs,
            read_adapter=FakeReadAdapter(),
            inbox_adapter=FakeInboxAdapter(fail_with=errors.RATE_LIMITED))
        failed = reg.call("reply.poll", {})
        self.assertFalse(failed.ok)
        self.assertEqual(failed.error["code"], errors.RATE_LIMITED)
        self.assertEqual(DAO(self.db_path).get_request(request_id)["state"], "platform_ack")
        self.assertEqual(len(self.dao.list_replies()), 0)
        self.assertEqual(self.dao.get_lead(lead_id)["stage"], "new")

    def test_reply_list_tool_and_filters(self):
        _, request_id = self._responded()
        listed = self.reg.call("reply.list", {"request_id": request_id})
        self.assertTrue(listed.ok)
        self.assertEqual(listed.data["count"], 1)
        self.assertEqual(listed.data["items"][0]["body"], REPLY_BODY)
        self.assertEqual(self.reg.call("reply.list", {"intent": "negative"}).data["count"], 0)

    def test_cli_reply_poll_with_inbox_file(self):
        db_path = self.root / "cli.db"
        dao2, reg2, _ = build_stack(
            db_path, report_root=self.reports, log_root=self.logs,
            read_adapter=FakeReadAdapter(), inbox_adapter=FakeInboxAdapter())
        lead = dao2.record_creator(
            platform="fake", creator_id=TARGET,
            homepage_url=f"https://fake.example.com/u/{TARGET}", strategy="A",
            qualified=1, evidence=EVIDENCE)
        self.assertTrue(lead.ok)
        pv = reg2.call("contact.preview", {
            "platform": "fake", "account_id": "me@example.com", "target_id": TARGET,
            "channel": "email", "content": CONTENT, "target_type": "email",
            "authorized": True})
        cf = reg2.call("contact.confirm", {"request_id": pv.data["request_id"],
                                           "content_hash": pv.data["content_hash"]})
        self.assertTrue(cf.ok, cf.to_json())
        inbox = self.root / "cli-inbox.json"
        inbox.write_text(json.dumps({"replies": [reply_item(external_id="cli-msg-1")]},
                                    ensure_ascii=False), encoding="utf-8")
        proc = run_cli("--db", str(db_path), "reply", "poll",
                       "--inbox-file", str(inbox), "--operator", "cli-tester")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["data"]["advanced"], 1)
        dao_check = DAO(db_path)
        self.assertEqual(dao_check.get_request(pv.data["request_id"])["state"],
                         "business_response")
        row = dao_check.list_replies()[0]
        self.assertEqual(row["intent"], "positive")
        # 缺文件显式报缺口，不当作「没有回复」
        missing = run_cli("--db", str(db_path), "reply", "poll",
                          "--inbox-file", str(self.root / "nope.json"))
        self.assertEqual(missing.returncode, 1)
        self.assertEqual(json.loads(missing.stdout)["error"]["code"],
                         errors.CAPABILITY_MISSING)


class TestContactAdvanceGate(W6Case):
    def test_business_response_requires_real_reply(self):
        lead_id = self._lead()
        request_id = self._request()
        for params in (
            {"request_id": request_id, "state": "business_response"},
            {"request_id": request_id, "state": "business_response",
             "reply_id": "rpl-does-not-exist"},
        ):
            blocked = self.reg.call("contact.advance", params)
            self.assertFalse(blocked.ok)
            self.assertEqual(blocked.error["code"], errors.REPLY_EVIDENCE_REQUIRED)
        self.assertEqual(self.dao.get_request(request_id)["state"], "platform_ack")
        self.assertEqual(self.dao.list_contact_events(), [])
        self.assertEqual(self.dao.get_lead(lead_id)["stage"], "new")

    def test_advance_rejects_other_targets(self):
        _, request_id = self._responded()
        for state in ("platform_ack", "authorized", "won"):
            res = self.reg.call("contact.advance", {"request_id": request_id,
                                                    "state": state})
            self.assertFalse(res.ok, state)
            self.assertEqual(res.error["code"], errors.INVALID_PARAMS)

    def test_user_confirmed_requires_explicit_confirmation_and_operator(self):
        _, request_id = self._responded()
        no_confirm = self.reg.call("contact.advance", {
            "request_id": request_id, "state": "user_confirmed", "operator": "alice"})
        self.assertFalse(no_confirm.ok)
        self.assertEqual(no_confirm.error["code"], errors.AUTH_MISSING)
        no_operator = self.reg.call("contact.advance", {
            "request_id": request_id, "state": "user_confirmed", "user_confirmed": True})
        self.assertFalse(no_operator.ok)
        self.assertEqual(no_operator.error["code"], errors.AUTH_MISSING)
        ok = self.reg.call("contact.advance", {
            "request_id": request_id, "state": "user_confirmed",
            "user_confirmed": True, "operator": "alice", "note": "客户已确认合作"})
        self.assertTrue(ok.ok, ok.to_json())
        self.assertEqual(ok.data["state"], "user_confirmed")
        self.assertEqual(ok.data["evidence_level"], "user-confirmed-app")
        request = self.dao.get_request(request_id)
        self.assertEqual(request["state"], "user_confirmed")
        events = self.dao.list_contact_events(request_id=request_id)
        self.assertEqual([(e["from_state"], e["to_state"], e["operator"]) for e in events],
                         [("platform_ack", "business_response", "tester"),
                          ("business_response", "user_confirmed", "alice")])
        again = self.reg.call("contact.advance", {
            "request_id": request_id, "state": "user_confirmed",
            "user_confirmed": True, "operator": "bob"})
        self.assertFalse(again.ok)

    def test_cannot_skip_platform_ack_to_user_confirmed(self):
        # 新建一个请求，不轮询回复，直接尝试 user_confirmed
        self._lead(creator_id="ops2@example.com")
        rid = self._request(target_id="ops2@example.com", content="第二条内容")
        res = self.reg.call("contact.advance", {
            "request_id": rid, "state": "user_confirmed",
            "user_confirmed": True, "operator": "alice"})
        self.assertFalse(res.ok)
        self.assertEqual(res.error["code"], errors.INVALID_PARAMS)
        self.assertEqual(self.dao.get_request(rid)["state"], "platform_ack")


class TestConversionFlow(W6Case):
    def test_record_won_with_request_backtracks_lead_and_traces(self):
        lead_id, request_id = self._responded()
        before_score = self.dao.get_lead(lead_id)["score"]
        res = self.reg.call("conversion.record", {
            "request_id": request_id, "outcome": "won", "amount": 12000,
            "operator": "alice", "note": "签单", "occurred_at": "2026-12-29 12:00:00"})
        self.assertTrue(res.ok, res.to_json())
        data = res.data
        self.assertEqual(data["action"], "inserted")
        self.assertTrue(data["conversion_id"].startswith("cnv-"))
        self.assertEqual(data["lead_id"], lead_id)
        self.assertEqual(data["lead_stage"], "won")
        self.assertEqual(data["request_state"], "user_confirmed")
        self.assertTrue(data["user_confirmed"])
        lead = self.dao.get_lead(lead_id)
        self.assertEqual(lead["stage"], "won")
        self.assertEqual(lead["score"], before_score)  # 不自动回填分数
        requested = self.dao.get_request(request_id)
        self.assertEqual(requested["state"], "user_confirmed")
        self.assertEqual(requested["evidence_level"], "user-confirmed-app")
        conv = self.dao.list_conversions(lead_id=lead_id)[0]
        self.assertEqual(conv["outcome"], "won")
        self.assertEqual(conv["amount"], 12000)
        self.assertEqual(conv["currency"], "CNY")
        self.assertEqual(conv["reply_id"], self.dao.list_replies()[0]["reply_id"])
        self.assertEqual(conv["grade_at_record"], lead["grade"])
        self.assertEqual(conv["score_version_at_record"], lead["score_version"])
        trace = self.dao.conversion_trace(conversion_id=data["conversion_id"])
        self.assertEqual(len(trace), 1)
        self.assertEqual((trace[0]["platform"], trace[0]["creator_id"], trace[0]["channel"]),
                         ("fake", TARGET, "email"))
        self.assertEqual(trace[0]["reply_intent"], "positive")
        lead_events = self.dao.list_lead_events(lead_id=lead_id, event_type="restage")
        self.assertEqual([(e["from_value"], e["to_value"]) for e in lead_events],
                         [("new", "responded"), ("responded", "won")])
        events = self.dao.list_contact_events(request_id=request_id)
        self.assertEqual(events[-1]["conversion_id"], data["conversion_id"])
        self.assertEqual(events[-1]["operator"], "alice")

    def test_record_is_idempotent_and_terminal_is_locked(self):
        lead_id, request_id = self._responded()
        params = {"request_id": request_id, "outcome": "won", "operator": "alice",
                  "occurred_at": "2026-12-29 12:00:00"}
        first = self.reg.call("conversion.record", params)
        self.assertTrue(first.ok)
        count_events = len(self.dao.list_lead_events(lead_id=lead_id))
        again = self.reg.call("conversion.record", params)
        self.assertTrue(again.ok, again.to_json())
        self.assertEqual(again.data["action"], "existing")
        self.assertEqual(len(self.dao.list_conversions()), 1)
        self.assertEqual(len(self.dao.list_lead_events(lead_id=lead_id)), count_events)
        other = self.reg.call("conversion.record", {
            "lead_id": lead_id, "outcome": "lost", "operator": "bob",
            "occurred_at": "2026-12-30 09:00:00"})
        self.assertFalse(other.ok)
        self.assertEqual(other.error["code"], errors.DUPLICATE)

    def test_opportunity_then_won_flow(self):
        lead_id, request_id = self._responded()
        opp = self.reg.call("conversion.record", {
            "request_id": request_id, "outcome": "opportunity", "operator": "alice",
            "occurred_at": "2026-12-29 12:00:00"})
        self.assertTrue(opp.ok, opp.to_json())
        self.assertFalse(opp.data["user_confirmed"])
        self.assertEqual(self.dao.get_request(request_id)["state"], "business_response")
        self.assertEqual(self.dao.get_lead(lead_id)["stage"], "responded")
        won = self.reg.call("conversion.record", {
            "request_id": request_id, "outcome": "won", "operator": "alice",
            "occurred_at": "2026-12-30 12:00:00"})
        self.assertTrue(won.ok, won.to_json())
        self.assertTrue(won.data["user_confirmed"])
        self.assertEqual(self.dao.get_request(request_id)["state"], "user_confirmed")
        self.assertEqual(len(self.dao.list_conversions(lead_id=lead_id)), 2)

    def test_validation_and_mismatch_errors(self):
        lead_id = self._lead()
        request_id = self._request()
        base = {"outcome": "won", "operator": "alice"}
        missing_operator = self.reg.call("conversion.record",
                                         {"request_id": request_id, "outcome": "won"})
        self.assertEqual(missing_operator.error["code"], errors.INVALID_PARAMS)
        bad_outcome = self.reg.call("conversion.record",
                                    dict(base, lead_id=lead_id, outcome="paid"))
        self.assertEqual(bad_outcome.error["code"], errors.INVALID_PARAMS)
        neg = self.reg.call("conversion.record",
                            dict(base, lead_id=lead_id, amount=-5))
        self.assertEqual(neg.error["code"], errors.INVALID_PARAMS)
        no_anchor = self.reg.call("conversion.record", base)
        self.assertEqual(no_anchor.error["code"], errors.INVALID_PARAMS)
        # 请求尚未收到业务回应：不能直接登记成交
        early = self.reg.call("conversion.record", dict(base, request_id=request_id))
        self.assertFalse(early.ok)
        self.assertEqual(early.error["code"], errors.CONVERSION_MISMATCH)
        # 收到回复后，跨线索挪用仍被拒
        self.inbox.replies.append(reply_item())
        self.assertTrue(self.reg.call("reply.poll", {}).ok)
        other_lead = self._lead(creator_id="other@example.com")
        cross = self.reg.call("conversion.record", {
            "lead_id": other_lead, "request_id": request_id,
            "outcome": "won", "operator": "alice"})
        self.assertFalse(cross.ok)
        self.assertEqual(cross.error["code"], errors.CONVERSION_MISMATCH)

    def test_conversion_list_tool(self):
        lead_id, request_id = self._responded()
        self.reg.call("conversion.record", {
            "request_id": request_id, "outcome": "lost", "operator": "alice",
            "occurred_at": "2026-12-29 12:00:00"})
        listed = self.reg.call("conversion.list", {"lead_id": lead_id, "outcome": "lost"})
        self.assertTrue(listed.ok)
        self.assertEqual(listed.data["count"], 1)
        self.assertEqual(listed.data["items"][0]["lead_id"], lead_id)
        self.assertEqual(self.reg.call("conversion.list", {"outcome": "won"}).data["count"], 0)

    def test_feedback_report_and_evals_untouched(self):
        lead_id, request_id = self._responded()
        self.reg.call("conversion.record", {
            "request_id": request_id, "outcome": "won", "amount": 5000,
            "operator": "alice", "occurred_at": "2026-12-29 12:00:00"})
        lead2 = self._lead(creator_id="lost@example.com")
        self._request(target_id="lost@example.com", content="给流失线索的联络内容")
        self.inbox.replies.append(reply_item(external_id="msg-2",
                                              target_id="lost@example.com",
                                              body="不需要，别发了"))
        self.assertTrue(self.reg.call("reply.poll", {}).ok)
        rid2 = self.dao.list_replies(intent="unsubscribe")[0]["request_id"]
        self.assertTrue(rid2)
        self.reg.call("conversion.record", {
            "request_id": rid2, "outcome": "lost", "operator": "alice",
            "occurred_at": "2026-12-29 13:00:00"})
        evals_before = {p.name: p.read_bytes() for p in (ROOT / "evals").glob("*.json")}
        score_before = self.dao.get_lead(lead_id)["score"]
        fb = self.reg.call("conversion.feedback", {})
        self.assertTrue(fb.ok, fb.to_json())
        data = fb.data
        self.assertEqual(data["summary"]["total"]["n"], 2)
        self.assertEqual(data["summary"]["total"]["won"], 1)
        self.assertEqual(data["summary"]["total"]["lost"], 1)
        self.assertEqual(data["summary"]["total"]["close_rate"], 0.5)
        self.assertEqual(len(data["samples"]), 2)
        labels = {s["label_suggestion"] for s in data["samples"]}
        self.assertEqual(labels, {"positive", "negative_candidate"})
        md_path, json_path = Path(data["md_path"]), Path(data["json_path"])
        self.assertTrue(md_path.is_file())
        self.assertTrue(json_path.is_file())
        self.assertIn("不自动修改 score-v1", md_path.read_text(encoding="utf-8"))
        payload = json.loads(json_path.read_text(encoding="utf-8"))
        self.assertEqual(payload["summary"]["total"]["n"], 2)
        evals_after = {p.name: p.read_bytes() for p in (ROOT / "evals").glob("*.json")}
        self.assertEqual(evals_before, evals_after)
        self.assertEqual(self.dao.get_lead(lead_id)["score"], score_before)
        self.assertEqual(self.dao.get_lead(lead2)["stage"], "lost")

    def test_cli_conversion_record_and_feedback(self):
        db_path = self.root / "cli-conv.db"
        dao2, reg2, _ = build_stack(
            db_path, report_root=self.reports, log_root=self.logs,
            read_adapter=FakeReadAdapter(), inbox_adapter=FakeInboxAdapter())
        lead = dao2.record_creator(
            platform="fake", creator_id=TARGET,
            homepage_url=f"https://fake.example.com/u/{TARGET}", strategy="A",
            qualified=1, evidence=EVIDENCE)
        self.assertTrue(lead.ok)
        pv = reg2.call("contact.preview", {
            "platform": "fake", "account_id": "me@example.com", "target_id": TARGET,
            "channel": "email", "content": CONTENT, "target_type": "email",
            "authorized": True})
        reg2.call("contact.confirm", {"request_id": pv.data["request_id"],
                                      "content_hash": pv.data["content_hash"]})
        rec = run_cli("--db", str(db_path), "conversion", "record", "--lead-id",
                      str(lead.data["id"]), "--outcome", "won", "--amount", "8000",
                      "--operator", "cli-alice")
        self.assertEqual(rec.returncode, 0, rec.stderr + rec.stdout)
        self.assertTrue(json.loads(rec.stdout)["ok"])
        fb = run_cli("--db", str(db_path), "conversion", "feedback",
                     "--report-dir", str(self.reports))
        self.assertEqual(fb.returncode, 0, fb.stderr + fb.stdout)
        payload = json.loads(fb.stdout)
        self.assertTrue(payload["ok"])
        self.assertTrue(Path(payload["data"]["md_path"]).is_file())
        self.assertTrue(str(Path(payload["data"]["md_path"])).startswith(str(self.reports)))


class TestToolsAndWorkflowContract(unittest.TestCase):
    def test_registry_has_six_w6_tools_and_no_submit(self):
        with tempfile.TemporaryDirectory() as tmp:
            dao, reg, _ = build_stack(Path(tmp) / "t.db", report_root=Path(tmp) / "r")
            self.assertEqual(len(reg.names), 41)
            for name in ("reply.poll", "reply.list", "contact.advance",
                         "conversion.record", "conversion.list",
                         "conversion.feedback"):
                self.assertIsNotNone(reg.spec(name), name)
            self.assertEqual(reg.spec("contact.advance").risk, "high")
            self.assertFalse(reg.spec("reply.list").write)
            self.assertEqual(set(REPLY_COLUMNS),
                             set(replies.reply_row(replies.normalize_reply(reply_item())).keys()))
            self.assertEqual(set(CONVERSION_COLUMNS), {
                "conversion_id", "lead_id", "request_id", "reply_id", "outcome",
                "amount", "currency", "note", "evidence_ref", "operator", "occurred_at"})

    def test_registry_validation_rejects_bad_params(self):
        with tempfile.TemporaryDirectory() as tmp:
            dao, reg, _ = build_stack(Path(tmp) / "t.db", report_root=Path(tmp) / "r")
            bad = reg.call("reply.poll", {"limit": 999})
            self.assertEqual(bad.error["code"], errors.INVALID_PARAMS)
            unknown = reg.call("conversion.record", {
                "lead_id": 1, "outcome": "won", "operator": "a", "sql": "DROP"})
            self.assertEqual(unknown.error["code"], errors.INVALID_PARAMS)
            bad_amount = reg.call("conversion.record", {
                "lead_id": 1, "outcome": "won", "operator": "a", "amount": True})
            self.assertEqual(bad_amount.error["code"], errors.INVALID_PARAMS)
            no_state = reg.call("contact.advance", {"request_id": "req-x"})
            self.assertEqual(no_state.error["code"], errors.INVALID_PARAMS)
            self.assertEqual(reg.call("conversion.feedback", {}).data["summary"]["total"]["n"], 0)

    def test_workflow_defaults_and_class_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            dao = DAO(Path(tmp) / "t.db")
            dao.init_db()
            wf = ReplyWorkflow(dao, None)
            self.assertIsInstance(wf.inbox, FakeInboxAdapter)
            res = wf.poll({})
            self.assertTrue(res.ok)
            self.assertEqual(res.data["polled"], 0)
            conv = ConversionWorkflow(dao, Path(tmp) / "r")
            bad = conv.record({"outcome": "won", "operator": "a"})
            self.assertEqual(bad.error["code"], errors.INVALID_PARAMS)


if __name__ == "__main__":
    unittest.main()
