"""L2 平台私信/评论验收：会话闸门、能力矩阵、风控停止、脱敏回执与日报口径。"""
from __future__ import annotations

import itertools
import json
import tempfile
import unittest
from pathlib import Path

from src import errors, guard, router
from src.adapters.platform_write import RelayPlatformAdapter
from src.main import build_stack
from src.result import Result

CONTENT = "您好，看到您在找品牌视觉设计服务，想介绍我们的方案。"
PREPARE = {
    "platform": "douyin", "channel": "dm", "session_ref": "douyin-main-01",
    "signing_ref": "relay-sign-01", "ofb_key_ref": "ofb-ref-01",
    "user_confirmed": True,
}
BASE = {
    "platform": "douyin", "account_id": "acct-01", "target_id": "12345678901",
    "channel": "dm", "content": CONTENT, "target_type": "creator", "authorized": True,
}


class L2PlatformWrite(unittest.TestCase):
    _ids = itertools.count(1)

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.log_root = self.root / "logs"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make(self, **kwargs):
        return build_stack(self.root / f"p{next(self._ids)}.db",
                           log_root=self.log_root, **kwargs)

    def _prepare(self, reg, **overrides) -> Result:
        return reg.call("platform.prepare", dict(PREPARE, **overrides))

    def _contact(self, reg, **overrides):
        pv = reg.call("contact.preview", dict(BASE, **overrides))
        if not pv.ok:
            return pv, None
        cf = reg.call("contact.confirm", {
            "request_id": pv.data["request_id"],
            "content_hash": pv.data["content_hash"]})
        return pv, cf

    # ---- 注册、迁移与能力矩阵 ------------------------------------------

    def test_tools_migration_and_route(self) -> None:
        dao, reg, _ = self._make()
        for name in ("platform.capabilities", "platform.status", "platform.prepare"):
            self.assertIsNotNone(reg.spec(name))
        self.assertEqual(len(reg.names), 41)
        with dao.connect() as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            tables = {r["name"] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertEqual(version, 10)
        self.assertTrue({"platform_sessions", "platform_write_events"} <= tables)
        self.assertEqual(router.route("配置会话池与签名材料")["pack"],
                         "workflows/platform_write.md")
        self.assertIn("Relay", router.load_pack("workflows/platform_write.md"))
        self.assertIn("L2", guard.GUARD_RULES[7][1])
        self.assertIn("L2", guard.GUARD_RULES[8][1])

    def test_capability_matrix_only_lists_supported_combinations(self) -> None:
        _, reg, _ = self._make()
        caps = reg.call("platform.capabilities", {})
        self.assertTrue(caps.ok)
        self.assertEqual(set(caps.data["capability_matrix"]),
                         {"douyin", "xhs", "tiktok"})
        self.assertIn("x", caps.data["unsupported"])
        self.assertIn("登录会话池引用", caps.data["prerequisites"])
        self.assertTrue(guard.L2_CHANNELS <= guard.ENABLED_CHANNELS)
        self.assertTrue(guard.DISABLED_CHANNELS.isdisjoint(guard.ENABLED_CHANNELS))
        self.assertIn("不改走浏览器", caps.data["note"])

    # ---- 会话引用登记闸门 ----------------------------------------------

    def test_prepare_requires_confirmation(self) -> None:
        dao, reg, _ = self._make()
        hit = self._prepare(reg, user_confirmed=False)
        self.assertEqual(hit.error["code"], errors.AUTH_MISSING)
        self.assertEqual(dao.list_platform_sessions(), [])

    def test_unsupported_platform_reports_gap(self) -> None:
        dao, reg, _ = self._make()
        hit = self._prepare(reg, platform="kuaishou")
        self.assertEqual(hit.error["code"], errors.CAPABILITY_MISSING)
        self.assertEqual(dao.list_platform_sessions(), [])

    def test_material_reference_cannot_carry_credentials(self) -> None:
        dao, reg, _ = self._make()
        for bad in ({"signing_ref": "Bearer abc123"},
                    {"session_ref": "cookie=abc"},
                    {"ofb_key_ref": "ofb_key=SECRET"},
                    {"ticket_guard_ref": "x" * 200}):
            with self.subTest(bad=bad):
                hit = self._prepare(reg, **bad)
                self.assertEqual(hit.error["code"], errors.INVALID_PARAMS)
        self.assertEqual(dao.list_platform_sessions(), [])

    def test_prepare_stores_only_reference_names(self) -> None:
        dao, reg, _ = self._make()
        hit = self._prepare(reg)
        self.assertTrue(hit.ok)
        self.assertEqual(hit.data["action"], "inserted")
        rows = dao.list_platform_sessions()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["session_ref"], "douyin-main-01")
        self.assertNotIn(CONTENT, json.dumps(rows, ensure_ascii=False))
        status = reg.call("platform.status", {})
        self.assertTrue(status.ok)
        self.assertEqual(len(status.data["sessions"]), 1)
        self.assertGreaterEqual(len(status.data["events"]), 1)
        self.assertEqual(status.data["disabled_channels"], ["manual"])

    # ---- preflight 缺口分类，不进入提交链 --------------------------------

    def test_preflight_missing_session(self) -> None:
        dao, reg, _ = self._make()
        pv = reg.call("contact.preview", BASE)
        cf = reg.call("contact.confirm", {
            "request_id": pv.data["request_id"],
            "content_hash": pv.data["content_hash"]})
        self.assertFalse(cf.ok)
        self.assertEqual(cf.error["code"], errors.SESSION_REQUIRED)
        self.assertEqual(dao.get_request(pv.data["request_id"])["state"], "authorized")
        gaps = [e for e in dao.list_platform_events("preflight")]
        self.assertTrue(any(e["error_code"] == errors.SESSION_REQUIRED for e in gaps))

    def test_preflight_gap_categories(self) -> None:
        cases = (("signing", errors.SIGNING_MATERIAL_MISSING, "1234500001"),
                 ("ofb_key", errors.CAPABILITY_MISSING, "1234500002"))
        for missing, code, target_id in cases:
            with self.subTest(missing=missing):
                dao, reg, _ = self._make(platform_missing=missing)
                self._prepare(reg)
                pv = reg.call("contact.preview", dict(BASE, target_id=target_id))
                cf = reg.call("contact.confirm", {
                    "request_id": pv.data["request_id"],
                    "content_hash": pv.data["content_hash"]})
                self.assertFalse(cf.ok)
                self.assertEqual(cf.error["code"], code)
                self.assertEqual(dao.get_request(pv.data["request_id"])["state"],
                                 "authorized")

    def test_tiktok_requires_ticket_guard(self) -> None:
        dao, reg, _ = self._make()
        self._prepare(reg, platform="tiktok", session_ref="tiktok-01")
        pv = reg.call("contact.preview", dict(
            BASE, platform="tiktok", target_id="tiktok-uid-01"))
        cf = reg.call("contact.confirm", {
            "request_id": pv.data["request_id"],
            "content_hash": pv.data["content_hash"]})
        self.assertEqual(cf.error["code"], errors.TICKET_GUARD_MISSING)
        # 补齐 ticket-guard 后续接原编号，不换号
        self._prepare(reg, platform="tiktok", session_ref="tiktok-01",
                      ticket_guard_ref="tg-01")
        cf = reg.call("contact.confirm", {
            "request_id": pv.data["request_id"],
            "content_hash": pv.data["content_hash"]})
        self.assertTrue(cf.ok, cf.to_json())
        self.assertEqual(cf.data["state"], "platform_ack")

    def test_bad_douyin_uid_rejected_before_send(self) -> None:
        dao, reg, _ = self._make()
        self._prepare(reg)
        pv = reg.call("contact.preview", dict(BASE, target_id="MS4wLjABAAAA-nick"))
        cf = reg.call("contact.confirm", {
            "request_id": pv.data["request_id"],
            "content_hash": pv.data["content_hash"]})
        self.assertEqual(cf.error["code"], errors.INVALID_PARAMS)
        self.assertEqual(len(dao.list_platform_events("send")), 0)

    # ---- 端到端与状态机 ------------------------------------------------

    def test_end_to_end_l2_contact(self) -> None:
        dao, reg, _ = self._make()
        self._prepare(reg)
        pv, cf = self._contact(reg)
        self.assertTrue(pv.ok)
        self.assertEqual(pv.data["state"], "authorized")
        self.assertIsNone(pv.data["receipt_path"])
        self.assertTrue(cf.ok, cf.to_json())
        self.assertEqual(cf.data["state"], "platform_ack")
        self.assertEqual(cf.data["evidence_level"], "platform-ack")
        receipt = Path(cf.data["receipt_path"]).read_text(encoding="utf-8")
        self.assertNotIn(CONTENT, receipt)
        self.assertIn("不代表送达", receipt)
        events = dao.list_platform_events("send")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["outcome"], "accepted")
        self.assertIsNone(events[0]["error_code"])
        self.assertEqual(dao.count_schedules(), 0)
        self.assertEqual(dao.list_verifications(), [])
        self.assertEqual(dao.list_follow_ups(), [])

    def test_platform_ack_cannot_mark_replied(self) -> None:
        dao, reg, _ = self._make()
        self._prepare(reg)
        pv, cf = self._contact(reg)
        marked = dao.mark_post_replied(
            platform="douyin", post_url="https://fake.example.com/p/7001",
            strategy="B", request_id=pv.data["request_id"])
        self.assertEqual(marked.error["code"], errors.INVALID_PARAMS)

    # ---- 风控停止：验证码 / 限频 / 账号异常 -----------------------------

    def test_risk_outcomes_stop_and_report_codes(self) -> None:
        cases = [
            ("captcha", errors.CAPTCHA_REQUIRED),
            ("rate_limited", errors.RATE_LIMITED),
            ("account_restricted", errors.ACCOUNT_RESTRICTED),
            ("connection_error", errors.CONNECTION_ERROR),
            ("relay_error", errors.RELAY_ERROR),
            ("quota_exhausted", errors.QUOTA_EXHAUSTED),
            ("no_permission", errors.NO_PERMISSION),
            ("login_required", errors.LOGIN_REQUIRED),
        ]
        for outcome, code in cases:
            with self.subTest(outcome=outcome):
                dao, reg, _ = self._make(platform_outcome=outcome)
                self._prepare(reg)
                pv, cf = self._contact(reg, target_id=f"9000{cases.index((outcome, code))}01")
                self.assertTrue(cf.ok, cf.to_json())
                self.assertEqual(cf.data["state"], "unknown")
                self.assertEqual(dao.get_request(pv.data["request_id"])["error_code"], code)
                again = reg.call("contact.confirm", {
                    "request_id": pv.data["request_id"],
                    "content_hash": pv.data["content_hash"]})
                self.assertFalse(again.ok)
                self.assertEqual(again.error["code"], errors.UNKNOWN_RESULT)
                self.assertEqual(len(dao.list_platform_events("send")), 1)

    def test_rejected_does_not_auto_retry(self) -> None:
        dao, reg, _ = self._make(platform_outcome="rejected")
        self._prepare(reg)
        pv, cf = self._contact(reg, target_id="90009999")
        self.assertEqual(cf.data["state"], "rejected")
        again = reg.call("contact.confirm", {
            "request_id": pv.data["request_id"],
            "content_hash": pv.data["content_hash"]})
        self.assertEqual(again.error["code"], errors.DUPLICATE)

    # ---- 外部适配器与日报 ----------------------------------------------

    def test_relay_adapter_reports_gaps_without_local_signing(self) -> None:
        adapter = RelayPlatformAdapter(env={})
        check = adapter.check_session(
            {"session_ref": "sess-1", "signing_ref": "sign-1"},
            platform="douyin", channel="dm")
        self.assertFalse(check.ok)
        self.assertEqual(check.error["code"], errors.CAPABILITY_MISSING)
        self.assertIn("不切本地签名", check.error["message"])
        checker = RelayPlatformAdapter(env={
            "OFB_KEY": "value", "XIAOBEI_RELAY_URL": "http://relay.invalid",
            "XIAOBEI_PLATFORM_API": "http://api.invalid"})
        ready = checker.check_session(
            {"session_ref": "sess-1", "signing_ref": "sign-1"},
            platform="tiktok", channel="dm")
        self.assertEqual(ready.error["code"], errors.TICKET_GUARD_MISSING)

    def test_daily_report_has_l2_section(self) -> None:
        dao, reg, _ = self._make()
        self._prepare(reg)
        self._contact(reg)
        from src import daily_report
        day = dao.list_platform_events("send")[0]["created_at"][:10]
        result = reg.call("report.daily", {"date": day})
        self.assertTrue(result.ok, result.to_json())
        text = Path(result.data["md_path"]).read_text(encoding="utf-8")
        self.assertIn("五、L2 平台写操作", text)
        self.assertIn("不代表送达", text)
        self.assertIn("不自动解验证码", text)
        self.assertIn("SIGNING_MATERIAL_MISSING", text)
        self.assertIn("accepted", text)
        snapshot = result.data["snapshot"]["platform_write"]
        self.assertEqual(snapshot["sessions"], 1)
        self.assertEqual(snapshot["sends"], 1)
        self.assertEqual(snapshot["by_channel"].get("dm"), 1)
        self.assertEqual(snapshot["by_outcome"].get("accepted"), 1)


if __name__ == "__main__":
    unittest.main()
