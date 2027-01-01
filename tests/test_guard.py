"""方案 §8 护栏断言：#2 / #6 在 P0 可执行，#1 / #4 / #6(replied) 由 P2 状态机承接。"""
from __future__ import annotations

import unittest

from src import errors, guard

BASE = {
    "platform": "fake",
    "creator_id": "10001",
    "homepage_url": "https://fake.example.com/u/10001",
    "strategy": "A",
    "qualified": 1,
}


class GuardRules(unittest.TestCase):
    def assert_guard(self, code: str, **overrides) -> None:
        with self.assertRaises(guard.GuardError) as ctx:
            guard.assert_recordable_creator(**dict(BASE, **overrides))
        self.assertEqual(ctx.exception.code, code)

    def test_missing_stable_id_rejected(self) -> None:
        # #2 缺稳定 ID → 报告「待核实」，不写库
        self.assert_guard(errors.INVALID_PARAMS, creator_id="")

    def test_short_link_as_id_rejected(self) -> None:
        self.assert_guard(errors.INVALID_PARAMS, creator_id="https://fake.example.com/u/10001")

    def test_nickname_as_id_rejected(self) -> None:
        self.assert_guard(errors.INVALID_PARAMS, creator_id="设计 阿岚")

    def test_fake_homepage_rejected(self) -> None:
        self.assert_guard(errors.INVALID_PARAMS, homepage_url="主页待核实")

    def test_bad_strategy_rejected(self) -> None:
        self.assert_guard(errors.INVALID_PARAMS, strategy="C")

    def test_fabricated_source_rejected(self) -> None:
        # #6 来源链接要么真实，要么 NULL
        self.assert_guard(errors.INVALID_PARAMS, source_url="大概是某条帖子")

    def test_no_fabricated_source(self) -> None:
        # 私信或邮件没有真实来源帖子时不得编造帖子 URL
        with self.assertRaises(guard.GuardError):
            guard.assert_no_fabricated_source("https://fake.example.com/p/7001", False)
        guard.assert_no_fabricated_source(None, False)

    def test_declared_source_needs_valid_url(self) -> None:
        with self.assertRaises(guard.GuardError):
            guard.assert_no_fabricated_source(None, True)
        guard.assert_no_fabricated_source("https://fake.example.com/p/7001", True)

    def test_rules_registered(self) -> None:
        self.assertEqual(len(guard.GUARD_RULES), 10)
        self.assertIn("P0", [phase for _, phase in guard.GUARD_RULES.values()])


class P2StateMachineRules(unittest.TestCase):
    def assert_guard(self, code: str, fn, *args) -> None:
        with self.assertRaises(guard.GuardError) as ctx:
            fn(*args)
        self.assertEqual(ctx.exception.code, code)

    def test_valid_transitions(self) -> None:
        # #1 状态只按状态机链推进
        for src, dst in (("preview", "authorized"), ("authorized", "preparing"),
                         ("preparing", "prepared"), ("prepared", "submitting"),
                         ("submitting", "platform_ack"), ("platform_ack", "business_response"),
                         ("business_response", "user_confirmed")):
            self.assertTrue(guard.can_transition(src, dst))
            guard.assert_transition(src, dst)

    def test_no_jump_or_rollback(self) -> None:
        self.assertFalse(guard.can_transition("platform_ack", "user_confirmed"))
        self.assertFalse(guard.can_transition("unknown", "platform_ack"))
        self.assertFalse(guard.can_transition("submitting", "preview"))
        self.assert_guard(errors.INVALID_PARAMS, guard.assert_transition,
                          "platform_ack", "user_confirmed")

    def test_resend_stopped(self) -> None:
        # #4 unknown / submitting 停止重发
        for state in ("submitting", "unknown"):
            self.assert_guard(errors.UNKNOWN_RESULT, guard.assert_no_resend, state)
        for state in ("platform_ack", "rejected", "user_confirmed"):
            self.assert_guard(errors.DUPLICATE, guard.assert_no_resend, state)
        guard.assert_no_resend("prepared")

    def test_evidence_level_is_state_derived(self) -> None:
        self.assertEqual(guard.EVIDENCE_BY_STATE["platform_ack"], "platform-ack")
        self.assertEqual(guard.EVIDENCE_BY_STATE["business_response"], "business-response")
        self.assertEqual(guard.EVIDENCE_BY_STATE["user_confirmed"], "user-confirmed-app")
        for state in ("preview", "authorized", "submitting", "unknown", "rejected"):
            self.assertEqual(guard.EVIDENCE_BY_STATE[state], "none")

    def test_replied_only_on_user_confirmed(self) -> None:
        # #6 受理 ≠ 送达；platform_ack 不得标 replied=1
        for state in ("preview", "unknown", "rejected", "platform_ack", "business_response"):
            self.assert_guard(errors.INVALID_PARAMS, guard.assert_replied_allowed, state)
        guard.assert_replied_allowed("user_confirmed")

    def test_l2_channels_enabled_and_manual_disabled(self) -> None:
        for channel in ("dm", "comment", "email"):
            guard.assert_channel_enabled(channel)
        self.assert_guard(errors.CAPABILITY_MISSING,
                          guard.assert_channel_enabled, "manual")

    def test_l2_platform_write_guards(self) -> None:
        guard.assert_platform_write_scope("douyin", "dm")
        guard.assert_platform_write_scope("douyin", "comment")
        guard.assert_platform_write_scope("tiktok", "dm")
        for platform, channel in (("kuaishou", "dm"), ("x", "dm"), ("xhs", "comment")):
            self.assert_guard(errors.CAPABILITY_MISSING,
                              guard.assert_platform_write_scope, platform, channel)
        guard.assert_platform_target(platform="douyin", channel="dm", target_id="12345678901")
        for bad in ("MS4wLjABAAAA-nick", "https://example.com/u/1", "昵称 工作室"):
            self.assert_guard(errors.INVALID_PARAMS,
                              lambda b=bad: guard.assert_platform_target(
                                  platform="douyin", channel="dm", target_id=b))
        guard.assert_session_materials({"session_ref": "sess-1", "signing_ref": "sign-1"})
        self.assert_guard(errors.SESSION_REQUIRED,
                          guard.assert_session_materials, {"session_ref": ""})
        for bad in ({"session_ref": "sess-1", "cookie": "x"},
                    {"session_ref": "Bearer abc"}):
            self.assert_guard(errors.INVALID_PARAMS, guard.assert_session_materials, bad)
        self.assert_guard(errors.AUTH_MISSING,
                          guard.assert_platform_session_confirmed, False)
        self.assert_guard(errors.CAPTCHA_REQUIRED, guard.assert_no_auto_retry, "captcha")
        self.assert_guard(errors.RATE_LIMITED, guard.assert_no_auto_retry, "rate_limited")
        guard.assert_no_auto_retry("accepted")

    def test_p3_follow_up_boundaries(self) -> None:
        # #5：跟进记录须显式且带明确目标/到期/理由，不塞原始回包
        guard.assert_follow_up_recordable(target_id="lead-1", due_at="2026-12-29 09:00",
                                          reason="客户说明天再买")
        for kwargs in ({"target_id": ""}, {"due_at": "明天"}, {"reason": "  "},
                       {"reason": "x" * 201}, {"reason": "a\nb"}):
            payload = {"target_id": "lead-1", "due_at": "2026-12-29", "reason": "再联系"}
            payload.update(kwargs)
            with self.assertRaises(guard.GuardError):
                guard.assert_follow_up_recordable(**payload)
        self.assert_guard(errors.INVALID_PARAMS, guard.assert_follow_up_resolve, "pending")
        guard.assert_follow_up_resolve("done")
        guard.assert_follow_up_resolve("cancelled")

    def test_p3_date_parsing(self) -> None:
        self.assertEqual(guard.parse_date("2026-12-28"), "2026-12-28")
        self.assertEqual(guard.parse_when("2026-12-28 09:00").hour, 9)
        for bad in ("2026/12/28", "明天", ""):
            with self.assertRaises(guard.GuardError):
                guard.parse_when(bad)

    def test_p9_verification_guards(self) -> None:
        # #9：额度未确认不编造数值；安装须明确同意；主体须为已确认法律主体
        brief = {"source_url": guard.TYC_QUOTA_URL, "install_url": guard.TYC_INSTALL_URL,
                 "confirmed": False}
        guard.assert_quota_brief(brief)
        self.assert_guard(errors.INVALID_PARAMS, guard.assert_quota_brief,
                          dict(brief, daily_free=100))
        self.assert_guard(errors.AUTH_MISSING, guard.assert_install_consent, False)
        guard.assert_install_consent(True)
        guard.assert_verification_subject("某某科技有限公司")
        guard.assert_verification_subject("91110108MA01X1234A")
        with self.assertRaises(guard.GuardError):
            guard.assert_verification_subject("阿岚设计工作室")
        guard.assert_verify_dimension("risk")
        guard.assert_head_limited(80)
        self.assert_guard(errors.INVALID_PARAMS, guard.assert_head_limited, 201)
        guard.assert_unfinished_reason("quota_exhausted")
        self.assert_guard(errors.INVALID_PARAMS, guard.assert_unfinished_reason, "verified")


if __name__ == "__main__":
    unittest.main()
