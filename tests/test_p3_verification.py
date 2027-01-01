"""#9 企业核验验收：额度展示、安装同意闸门、登录、未完成口径与留痕。"""
from __future__ import annotations

import itertools
import tempfile
import unittest
from pathlib import Path

from src import errors, guard, router
from src.adapters.fake import FakeReadAdapter
from src.adapters.verification import FakeVerificationAdapter, TycCliAdapter
from src.dao import DAO
from src.registry import build_registry
from src.workflows.verification import Verification

COMPANY = "某某科技有限公司"
CREDIT_CODE = "91110108MA01X1234A"


class P3Verification(unittest.TestCase):
    _ids = itertools.count(1)

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make(self, **adapter_kwargs):
        dao = DAO(self.root / f"v{next(self._ids)}.db")
        dao.init_db()
        adapter = FakeVerificationAdapter(**adapter_kwargs)
        verification = Verification(dao, adapter, log_root=self.root / "logs")
        reg = build_registry(dao, FakeReadAdapter(), verification=verification)
        return dao, reg, adapter

    # ---- 注册与路由 ----

    def test_tools_and_route(self) -> None:
        _, reg, _ = self._make()
        for name in ("verify.quote", "verify.install", "verify.login",
                     "verify.query", "verify.status"):
            self.assertIsNotNone(reg.spec(name))
        self.assertEqual(len(reg.names), 41)
        self.assertEqual(router.route("做一次企业核验")["pack"], "workflows/verification.md")
        self.assertIn("Verification", router.load_pack("workflows/verification.md"))
        self.assertIn("已启用", guard.GUARD_RULES[9][1])

    # ---- 额度展示与安装闸门 ----

    def test_quote_shows_quota_only_when_uninstalled(self) -> None:
        dao, reg, _ = self._make()
        qt = reg.call("verify.quote", {})
        self.assertTrue(qt.ok)
        self.assertEqual(qt.data["phase"], "quota_shown")
        brief = qt.data["brief"]
        self.assertEqual(brief["source_url"], guard.TYC_QUOTA_URL)
        self.assertEqual(brief["install_url"], guard.TYC_INSTALL_URL)
        self.assertFalse(brief["confirmed"])
        self.assertNotIn("quota_text", brief)
        self.assertEqual([e["detail"] for e in dao.list_verification_events("quote")],
                         ["quota-shown-uninstalled"])

        dao2, reg2, _ = self._make(installed=True)
        skip = reg2.call("verify.quote", {})
        self.assertEqual(skip.data["phase"], "ready")
        self.assertFalse(skip.data["quota_shown"])
        self.assertEqual(dao2.list_verification_events("quote")[0]["detail"],
                         "installed-skip-quota")

    def test_install_requires_quote_then_consent(self) -> None:
        _, reg, adapter = self._make()
        early = reg.call("verify.install", {"user_confirmed": True})
        self.assertFalse(early.ok)
        self.assertEqual(early.error["code"], errors.AUTH_MISSING)
        reg.call("verify.quote", {})
        decline = reg.call("verify.install", {})
        self.assertTrue(decline.ok)
        self.assertEqual(decline.data["unfinished_reason"], "install_declined")
        self.assertFalse(decline.data["performed"])
        self.assertEqual(adapter.install_calls, 0)
        consent = reg.call("verify.install", {"user_confirmed": True})
        self.assertTrue(consent.ok)
        self.assertEqual(consent.data["command"], list(guard.TYC_INSTALL_CMD))
        self.assertEqual(adapter.install_calls, 1)
        self.assertIn("不代表同意升级会员或购买额度", consent.data["note"])
        again = reg.call("verify.install", {"user_confirmed": True})
        self.assertTrue(again.data["already_installed"])
        self.assertEqual(adapter.install_calls, 1)

    def test_quota_brief_rejects_fabricated_numbers(self) -> None:
        base = {"source_url": guard.TYC_QUOTA_URL, "install_url": guard.TYC_INSTALL_URL,
                "confirmed": False}
        guard.assert_quota_brief(dict(base, note="无法确认"))
        with self.assertRaises(guard.GuardError):
            guard.assert_quota_brief(dict(base, daily_free=100))
        with self.assertRaises(guard.GuardError):
            guard.assert_quota_brief(dict(base, quota_text="编造的额度"))
        with self.assertRaises(guard.GuardError):
            guard.assert_quota_brief(dict(base, confirmed=True))
        guard.assert_quota_brief(dict(base, confirmed=True, quota_text="实测额度说明"))

    # ---- 查询口径 ----

    def test_subject_must_be_confirmed_legal_entity(self) -> None:
        _, reg, adapter = self._make(installed=True)
        guard.assert_verification_subject(COMPANY)
        guard.assert_verification_subject(CREDIT_CODE)
        for bad in ("阿岚设计工作室", "abc", "https://example.com/x", "a\nb", ""):
            with self.assertRaises(guard.GuardError):
                guard.assert_verification_subject(bad)
        r = reg.call("verify.query", {"company": "阿岚设计工作室"})
        self.assertTrue(r.ok)
        self.assertEqual(r.data["unfinished_reason"], "subject_unclear")
        self.assertEqual(adapter.query_calls, 0)
        self.assertIn("不算核验成功", r.data["note"])

    def test_query_dimension_head_validation(self) -> None:
        _, reg, _ = self._make(installed=True)
        for payload in ({"company": COMPANY, "dimension": "all"},
                        {"company": COMPANY, "head": 0},
                        {"company": COMPANY, "head": 201},
                        {"company": "https://example.com/x"}):
            self.assertEqual(reg.call("verify.query", payload).error["code"],
                             errors.INVALID_PARAMS)

    def test_success_and_reuse(self) -> None:
        dao, reg, adapter = self._make(installed=True)
        ok = reg.call("verify.query", {"company": COMPANY})
        self.assertTrue(ok.ok, ok.to_json())
        self.assertEqual(ok.data["status"], "ok")
        record = ok.data["record"]
        self.assertEqual(record["status"], "ok")
        self.assertEqual(record["credit_code"], CREDIT_CODE)
        self.assertIn("registration-info", record["command"])
        self.assertEqual(record["head_limited"], 1)
        self.assertTrue(ok.data["head_limited"])
        self.assertTrue(Path(ok.data["log_path"]).exists())
        self.assertNotIn("存续（假数据）", Path(ok.data["log_path"]).read_text(encoding="utf-8"))
        again = reg.call("verify.query", {"company": COMPANY})
        self.assertEqual(again.data["action"], "existing")
        self.assertEqual(adapter.query_calls, 1)     # 不重复消耗额度
        self.assertEqual(len(dao.list_verifications()), 1)
        self.assertEqual(len(dao.list_verification_events("query")), 1)

    def test_unfinished_reasons_are_distinct(self) -> None:
        for outcome, reason in (
            ("no_data", "no_data"), ("no_permission", "no_permission"),
            ("quota_exhausted", "quota_exhausted"), ("login_required", "login_required"),
        ):
            dao, reg, _ = self._make(installed=True, outcome=outcome)
            r = reg.call("verify.query", {"company": COMPANY})
            self.assertTrue(r.ok)
            self.assertEqual(r.data["status"], "unfinished")
            self.assertEqual(r.data["unfinished_reason"], reason)
            self.assertIn("不算核验成功", r.data["note"])
            self.assertEqual(dao.get_verification(COMPANY, "registration")["status"],
                             "unfinished")
        dao, reg, _ = self._make()
        self.assertEqual(reg.call("verify.query", {"company": COMPANY}).data[
            "unfinished_reason"], "not_installed")

    def test_recoverable_unfinished_can_retry(self) -> None:
        dao, reg, adapter = self._make(installed=True, outcome="no_data")
        first = reg.call("verify.query", {"company": COMPANY})
        self.assertEqual(first.data["unfinished_reason"], "no_data")
        adapter.outcome = "ok"      # 条件恢复后重试
        second = reg.call("verify.query", {"company": COMPANY})
        self.assertTrue(second.ok)
        self.assertEqual(second.data["status"], "ok")
        self.assertEqual(dao.get_verification(COMPANY, "registration")["status"], "ok")
        self.assertEqual(len(dao.list_verifications()), 1)

    def test_fake_installed_state_recovers_across_processes(self) -> None:
        dao, reg, _ = self._make()
        reg.call("verify.quote", {})
        reg.call("verify.install", {"user_confirmed": True})
        fresh = FakeVerificationAdapter()      # 模拟新进程：无内存态，绑定同一 DB
        reg2 = build_registry(dao, FakeReadAdapter(),
                              verification=Verification(dao, fresh,
                                                        log_root=self.root / "logs2"))
        self.assertTrue(reg2.call("verify.status", {}).data["installed"])
        self.assertEqual(reg2.call("verify.query", {"company": COMPANY}).data["status"], "ok")

    def test_reason_whitelist(self) -> None:
        guard.assert_unfinished_reason("no_data")
        with self.assertRaises(guard.GuardError):
            guard.assert_unfinished_reason("verified")
        self.assertEqual(guard.VERIFY_DIMENSIONS, frozenset({"registration", "risk"}))
        with self.assertRaises(guard.GuardError):
            guard.assert_head_limited(201)

    # ---- 登录、状态、日报 ----

    def test_login_gate_and_resume(self) -> None:
        _, reg, adapter = self._make()
        self.assertEqual(reg.call("verify.login", {}).data["status"], "unfinished")
        self.assertEqual(adapter.login_calls, 0)
        reg.call("verify.quote", {})
        reg.call("verify.install", {"user_confirmed": True})
        lg = reg.call("verify.login", {})
        self.assertEqual(lg.data["status"], "authorization_required")
        self.assertEqual(lg.data["resume_cmd"], "tyc login --resume")
        self.assertIn("不手工复制 token", lg.data["note"])
        self.assertEqual(reg.call("verify.login", {"resume": True}).data["status"], "resumed")

    def test_status_is_local_only(self) -> None:
        dao, reg, _ = self._make(installed=True)
        reg.call("verify.query", {"company": COMPANY})
        st = reg.call("verify.status", {})
        self.assertTrue(st.ok)
        self.assertTrue(st.data["installed"])
        self.assertEqual(len(st.data["records"]), 1)
        self.assertGreaterEqual(len(st.data["events"]), 1)
        self.assertIn("install_declined", st.data["unfinished_reasons"])
        self.assertEqual(dao.count_schedules(), 0)

    def test_daily_report_has_verification_section(self) -> None:
        from src import daily_report
        dao, reg, _ = self._make(installed=True)
        reg.call("verify.query", {"company": "品牌名工作室"})     # subject_unclear
        result = daily_report.write_daily(dao, date="2026-12-28",
                                          root=self.root / "reports")
        text = Path(result.data["md_path"]).read_text(encoding="utf-8")
        self.assertIn("四、企业核验", text)
        self.assertIn("未完成一律不算核验成功", text)
        self.assertIn("subject_unclear", text)
        self.assertIn("闸门事件", text)
        self.assertNotIn("install_declined：0", text)
        self.assertNotIn("核验通过", text)

    def test_migration_003(self) -> None:
        dao, _, _ = self._make()
        with dao.connect() as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            tables = {r["name"] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertEqual(version, 10)
        self.assertTrue({"verification_records", "verification_events"} <= tables)
        self.assertTrue({"platform_sessions", "platform_write_events"} <= tables)

    def test_cli_adapter_does_not_fabricate_quota(self) -> None:
        adapter = TycCliAdapter(raw_root=self.root / "raw")
        brief = adapter.quota_brief().data
        self.assertFalse(brief["confirmed"])
        self.assertEqual(brief["source_url"], guard.TYC_QUOTA_URL)
        self.assertNotIn("quota_text", brief)
        self.assertFalse(adapter.install(user_confirmed=False).ok)
        self.assertEqual(adapter.install(user_confirmed=False).error["code"],
                         errors.AUTH_MISSING)


if __name__ == "__main__":
    unittest.main()
