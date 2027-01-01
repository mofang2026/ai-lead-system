"""第 1 步验收：PII 脱敏清单与保留期。

覆盖：
1. 五类脱敏函数（昵称 / 邮箱 / URL / 正文 / 目标标识）与 CSV、JSON、自由文本出口；
2. 脱敏清单是唯一事实来源：扫描 PRAGMA table_info，疑似 PII 列必须已登记；
3. 面板快照默认脱敏；未脱敏读取（raw=1）只给 admin 且写 privacy.view_raw 审计；
4. notify 出口消息脱敏（含 webhook 载荷与 outbox）；
5. prune：默认 dry-run 不改任何文件；apply 删派生文件、保留 open.json 与归档区、
   audit_log 先按月归档再删库中行、测试残留库只提示不删；
6. lead.forget：抹原文、保留哈希锚点 / 事件链 / 转化骨架、幂等、需 confirm、strict 下需 admin；
7. 迁移 009：从 v8 升级、幂等、新表新列就位。
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from src import auth, errors, notify, privacy
from src.adapters.fake import FakeReadAdapter
from src.dao import DAO
from src.registry import build_registry
from src.main import build

ROOT = Path(__file__).resolve().parent.parent
AT = "2026-12-30 10:00:00"
EVIDENCE = ("我们想找品牌设计团队，需要报价，联系我 13800000000，"
            "邮箱 zhang@example.com，预算充足，本周尽快，找团队")
CONTENT = "您好，看到您在找品牌设计团队，想了解是否方便进一步沟通。"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class MaskingTest(unittest.TestCase):
    def test_name_masking(self):
        self.assertEqual(privacy.mask_name("张三丰"), "张*丰")
        self.assertEqual(privacy.mask_name("张三"), "张*")
        self.assertEqual(privacy.mask_name("张"), "*")
        self.assertEqual(privacy.mask_name(""), "")
        self.assertEqual(privacy.mask_name(privacy.REDACTED), privacy.REDACTED)

    def test_email_masking(self):
        self.assertEqual(privacy.mask_email("alice@example.com"), "a***@example.com")
        self.assertEqual(privacy.mask_email("a@b.cn"), "a***@b.cn")
        self.assertNotIn("alice", privacy.mask_email("alice@example.com"))

    def test_url_masking_strips_query_and_fragment(self):
        self.assertEqual(
            privacy.mask_url("https://example.com/post/1?utm_source=x&email=a@b.com#top"),
            "https://example.com/post/1")
        self.assertEqual(privacy.mask_url("https://example.com/u/1"), "https://example.com/u/1")

    def test_text_masking_keeps_prefix_and_anchor(self):
        text = "字" * 30
        masked = privacy.mask_text(text)
        self.assertTrue(masked.startswith("字" * 20 + "…[len=30,sha256:"))
        self.assertIn(_sha(text)[:8], masked)
        self.assertEqual(privacy.mask_text("短"), "短…[len=1,sha256:%s]" % _sha("短")[:8])

    def test_target_masking_key_and_hash8(self):
        self.assertEqual(privacy.mask_target("ops@example.com"),
                         "email=" + _sha("ops@example.com")[:8])
        self.assertEqual(privacy.mask_target("12345678901"),
                         "uid=" + _sha("12345678901")[:8])
        self.assertEqual(privacy.mask_target("u-300"), "id=" + _sha("u-300")[:8])
        self.assertNotIn("ops@example.com", privacy.mask_target("ops@example.com"))

    def test_mask_payload_nested_keys(self):
        payload = {
            "leads": [{"nickname": "张三丰", "evidence": EVIDENCE,
                       "homepage_url": "https://e.com/u/1?utm=1", "score": 88}],
            "note": "备注正文",
            "untouched": "普通字段",
        }
        out = privacy.mask_payload(payload)
        self.assertEqual(out["leads"][0]["nickname"], "张*丰")
        self.assertEqual(out["leads"][0]["evidence"], privacy.mask_text(EVIDENCE))
        self.assertEqual(out["leads"][0]["homepage_url"], "https://e.com/u/1")
        self.assertEqual(out["leads"][0]["score"], 88)
        self.assertEqual(out["note"], privacy.mask_text("备注正文"))
        self.assertNotIn("备注正文", out["note"])
        self.assertEqual(out["untouched"], "普通字段")
        # 不修改入参
        self.assertEqual(payload["leads"][0]["nickname"], "张三丰")

    def test_scrub_text_emails_urls_and_known_names(self):
        text = ("联系 张三丰 / alice@example.com，链接 https://example.com/p?utm=1，"
                "备用 https://example.com/q")
        out = privacy.scrub_text(text, names=["张三丰"])
        self.assertIn("张*丰", out)
        self.assertNotIn("张三丰", out)
        self.assertIn("a***@example.com", out)
        self.assertNotIn("alice@example.com", out)
        self.assertIn("https://example.com/p", out)
        self.assertNotIn("utm=1", out)

    def test_csv_export_masking_helper(self):
        csv_text = ("nickname,email,score,notes\n"
                    "张三丰,alice@example.com,90,我在找品牌设计服务需要报价\n")
        out = privacy.mask_csv_text(csv_text)
        self.assertIn("张*丰", out)
        self.assertIn("a***@example.com", out)
        self.assertIn(",90,", out)
        self.assertNotIn("张三丰", out)
        self.assertNotIn("alice@example.com", out)
        self.assertIn("…[len=", out)

    def test_json_and_markdown_file_masking(self):
        payload = {"leads": [{"nickname": "张三丰", "evidence": EVIDENCE,
                              "homepage_url": "https://e.com/u/1?utm=1"}]}
        out = json.loads(privacy.mask_file_text(
            json.dumps(payload, ensure_ascii=False), suffix=".json"))
        self.assertEqual(out["leads"][0]["nickname"], "张*丰")
        self.assertEqual(out["leads"][0]["homepage_url"], "https://e.com/u/1")
        md = "# 报告\n联系人 张三丰（alice@example.com）\nhttps://e.com/p?utm=1\n"
        masked_md = privacy.mask_file_text(md, suffix=".md", names=["张三丰"])
        self.assertNotIn("张三丰", masked_md)
        self.assertNotIn("alice@example.com", masked_md)
        self.assertNotIn("utm=1", masked_md)


class ManifestTest(unittest.TestCase):
    """脱敏清单兜底：所有疑似 PII 列必须已登记，登记项必须真实存在。"""

    def test_every_suspicious_column_is_registered(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "m.db"
            dao = DAO(db)
            dao.init_db()
            with dao.connect() as conn:
                tables = [r["name"] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name NOT LIKE 'sqlite_%' ORDER BY name")]
                actual: dict[str, str] = {}
                for table in tables:
                    for col in conn.execute(f"PRAGMA table_info({table})"):
                        name = col["name"]
                        if privacy.SUSPICIOUS_COLUMN_RE.search(name):
                            actual[f"{table}.{name}"] = name
        unregistered = sorted(set(actual) - set(privacy.COLUMN_RULES))
        self.assertEqual(unregistered, [],
                         f"疑似 PII 列未登记到 privacy.COLUMN_RULES: {unregistered}")
        stale = sorted(set(privacy.COLUMN_RULES) - set(actual))
        self.assertEqual(stale, [], f"清单里登记了不存在的列: {stale}")
        for level, _why in privacy.COLUMN_RULES.values():
            self.assertIn(level, privacy.LEVELS)

    def test_same_column_name_never_conflicts(self):
        for column, level in privacy.COLUMN_LEVELS.items():
            levels = {lvl for qualified, (lvl, _w) in privacy.COLUMN_RULES.items()
                      if qualified.split(".", 1)[1] == column}
            self.assertEqual(levels, {level})


class PruneTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / "data" / "lead.db"
        self.db.parent.mkdir(parents=True)
        dao = DAO(self.db)
        dao.init_db()
        self.now = datetime.now().replace(microsecond=0)
        old_ts = (self.now - timedelta(days=90)).timestamp()
        self.old_files = []
        self.fresh_files = []

        def touch(path: Path, old: bool, text: str = "x") -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            if old:
                os.utime(path, (old_ts, old_ts))
                self.old_files.append(path)
            else:
                self.fresh_files.append(path)

        touch(self.root / "reports" / "2020-01-01" / "leads-old.md", True, "旧报告")
        touch(self.root / "reports" / "2020-01-01" / "leads-old.json", True, "{}")
        touch(self.root / "reports" / "2027-01-01" / "leads-new.md", False, "新报告")
        touch(self.root / "logs" / "receipts" / "receipt-old.json", True, "{}")
        touch(self.root / "logs" / "notifications" / "digest-old.md", True, "digest")
        touch(self.root / "logs" / "notifications" / "open.json", True, "{}")
        touch(self.root / "logs" / "audit" / "2025-01.jsonl", True, "{\"id\":1}\n")
        touch(self.root / "backups" / "old-20200101" / "manifest.json", True, "{}")
        touch(self.root / "backups" / "old-20200101" / "lead.db", True, "db")
        touch(self.root / "backups" / "new-20270101" / "manifest.json", False, "{}")
        touch(self.root / "data" / "old-smoke.db", False, "db")
        touch(self.root / "data" / "demo-run.db", False, "db")

        with dao.connect() as conn:
            conn.execute(
                "INSERT INTO audit_log (at, operator, role, action, target, outcome) "
                "VALUES ('2025-11-03 10:00:00', 'alice', 'admin', 'draft.review', 'x', 'ok')")
            conn.execute(
                "INSERT INTO audit_log (at, operator, role, action, target, outcome) "
                "VALUES ('2025-11-04 11:00:00', 'alice', 'admin', 'draft.review', 'y', 'ok')")
            conn.execute(
                "INSERT INTO audit_log (at, operator, role, action, target, outcome) "
                "VALUES (?, 'root', 'admin', 'auth.login', 'name=root', 'ok')",
                (self.now.strftime("%Y-%m-%d %H:%M:%S"),))

    def test_dry_run_changes_nothing(self):
        plan = privacy.prune(self.root, db_path=self.db, keep_days=30, apply=False,
                             now=self.now)
        self.assertTrue(plan["dry_run"])
        self.assertTrue(plan["ok"])
        self.assertEqual(plan["reports"]["count"], 2)
        self.assertEqual(plan["logs"]["count"], 2)
        self.assertEqual(plan["backups"]["count"], 1)
        self.assertEqual(plan["audit"]["rows"], 2)
        self.assertEqual(plan["audit"]["months"], {"2025-11": 2})
        self.assertEqual(plan["removed_total"], 0)
        for path in self.old_files:
            self.assertTrue(path.exists(), f"dry-run 不得删除 {path}")
        with DAO(self.db).connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0], 3)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM audit_log WHERE action='privacy.prune'").fetchone()[0], 0)

    def test_apply_deletes_only_derived_files_and_archives_audit(self):
        plan = privacy.prune(self.root, db_path=self.db, keep_days=30, apply=True,
                             now=self.now, operator="tester")
        self.assertFalse(plan["dry_run"])
        self.assertTrue(plan["ok"])
        self.assertEqual(plan["reports"]["removed"], 2)
        self.assertEqual(plan["logs"]["removed"], 2)
        self.assertEqual(plan["backups"]["removed"], 1)
        for path in self.old_files:
            if path.name == "open.json" or path.parent.name == "audit":
                continue
            self.assertFalse(path.exists(), f"应已删除 {path}")
        self.assertTrue((self.root / "logs" / "notifications" / "open.json").exists())
        self.assertTrue((self.root / "logs" / "audit" / "2025-01.jsonl").exists())
        for path in self.fresh_files:
            self.assertTrue(path.exists(), f"未过期文件不得删除 {path}")

        archive = self.root / "logs" / "audit" / "2025-11.jsonl"
        self.assertTrue(archive.is_file())
        lines = [json.loads(line) for line in
                 archive.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(lines), 2)
        self.assertEqual([r["target"] for r in lines], ["x", "y"])
        with DAO(self.db).connect() as conn:
            remaining = [dict(r) for r in conn.execute(
                "SELECT action, operator FROM audit_log ORDER BY id")]
        self.assertEqual([r["action"] for r in remaining], ["auth.login", "privacy.prune"])
        self.assertEqual(remaining[1]["operator"], "tester")

        # 测试残留库只提示、不删
        self.assertIn("old-smoke.db", plan["hints"]["test_dbs"])
        self.assertNotIn("lead.db", plan["hints"]["test_dbs"])
        self.assertNotIn("demo-run.db", plan["hints"]["test_dbs"])
        self.assertTrue((self.root / "data" / "old-smoke.db").exists())

        # 二次 prune 幂等：没有新的超期行/文件
        again = privacy.prune(self.root, db_path=self.db, keep_days=30, apply=True,
                              now=self.now)
        self.assertEqual(again["reports"]["count"], 0)
        self.assertEqual(again["logs"]["count"], 0)
        self.assertEqual(again["backups"]["count"], 0)
        self.assertEqual(again["audit"]["rows"], 0)

    def test_scope_flags_select_only_requested_area(self):
        plan = privacy.prune(self.root, db_path=self.db, keep_days=30, apply=True,
                             now=self.now, reports=True, logs=False, backups=False,
                             audit=False)
        self.assertEqual(plan["reports"]["removed"], 2)
        self.assertEqual(plan["logs"]["removed"], 0)
        self.assertEqual(plan["backups"]["removed"], 0)
        self.assertEqual(plan["audit"]["rows"], 0)
        self.assertTrue((self.root / "logs" / "receipts" / "receipt-old.json").exists())
        with DAO(self.db).connect() as conn:
            actions = [r["action"] for r in conn.execute("SELECT action FROM audit_log")]
        # 原有 3 条都保留（audit=False 不动），另加本次 prune 自己写的 1 条审计
        self.assertEqual(actions.count("draft.review") + actions.count("auth.login"), 3)
        self.assertEqual(actions.count("privacy.prune"), 1)


class NotifyMaskingTest(unittest.TestCase):
    def test_dispatch_scrubs_text_before_send(self):
        captured: dict = {}

        def fake_send(settings, subject, text):
            captured["subject"] = subject
            captured["text"] = text

        with tempfile.TemporaryDirectory() as td:
            settings = notify.Settings(channel="webhook", webhook_url="https://hook.example/x",
                                       webhook_kind="generic", retries=0)
            with mock.patch.object(notify, "_send_webhook", fake_send):
                entry = notify.dispatch(
                    settings, "告警 alice@example.com",
                    "联系 alice@example.com 或见 https://example.com/p?utm=1",
                    log_root=Path(td), at=datetime.now(), meta={})
        self.assertEqual(entry["status"], "ok")
        self.assertNotIn("alice@example.com", captured["text"])
        self.assertIn("a***@example.com", captured["text"])
        self.assertNotIn("utm=1", captured["text"])
        self.assertNotIn("alice@example.com", captured["subject"])


class ForgetLeadTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "forget.db"
        self.dao = DAO(self.db)
        self.dao.init_db()
        lead = self.dao.record_creator(
            platform="rss", creator_id="u-300",
            homepage_url="https://example.com/u/300?utm=1", strategy="A",
            nickname="张三丰", qualified=1, evidence=EVIDENCE,
            source_url="https://example.com/post/1?utm=1", source_id="e-1",
            notes="备注：电话 13800000000")
        self.assertTrue(lead.ok, lead.to_json())
        self.lead_id = lead.data["id"]
        draft = self.dao.create_draft({
            "draft_id": "draft-forget", "lead_id": self.lead_id,
            "content": CONTENT, "content_hash": _sha(CONTENT),
            "basis": json.dumps(["找品牌设计团队"], ensure_ascii=False),
            "evidence_hash": _sha(EVIDENCE), "model": "stub",
            "prompt_version": "draft-v1", "degraded": 0,
            "checks": json.dumps(["length"]), "created_by": "tester", "created_at": AT})
        self.assertTrue(draft.ok, draft.to_json())
        with self.dao.connect() as conn:
            conn.execute(
                "INSERT INTO contact_requests (request_id, platform, account_id, target_id,"
                " target_type, channel, content_hash, content, state, draft_id)"
                " VALUES ('req-forget', 'rss', 'me@example.com', 'u-300', 'creator', 'dm',"
                " ?, ?, 'platform_ack', 'draft-forget')",
                (_sha(CONTENT), CONTENT))
            conn.execute(
                "INSERT INTO inbound_replies (reply_id, platform, channel, external_id,"
                " request_id, target_id, match_status, body, body_hash, intent)"
                " VALUES ('rpl-forget', 'rss', 'dm', 'ext-1', 'req-forget', 'u-300',"
                " 'matched', ?, ?, 'positive')",
                ("回复：请发报价到 zhang@example.com", "bh-forget"))
            conn.execute(
                "INSERT INTO contact_events (request_id, from_state, to_state, operator,"
                " reply_id, note, created_at)"
                " VALUES ('req-forget', 'platform_ack', 'business_response', 'alice',"
                " 'rpl-forget', '回复备注含张三丰', ?)", (AT,))
            conn.execute(
                "INSERT INTO conversions (conversion_id, lead_id, request_id, reply_id,"
                " outcome, amount, currency, note, operator, occurred_at)"
                " VALUES ('conv-forget', ?, 'req-forget', 'rpl-forget', 'won', 12000.0,"
                " 'CNY', '客户张三丰已签约', 'alice', ?)", (self.lead_id, AT))
            conn.execute(
                "INSERT INTO lead_events (lead_id, event_type, detail, created_at)"
                " VALUES (?, 'note', 'keep-events', ?)", (self.lead_id, AT))
        self.reg = build_registry(self.dao, FakeReadAdapter())

    def test_requires_explicit_confirmation(self):
        res = self.reg.call("lead.forget", {"lead_id": self.lead_id})
        self.assertFalse(res.ok)
        self.assertEqual(res.error["code"], errors.INVALID_PARAMS)
        self.assertIn("确认", res.error["message"])
        self.assertEqual(self.dao.get_lead(self.lead_id)["nickname"], "张三丰")
        missing = self.reg.call("lead.forget", {"lead_id": 99999, "confirm": True})
        self.assertFalse(missing.ok)
        self.assertEqual(missing.error["code"], errors.NO_DATA)

    def test_forget_scrubs_text_keeps_anchor_and_is_idempotent(self):
        res = self.reg.call("lead.forget", {"lead_id": self.lead_id, "confirm": True,
                                            "operator": "root", "reason": "用户行使删除权"})
        self.assertTrue(res.ok, res.to_json())
        data = res.data
        self.assertFalse(data["already"])
        self.assertTrue(data["anchor"])
        self.assertEqual(data["scrubbed"]["lead_creators"], 1)

        lead = self.dao.get_lead(self.lead_id)
        self.assertEqual(lead["nickname"], privacy.REDACTED)
        self.assertEqual(lead["evidence"], privacy.REDACTED)
        self.assertEqual(lead["notes"], privacy.REDACTED)
        self.assertEqual(lead["homepage_url"], privacy.REDACTED)
        self.assertEqual(lead["source_url"], privacy.REDACTED)
        self.assertIsNotNone(lead["forgotten_at"])
        # 骨架保留
        self.assertEqual(lead["creator_id"], "u-300")
        self.assertEqual(lead["platform"], "rss")
        self.assertEqual(lead["qualified"], 1)

        draft = self.dao.get_draft("draft-forget")
        self.assertEqual(draft["content"], privacy.REDACTED)
        self.assertEqual(draft["content_hash"], _sha(CONTENT))
        self.assertEqual(draft["evidence_hash"], _sha(EVIDENCE))
        reply = self.dao.get_reply("rpl-forget")
        self.assertEqual(reply["body"], privacy.REDACTED)
        self.assertEqual(reply["body_hash"], "bh-forget")
        with self.dao.connect() as conn:
            request = dict(conn.execute(
                "SELECT * FROM contact_requests WHERE request_id='req-forget'").fetchone())
            conversion = dict(conn.execute(
                "SELECT * FROM conversions WHERE conversion_id='conv-forget'").fetchone())
            self.assertEqual(request["content"], privacy.REDACTED)
            self.assertEqual(request["content_hash"], _sha(CONTENT))
            self.assertEqual(conversion["note"], privacy.REDACTED)
            self.assertEqual(conversion["amount"], 12000.0)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM lead_events WHERE lead_id=?", (self.lead_id,)
            ).fetchone()[0], 1)
            self.assertEqual(conn.execute(
                "SELECT note FROM contact_events WHERE request_id='req-forget'"
            ).fetchone()[0], privacy.REDACTED)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM privacy_requests WHERE lead_id=? AND action='forget'",
                (self.lead_id,)).fetchone()[0], 1)
            trace = conn.execute(
                "SELECT * FROM v_conversion_trace WHERE conversion_id='conv-forget'"
            ).fetchone()
        self.assertIsNotNone(trace, "事件链与转化 trace 仍可查")
        self.assertEqual(trace["nickname"], privacy.REDACTED)

        audit = auth.AuthStore(self.db).list_audit(action="lead.forget")
        self.assertTrue(audit, "registry 写工具应留审计")

        again = self.reg.call("lead.forget", {"lead_id": self.lead_id, "confirm": True})
        self.assertTrue(again.ok, again.to_json())
        self.assertTrue(again.data["already"])
        with self.dao.connect() as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM privacy_requests WHERE lead_id=?",
                (self.lead_id,)).fetchone()[0], 1)

    def test_strict_mode_requires_admin(self):
        store = auth.AuthStore(self.db)
        store.create("root", "admin", password="rootpass12")
        store.create("bob", "operator", password="bobpass12")
        bob_token, _ = store.issue_token("bob")
        admin_token, _ = store.issue_token("root")

        _, reg_bob = build(self.db, auth_mode="strict", auth_token=bob_token)
        denied = reg_bob.call("lead.forget", {"lead_id": self.lead_id, "confirm": True})
        self.assertFalse(denied.ok)
        self.assertEqual(denied.error["code"], errors.AUTH_DENIED)
        self.assertEqual(self.dao.get_lead(self.lead_id)["nickname"], "张三丰")

        _, reg_admin = build(self.db, auth_mode="strict", auth_token=admin_token)
        allowed = reg_admin.call("lead.forget", {"lead_id": self.lead_id, "confirm": True})
        self.assertTrue(allowed.ok, allowed.to_json())
        self.assertEqual(self.dao.get_lead(self.lead_id)["nickname"], privacy.REDACTED)


def _load_panel():
    spec = importlib.util.spec_from_file_location("demo_panel_privacy",
                                                 ROOT / "demo" / "server.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


PANEL = _load_panel()


class PanelPrivacyTest(unittest.TestCase):
    """面板读出口：默认脱敏；raw=1 只给 admin 且写 privacy.view_raw 审计。"""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db = Path(cls.tmp.name) / "panel-privacy.db"
        cls.dao = DAO(cls.db)
        cls.dao.init_db()
        lead = cls.dao.record_creator(
            platform="rss", creator_id="u-900",
            homepage_url="https://example.com/u/900?utm=1", strategy="A",
            nickname="张三丰", qualified=1, evidence=EVIDENCE,
            source_url="https://example.com/post/9?utm=1", source_id="e-9",
            notes="备注 13800000000")
        cls.lead_id = lead.data["id"]
        cls.dao.create_draft({
            "draft_id": "draft-panel-pii", "lead_id": cls.lead_id,
            "content": CONTENT, "content_hash": _sha(CONTENT),
            "basis": json.dumps(["找品牌设计团队"], ensure_ascii=False),
            "evidence_hash": _sha(EVIDENCE), "model": "stub",
            "prompt_version": "draft-v1", "degraded": 0,
            "checks": json.dumps(["length"]), "created_by": "tester", "created_at": AT})
        with cls.dao.connect() as conn:
            conn.execute(
                "INSERT INTO contact_requests (request_id, platform, account_id, target_id,"
                " target_type, channel, content_hash, content, state, draft_id)"
                " VALUES ('req-panel-pii', 'rss', 'me@example.com', 'u-900', 'creator',"
                " 'dm', ?, ?, 'platform_ack', 'draft-panel-pii')",
                (_sha(CONTENT), CONTENT))
        cls.old_db = PANEL.DB
        cls.old_auth = dict(PANEL.AUTH)
        cls.old_unittest = PANEL._unittest_count
        PANEL.DB = cls.db
        PANEL.AUTH.update({"mode": "strict", "strict": True})
        PANEL._unittest_count = lambda: "0"
        PANEL.Handler.log_message = lambda *a: None
        store = auth.AuthStore(cls.db)
        store.create("root", "admin", password="rootpass12")
        store.create("rita", "reviewer", password="reviewpass1")
        cls.admin_token, _ = store.issue_token("root")
        cls.reviewer_token, _ = store.issue_token("rita")
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), PANEL.Handler)
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        PANEL.DB = cls.old_db
        PANEL.AUTH.clear()
        PANEL.AUTH.update(cls.old_auth)
        PANEL._unittest_count = cls.old_unittest
        cls.tmp.cleanup()

    def get(self, path: str, token: str | None = None):
        headers = {"X-Panel-Token": PANEL.SECURITY["token"]}
        if token:
            headers["X-Operator-Token"] = token
        req = urllib.request.Request(self.base + path, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_snapshot_requires_login_in_strict_mode(self):
        self.assertEqual(self.get("/api/snapshot")[0], 401)

    def test_snapshot_masks_pii_by_default(self):
        code, snap = self.get("/api/snapshot", self.reviewer_token)
        self.assertEqual(code, 200)
        self.assertFalse(snap["raw_view"])
        lead = next(x for x in snap["leads"] if x["id"] == self.lead_id)
        self.assertEqual(lead["nickname"], "张*丰")
        self.assertNotIn("张三丰", json.dumps(snap, ensure_ascii=False))
        self.assertNotIn("13800000000", json.dumps(snap, ensure_ascii=False))
        self.assertNotIn("zhang@example.com", json.dumps(snap, ensure_ascii=False))
        self.assertTrue(lead["evidence"].startswith("我们想找品牌设计团队"))
        self.assertIn("…[len=", lead["evidence"])
        self.assertEqual(lead["homepage_url"], "https://example.com/u/900")
        self.assertEqual(lead["notes"], privacy.mask_text("备注 13800000000"))
        draft = next(d for d in snap["drafts"] if d["draft_id"] == "draft-panel-pii")
        # 第 4 步：列表只给摘要（excerpt），正文按需 /api/draft/<id>
        self.assertNotIn("content", draft)
        self.assertEqual(draft["excerpt"], privacy.mask_text(CONTENT))
        self.assertTrue(draft["has_content"])
        req = next(r for r in snap["contact_requests"]
                   if r["request_id"] == "req-panel-pii")
        self.assertEqual(req["target_id"], privacy.mask_target("u-900"))
        self.assertEqual(req["nickname"], "张*丰")
        self.assertEqual(len(snap["tables"]), 22)
        self.assertIn("retention", snap)

    def test_raw_view_only_for_admin_and_audited(self):
        code, body = self.get("/api/snapshot?raw=1", self.reviewer_token)
        self.assertEqual(code, 403)
        self.assertEqual(body["code"], errors.AUTH_DENIED)

        code, snap = self.get("/api/snapshot?raw=1", self.admin_token)
        self.assertEqual(code, 200)
        self.assertTrue(snap["raw_view"])
        lead = next(x for x in snap["leads"] if x["id"] == self.lead_id)
        self.assertEqual(lead["nickname"], "张三丰")
        self.assertEqual(lead["evidence"], EVIDENCE)

        audit = auth.AuthStore(self.db).list_audit(action="privacy.view_raw")
        self.assertTrue(any(a["operator"] == "root" for a in audit),
                        "未脱敏读取必须写 privacy.view_raw 审计")

    def test_admin_default_view_is_still_masked(self):
        code, snap = self.get("/api/snapshot", self.admin_token)
        self.assertEqual(code, 200)
        self.assertFalse(snap["raw_view"])
        self.assertNotIn("张三丰", json.dumps(snap, ensure_ascii=False))


class Migration009Test(unittest.TestCase):
    def test_upgrade_from_v8_and_idempotent(self):
        from src import dao as dao_module
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            db = tmp / "v8.db"
            sql8 = tmp / "sql8"
            sql8.mkdir()
            for p in sorted((ROOT / "sql").glob("00[1-8]_*.sql")):
                shutil.copy(p, sql8 / p.name)
            old_dir = dao_module.SCHEMA_DIR
            dao_module.SCHEMA_DIR = sql8
            try:
                DAO(db).init_db()
            finally:
                dao_module.SCHEMA_DIR = old_dir
            with DAO(db).connect() as conn:
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 8)
                cols = {c["name"] for c in conn.execute("PRAGMA table_info(lead_creators)")}
                self.assertNotIn("forgotten_at", cols)
                self.assertIsNone(conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='privacy_requests'").fetchone())

            DAO(db).init_db()
            with DAO(db).connect() as conn:
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 10)
                cols = {c["name"] for c in conn.execute("PRAGMA table_info(lead_creators)")}
                self.assertTrue({"forgotten_at", "forgotten_hash"} <= cols)
                self.assertIsNotNone(conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='privacy_requests'").fetchone())
                indexes = {r["name"] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'")}
                self.assertIn("idx_audit_at", indexes)
                self.assertIn("idx_privacy_lead", indexes)
            DAO(db).init_db()  # 幂等
            with DAO(db).connect() as conn:
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 10)


if __name__ == "__main__":
    unittest.main()
