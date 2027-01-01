"""P2 验收：联络状态机、证据分级、幂等闸门、L1 邮件通道与脱敏回执。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from src import errors
from src.adapters.email import EmailChannel
from src.adapters.fake import FakeReadAdapter
from src.dao import DAO
from src.registry import build_registry
from src.workflows.interaction import Interaction

CONTENT = "您好，看到您在找品牌视觉设计服务，想介绍我们的方案。"
POST_URL = "https://fake.example.com/p/7001"
BASE = {
    "platform": "fake",
    "account_id": "me@example.com",
    "target_id": "ops@example.com",
    "channel": "email",
    "content": CONTENT,
    "target_type": "email",
    "authorized": True,
}


class P2Interaction(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.log_root = self.root / "logs"
        self.dao = DAO(self.root / "lead.db")
        self.dao.init_db()
        self.reg = self._build("accepted")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _build(self, outcome: str, dao: DAO | None = None):
        dao = dao or self.dao
        inter = Interaction(
            dao, {"email": EmailChannel(receipt_root=self.log_root, outcome=outcome)},
            log_root=self.log_root,
        )
        return build_registry(dao, FakeReadAdapter(), interaction=inter)

    def _preview(self, **overrides):
        return self.reg.call("contact.preview", dict(BASE, **overrides))

    def _confirm(self, preview, reg=None, **overrides):
        payload = {"request_id": preview.data["request_id"],
                   "content_hash": preview.data["content_hash"]}
        payload.update(overrides)
        return (reg or self.reg).call("contact.confirm", payload)

    def _request_count(self) -> int:
        with self.dao.connect() as conn:
            return conn.execute("SELECT COUNT(*) AS n FROM contact_requests").fetchone()["n"]

    # ---- 正向 ----

    def test_preview_never_sends(self) -> None:
        pv = self._preview()
        self.assertTrue(pv.ok, pv.to_json())
        self.assertEqual(pv.data["state"], "authorized")
        self.assertIsNone(pv.data["receipt_path"])
        self.assertEqual(self.dao.get_request(pv.data["request_id"])["evidence_level"], "none")

    def test_end_to_end_email_contact_with_receipt(self) -> None:
        pv = self._preview()
        cf = self._confirm(pv)
        self.assertTrue(cf.ok, cf.to_json())
        self.assertEqual(cf.data["state"], "platform_ack")
        self.assertEqual(cf.data["evidence_level"], "platform-ack")
        path = Path(cf.data["receipt_path"])
        self.assertTrue(path.exists())
        receipt = json.loads(path.read_text(encoding="utf-8"))
        self.assertTrue(receipt["accepted"])
        self.assertNotIn(CONTENT, path.read_text(encoding="utf-8"))  # #10 回执脱敏
        status = self.reg.call("contact.status", {"request_id": pv.data["request_id"]})
        self.assertEqual(status.data["state"], "platform_ack")
        self.assertEqual(status.data["receipt_path"], cf.data["receipt_path"])

    def test_stable_request_id_and_preview_idempotency(self) -> None:
        a = self._preview()
        b = self._preview()
        self.assertEqual(a.data["request_id"], b.data["request_id"])
        self.assertEqual(b.data["action"], "existing")
        self.assertEqual(self._request_count(), 1)

    def test_prepare_chain_states_visible_via_status(self) -> None:
        pv = self._preview()
        self._confirm(pv)
        row = self.dao.get_request(pv.data["request_id"])
        self.assertIsNotNone(row["submitted_at"])
        self.assertIsNotNone(row["authorized_at"])

    # ---- 反向（§10 必测）----

    def test_tampered_content_returns_preview_mismatch(self) -> None:
        pv = self._preview()
        bad = self._confirm(pv, content_hash="0" * 64)
        self.assertFalse(bad.ok)
        self.assertEqual(bad.error["code"], errors.PREVIEW_MISMATCH)
        self.assertEqual(self.dao.get_request(pv.data["request_id"])["state"], "authorized")

    def test_missing_authorization_returns_auth_missing(self) -> None:
        pv = self._preview(authorized=False)
        self.assertEqual(pv.data["state"], "preview")
        noauth = self._confirm(pv)
        self.assertEqual(noauth.error["code"], errors.AUTH_MISSING)

    def test_unknown_result_stops_resend(self) -> None:
        reg = self._build("unknown")
        pv = reg.call("contact.preview", BASE)
        cf = self._confirm(pv, reg=reg)
        self.assertEqual(cf.data["state"], "unknown")
        self.assertTrue(Path(cf.data["receipt_path"]).exists())
        again = self._confirm(pv, reg=reg)
        self.assertEqual(again.error["code"], errors.UNKNOWN_RESULT)
        self.assertEqual(self._request_count(), 1)

    def test_new_request_id_cannot_bypass_unknown(self) -> None:
        reg = self._build("unknown")
        pv = reg.call("contact.preview", BASE)
        self._confirm(pv, reg=reg)
        bypass = reg.call("contact.preview", dict(BASE, content="换个内容再发一次"))
        self.assertFalse(bypass.ok)
        self.assertEqual(bypass.error["code"], errors.DUPLICATE)
        self.assertEqual(self._request_count(), 1)

    def test_duplicate_confirm_rejected(self) -> None:
        pv = self._preview()
        self._confirm(pv)
        again = self._confirm(pv)
        self.assertEqual(again.error["code"], errors.DUPLICATE)

    def test_platform_ack_does_not_set_replied(self) -> None:
        self.reg.call("lead.record_post", {"platform": "fake", "post_url": POST_URL,
                                          "strategy": "B"})
        pv = self._preview()
        self._confirm(pv)
        rid = pv.data["request_id"]
        key = {"platform": "fake", "post_url": POST_URL, "strategy": "B", "request_id": rid}
        denied = self.dao.mark_post_replied(**key)
        self.assertFalse(denied.ok)
        self.assertEqual(denied.error["code"], errors.INVALID_PARAMS)
        # 只有用户核实结案才允许
        self.assertTrue(self.dao.set_state(rid, "business_response").ok)
        self.assertTrue(self.dao.set_state(rid, "user_confirmed").ok)
        self.assertEqual(self.dao.get_request(rid)["evidence_level"], "user-confirmed-app")
        allowed = self.dao.mark_post_replied(**key)
        self.assertTrue(allowed.ok, allowed.to_json())
        self.assertEqual(allowed.data["replied"], 1)

    def test_unassembled_l2_adapter_reports_capability_gap(self) -> None:
        # 本用例只装配 L1 email；L2 已启用但需显式挂适配层，缺适配器按 #7 报缺口
        for channel in ("dm", "comment"):
            hit = self._preview(channel=channel)
            self.assertFalse(hit.ok)
            self.assertEqual(hit.error["code"], errors.CAPABILITY_MISSING)
        self.assertEqual(self._request_count(), 0)

    def test_no_fabricated_source_url(self) -> None:
        bad = self._preview(source_url=POST_URL)
        self.assertEqual(bad.error["code"], errors.INVALID_PARAMS)
        missing = self._preview(has_real_source=True)
        self.assertEqual(missing.error["code"], errors.INVALID_PARAMS)
        ok = self._preview(has_real_source=True, source_url=POST_URL)
        self.assertTrue(ok.ok, ok.to_json())
        self.assertEqual(self.dao.get_request(ok.data["request_id"])["source_url"], POST_URL)

    def test_captcha_stops_without_auto_solving(self) -> None:
        reg = self._build("captcha")
        pv = reg.call("contact.preview", BASE)
        cf = self._confirm(pv, reg=reg)
        self.assertEqual(cf.data["state"], "unknown")
        receipt = json.loads(Path(cf.data["receipt_path"]).read_text(encoding="utf-8"))
        self.assertEqual(receipt["error_code"], errors.CAPTCHA_REQUIRED)
        self.assertEqual(self._request_count(), 1)

    def test_rejected_is_terminal(self) -> None:
        reg = self._build("rejected")
        pv = reg.call("contact.preview", BASE)
        cf = self._confirm(pv, reg=reg)
        self.assertEqual(cf.data["state"], "rejected")
        self.assertEqual(self._confirm(pv, reg=reg).error["code"], errors.DUPLICATE)

    def test_state_machine_rejects_jump(self) -> None:
        pv = self._preview()
        jumped = self.dao.set_state(pv.data["request_id"], "user_confirmed")
        self.assertFalse(jumped.ok)
        self.assertEqual(jumped.error["code"], errors.INVALID_PARAMS)

    def test_contactable_view_excludes_contacted_target(self) -> None:
        self.reg.call("lead.record_creator", {
            "platform": "fake", "creator_id": "ops@example.com",
            "homepage_url": "https://fake.example.com/u/ops", "strategy": "A", "qualified": 1,
        })
        self.assertEqual(len(self.dao.contactable()), 1)
        pv = self._preview()
        self._confirm(pv)
        self.assertEqual(len(self.dao.contactable()), 0)


if __name__ == "__main__":
    unittest.main()
