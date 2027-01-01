"""第 3 步验收：只读 IMAP 回复入口 + `inbound_replies` 保留期。

全离线：用 FakeImapClient 模拟服务器（不触网），IMAP 适配器走标准库 imaplib 契约；
安全口径：只读（readonly + BODY.PEEK）、凭据不入日志/结果/证据、发件人过滤、
reply_id 幂等；保留期只抹超期正文（保留 body_hash 与匹配骨架）。
"""
from __future__ import annotations

import imaplib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path
from unittest import mock

from src import errors, privacy, replies
from src.adapters.fake import FakeReadAdapter
from src.adapters.imap_inbox import (
    ENV_ACCOUNT, ENV_FOLDER, ENV_HOST, ENV_PASSWORD, ENV_PLATFORM, ENV_PORT,
    ENV_SINCE_DAYS, ENV_SSL, ENV_TIMEOUT, ENV_USER, ImapInboxAdapter, parse_message,
)
from src.dao import DAO
from src.main import build_stack, make_inbox_adapter
from src.workflows.reply_conversion import ReplyWorkflow

ROOT = Path(__file__).resolve().parent.parent
TARGET = "ops@example.com"
SECRET = "s3cret-app-password"
EVIDENCE = "我们想找品牌设计团队，需要报价，预算充足，本周尽快，中小企业获客投放独立站"
CONTENT = "您好，看到您在找品牌设计团队，想了解是否方便进一步沟通。"

INBOX_ENV_KEYS = (ENV_HOST, ENV_PORT, ENV_USER, ENV_PASSWORD, ENV_FOLDER, ENV_SSL,
                  ENV_SINCE_DAYS, ENV_TIMEOUT, ENV_ACCOUNT, ENV_PLATFORM,
                  "INBOX_ADAPTER", "INBOX_FILE", "INBOX_IMAP_VERIFY_SSL")


def clean_env(**extra: str) -> dict[str, str]:
    env = dict(os.environ)
    for key in ("LEAD_JUDGE", "READ_ADAPTER", "RSS_FILE", "RSS_FEEDS", "LEAD_DB_PATH",
                "LEAD_LLM_MODEL", "LEAD_LLM_ENDPOINT", "LEAD_LLM_TIMEOUT", *INBOX_ENV_KEYS):
        env.pop(key, None)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.update(extra)
    return env


def run_cli(*args: str, env: dict[str, str] | None = None, timeout: int = 60):
    return subprocess.run(
        [sys.executable, "-m", "src.main", *args], cwd=ROOT,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, env=env or clean_env(),
    )


def build_message(*, sender: str = TARGET, message_id: str | None = "<msg-1@example.com>",
                  body: str | None = "有兴趣，方便聊聊合作方案吗？",
                  html: str | None = None, subject: str = "Re: 合作咨询",
                  date: str | None = "Mon, 28 Dec 2026 10:00:00 +0000",
                  charset: str = "utf-8",
                  attachment: tuple[str, bytes] | None = None) -> bytes:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = "me@example.com"
    msg["Subject"] = subject
    if message_id is not None:
        msg["Message-ID"] = message_id
    if date is not None:
        msg["Date"] = date
    if body is not None:
        if html is not None:
            msg.set_content(body, charset=charset)
            msg.add_alternative(html, subtype="html", charset=charset)
        else:
            msg.set_content(body, charset=charset)
    elif html is not None:
        msg.set_content(html, subtype="html", charset=charset)
    if attachment is not None:
        msg.add_attachment(attachment[1], maintype="application", subtype="octet-stream",
                           filename=attachment[0])
    return msg.as_bytes()


class FakeImapClient:
    """最小 IMAP 客户端桩：只实现适配器用到的 login/select/uid/logout。"""

    def __init__(self, messages: dict[str, bytes] | None = None, *,
                 login_raises: BaseException | None = None, login_status: str = "OK",
                 select_status: str = "OK", search_status: str = "OK",
                 fetch_raises_uids: set[str] | None = None) -> None:
        self.messages = dict(messages or {})
        self.login_raises = login_raises
        self.login_status = login_status
        self.select_status = select_status
        self.search_status = search_status
        self.fetch_raises_uids = set(fetch_raises_uids or ())
        self.calls: list[tuple] = []

    def login(self, user: str, password: str):
        self.calls.append(("login", user, password))
        if self.login_raises is not None:
            raise self.login_raises
        return self.login_status, [b"OK"]

    def select(self, folder: str, readonly: bool = False):
        self.calls.append(("select", folder, readonly))
        return self.select_status, [b"1"]

    def uid(self, command: str, *args):
        self.calls.append(("uid", command, *args))
        if command == "search":
            if self.search_status != "OK":
                return self.search_status, [b""]
            payload = " ".join(self.messages.keys()).encode("ascii")
            return "OK", [payload]
        if command == "fetch":
            uid, spec = args
            if uid in self.fetch_raises_uids:
                raise imaplib.IMAP4.error("fetch failed")
            raw = self.messages[uid]
            return "OK", [(f"1 (UID {uid} BODY[] {{{len(raw)}}}".encode("ascii"), raw), b")"]
        return "NO", [b""]

    def logout(self):
        self.calls.append(("logout",))

    def commands(self) -> list[str]:
        out: list[str] = []
        for call in self.calls:
            if call[0] == "uid":
                out.append(str(call[1]))
            else:
                out.append(str(call[0]))
        return out


def make_adapter(client: FakeImapClient, **overrides) -> ImapInboxAdapter:
    kwargs = dict(host="imap.example.com", port=993, user="me@example.com",
                  password=SECRET, ssl=True, folder="INBOX",
                  client_factory=lambda host, port, timeout: client)
    kwargs.update(overrides)
    return ImapInboxAdapter(**kwargs)


# ---------------------------------------------------------------------------
class ParseMessageTest(unittest.TestCase):
    def test_plain_utf8_fields(self):
        raw = build_message(date="Mon, 28 Dec 2026 10:00:00 +0000")
        item, reason = parse_message(raw, uid="7", platform="email",
                                     account_id="me@example.com")
        self.assertIsNone(reason)
        assert item is not None
        self.assertEqual(item["platform"], "email")
        self.assertEqual(item["account_id"], "me@example.com")
        self.assertEqual(item["channel"], "email")
        self.assertEqual(item["external_id"], "<msg-1@example.com>")
        self.assertEqual(item["target_id"], TARGET)
        self.assertIn("方便聊聊合作方案", item["body"])
        self.assertRegex(item["received_at"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
        # 主题不混进正文
        self.assertNotIn("Re: 合作咨询", item["body"])

    def test_multipart_prefers_plain_ignores_attachment_and_html(self):
        raw = build_message(
            body="纯文本正文：有兴趣，可以细聊。",
            html="<p>HTML 正文不应优先</p><script>alert('x')</script>",
            attachment=("secret.txt", b"attachment-secret-content"),
        )
        item, reason = parse_message(raw, uid="8")
        self.assertIsNone(reason)
        assert item is not None
        self.assertIn("纯文本正文", item["body"])
        self.assertNotIn("HTML 正文不应优先", item["body"])
        self.assertNotIn("attachment-secret-content", item["body"])

    def test_gb18030_body_decoded(self):
        raw = build_message(body="我们聊聊合作，报价方便发我。", charset="gb18030")
        item, reason = parse_message(raw, uid="9")
        self.assertIsNone(reason)
        assert item is not None
        self.assertIn("我们聊聊合作", item["body"])

    def test_html_only_fallback_strips_tags(self):
        raw = build_message(body=None, html="<html><head><style>p{color:red}</style></head>"
                                          "<body><p>你好，<b>有兴趣</b>合作。</p>"
                                          "<script>ignore()</script></body></html>")
        item, reason = parse_message(raw, uid="10")
        self.assertIsNone(reason)
        assert item is not None
        self.assertIn("你好", item["body"])
        self.assertIn("有兴趣", item["body"])
        self.assertNotIn("<b>", item["body"])
        self.assertNotIn("ignore()", item["body"])
        self.assertNotIn("color:red", item["body"])

    def test_missing_message_id_uses_uid(self):
        raw = build_message(message_id=None)
        item, reason = parse_message(raw, uid="42")
        self.assertIsNone(reason)
        assert item is not None
        self.assertEqual(item["external_id"], "uid:42")

    def test_overlong_message_id_hashed(self):
        raw = build_message(message_id="<" + ("x" * 300) + "@example.com>")
        item, reason = parse_message(raw, uid="11")
        self.assertIsNone(reason)
        assert item is not None
        self.assertTrue(item["external_id"].startswith("mid:"))
        self.assertLessEqual(len(item["external_id"]), 200)

    def test_missing_sender_is_skipped(self):
        msg = EmailMessage()
        msg["Subject"] = "no sender"
        msg["Message-ID"] = "<x@example.com>"
        msg.set_content("正文")
        raw = msg.as_bytes()
        item, reason = parse_message(raw, uid="12")
        self.assertIsNone(item)
        self.assertEqual(reason, "no_sender")

    def test_empty_body_is_skipped(self):
        raw = build_message(body="   \n  ")
        item, reason = parse_message(raw, uid="13")
        self.assertIsNone(item)
        self.assertEqual(reason, "empty_body")

    def test_long_body_truncated_to_limit(self):
        raw = build_message(body="长" * 5000)
        item, reason = parse_message(raw, uid="14")
        self.assertIsNone(reason)
        assert item is not None
        self.assertLessEqual(len(item["body"]), replies.MAX_BODY_CHARS)
        self.assertTrue(item["body"].endswith("…[截断]"))

    def test_missing_date_leaves_received_at_blank(self):
        raw = build_message(date=None)
        item, reason = parse_message(raw, uid="15")
        self.assertIsNone(reason)
        assert item is not None
        self.assertNotIn("received_at", item)


# ---------------------------------------------------------------------------
class AdapterContractTest(unittest.TestCase):
    def test_poll_is_readonly_and_peek_only(self):
        raw = build_message()
        unknown = build_message(sender="news@other.example", message_id="<n@example.com>",
                                body="促销广告")
        client = FakeImapClient({"101": raw, "102": unknown})
        adapter = make_adapter(client, senders={TARGET})
        result = adapter.poll(limit=50)
        self.assertTrue(result.ok, result.to_json())
        data = result.data
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["scanned"], 2)
        self.assertEqual(data["skipped"], 1)
        self.assertEqual(data["skipped_reasons"], {"sender_filtered": 1})
        self.assertEqual(data["source"], "imap")
        self.assertEqual(data["source_ref"], "imap:INBOX")
        self.assertEqual(result.evidence["source"], "inbox.imap")

        selects = [c for c in client.calls if c[0] == "select"]
        self.assertEqual(selects, [("select", "INBOX", True)], "必须 readonly 打开收件箱")
        fetches = [c for c in client.calls if c[0] == "uid" and c[1] == "fetch"]
        self.assertEqual(len(fetches), 2)
        for call in fetches:
            self.assertEqual(call[3], "(BODY.PEEK[])", "只能用 BODY.PEEK，不能改已读")
        commands = set(client.commands())
        for forbidden in ("store", "expunge", "copy", "close"):
            self.assertNotIn(forbidden, commands)
        self.assertIn("logout", commands)

    def test_search_uses_since_date(self):
        client = FakeImapClient({"1": build_message()})
        adapter = make_adapter(client, senders=None, since_days=7)
        self.assertTrue(adapter.poll().ok)
        search = [c for c in client.calls if c[0] == "uid" and c[1] == "search"][0]
        self.assertIn("SINCE", search)
        self.assertRegex(search[-1], r"^\d{2}-[A-Z][a-z]{2}-\d{4}$")

    def test_limit_takes_latest_uids(self):
        client = FakeImapClient({
            "1": build_message(message_id="<a@example.com>"),
            "2": build_message(message_id="<b@example.com>"),
            "3": build_message(message_id="<c@example.com>"),
        })
        adapter = make_adapter(client, senders=None)
        result = adapter.poll(limit=2)
        self.assertTrue(result.ok, result.to_json())
        self.assertEqual(result.data["scanned"], 2)
        ids = [r["external_id"] for r in result.data["replies"]]
        self.assertEqual(ids, ["<b@example.com>", "<c@example.com>"])
        fetched = [c[2] for c in client.calls if c[0] == "uid" and c[1] == "fetch"]
        self.assertEqual(fetched, ["2", "3"])

    def test_sender_filter_case_insensitive(self):
        client = FakeImapClient({"1": build_message(sender="OPS@Example.COM")})
        adapter = make_adapter(client, senders={"ops@example.com"})
        result = adapter.poll()
        self.assertTrue(result.ok)
        self.assertEqual(result.data["count"], 1)
        self.assertEqual(result.data["replies"][0]["target_id"], "ops@example.com")

    def test_empty_sender_set_filters_everything(self):
        client = FakeImapClient({"1": build_message()})
        adapter = make_adapter(client, senders=set())
        result = adapter.poll()
        self.assertTrue(result.ok)
        self.assertEqual(result.data["count"], 0)
        self.assertEqual(result.data["skipped_reasons"], {"sender_filtered": 1})

    def test_none_senders_means_no_filter(self):
        client = FakeImapClient({
            "1": build_message(sender="a@example.com", message_id="<a@x>"),
            "2": build_message(sender="b@example.com", message_id="<b@x>"),
        })
        adapter = make_adapter(client, senders=None)
        result = adapter.poll()
        self.assertTrue(result.ok)
        self.assertEqual(result.data["count"], 2)

    def test_fetch_failure_skips_single_uid(self):
        client = FakeImapClient({
            "1": build_message(message_id="<ok@x>"),
            "2": build_message(message_id="<bad@x>"),
        }, fetch_raises_uids={"2"})
        adapter = make_adapter(client, senders=None)
        result = adapter.poll()
        self.assertTrue(result.ok, result.to_json())
        self.assertEqual(result.data["count"], 1)
        self.assertEqual(result.data["skipped_reasons"], {"fetch_failed": 1})

    def test_missing_config_lists_env_names_without_secrets(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            adapter = ImapInboxAdapter()
            result = adapter.poll()
        self.assertFalse(result.ok)
        self.assertEqual(result.error["code"], errors.CAPABILITY_MISSING)
        for name in (ENV_HOST, ENV_USER, ENV_PASSWORD):
            self.assertIn(name, result.error["message"])
        self.assertNotIn(SECRET, result.to_json())

    def test_login_failure_masks_password_and_reports_login_required(self):
        client = FakeImapClient(login_raises=imaplib.IMAP4.error(f"auth failed {SECRET}"))
        adapter = make_adapter(client)
        result = adapter.poll()
        self.assertFalse(result.ok)
        self.assertEqual(result.error["code"], errors.LOGIN_REQUIRED)
        self.assertNotIn(SECRET, result.to_json())
        self.assertIn("***", result.error["message"])
        self.assertNotIn(SECRET, repr(adapter))
        self.assertIn("logout", client.commands(), "登录失败也要退出连接")

    def test_login_rejected_status(self):
        client = FakeImapClient(login_status="NO")
        result = make_adapter(client).poll()
        self.assertFalse(result.ok)
        self.assertEqual(result.error["code"], errors.LOGIN_REQUIRED)

    def test_connection_failure(self):
        def boom(host, port, timeout):
            raise OSError("connection refused")
        adapter = make_adapter(FakeImapClient(), client_factory=boom)
        result = adapter.poll()
        self.assertFalse(result.ok)
        self.assertEqual(result.error["code"], errors.CONNECTION_ERROR)
        self.assertIn("OSError", result.error["message"])

    def test_select_failure_is_capability_missing(self):
        client = FakeImapClient(select_status="NO")
        result = make_adapter(client).poll()
        self.assertFalse(result.ok)
        self.assertEqual(result.error["code"], errors.CAPABILITY_MISSING)
        self.assertIn("INBOX", result.error["message"])

    def test_search_failure_is_connection_error(self):
        client = FakeImapClient(search_status="BAD")
        result = make_adapter(client).poll()
        self.assertFalse(result.ok)
        self.assertEqual(result.error["code"], errors.CONNECTION_ERROR)

    def test_fail_with_passthrough(self):
        client = FakeImapClient({"1": build_message()})
        adapter = make_adapter(client, fail_with=errors.RATE_LIMITED)
        result = adapter.poll()
        self.assertFalse(result.ok)
        self.assertEqual(result.error["code"], errors.RATE_LIMITED)
        self.assertEqual(client.calls, [], "注入失败时不得连接")

    def test_env_configuration_parsed(self):
        env = {
            ENV_HOST: "imap.mail.example", ENV_PORT: "993", ENV_USER: "me@example.com",
            ENV_PASSWORD: SECRET, ENV_FOLDER: "Replies", ENV_SSL: "0",
            ENV_SINCE_DAYS: "3", ENV_TIMEOUT: "9", ENV_ACCOUNT: "work@example.com",
            ENV_PLATFORM: "email",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            adapter = ImapInboxAdapter()
        self.assertEqual(adapter.host, "imap.mail.example")
        self.assertEqual(adapter.port, 993)
        self.assertEqual(adapter.folder, "Replies")
        self.assertFalse(adapter.ssl)
        self.assertEqual(adapter.since_days, 3)
        self.assertEqual(adapter.timeout, 9.0)
        self.assertEqual(adapter.account, "work@example.com")
        self.assertEqual(adapter.platform, "email")
        self.assertNotIn(SECRET, repr(adapter))

    def test_make_inbox_adapter_resolves_imap(self):
        adapter = make_inbox_adapter("imap", senders=["A@Example.com"])
        self.assertIsInstance(adapter, ImapInboxAdapter)
        self.assertEqual(adapter.senders, frozenset({"a@example.com"}))
        with mock.patch.dict(os.environ, {"INBOX_ADAPTER": "imap", ENV_HOST: "h",
                                          ENV_USER: "u", ENV_PASSWORD: "p"}):
            env_adapter = make_inbox_adapter()
        self.assertIsInstance(env_adapter, ImapInboxAdapter)


# ---------------------------------------------------------------------------
class WorkflowIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / "step3.db"
        self.reports = self.root / "reports"
        self.logs = self.root / "logs"
        self.inbox = FakeImapClient({
            "501": build_message(message_id="<real@example.com>",
                                 body="有兴趣，可以聊聊合作方案，方便发报价吗？")
        })
        self.adapter = make_adapter(self.inbox, senders={TARGET})
        self.dao, self.reg, _ = build_stack(
            self.db, report_root=self.reports, log_root=self.logs,
            read_adapter=FakeReadAdapter(), inbox_adapter=self.adapter,
            platform_adapter="fake", platform_outcome="accepted")

    def _lead_and_request(self, *, platform: str = "email", target_id: str = TARGET) -> str:
        lead = self.dao.record_creator(
            platform=platform, creator_id=target_id,
            homepage_url=f"https://fake.example.com/u/{target_id}", strategy="A",
            nickname="邮件线索", qualified=1, evidence=EVIDENCE,
            source_url="https://fake.example.com/p/7001", source_id="p-7001")
        self.assertTrue(lead.ok, lead.to_json())
        preview = self.reg.call("contact.preview", {
            "platform": platform, "account_id": "me@example.com",
            "target_id": target_id, "channel": "email", "content": CONTENT,
            "target_type": "email", "authorized": True,
        })
        self.assertTrue(preview.ok, preview.to_json())
        confirmed = self.reg.call("contact.confirm", {
            "request_id": preview.data["request_id"],
            "content_hash": preview.data["content_hash"]})
        self.assertTrue(confirmed.ok, confirmed.to_json())
        self.assertEqual(confirmed.data["state"], "platform_ack")
        return preview.data["request_id"]

    def test_poll_advances_request_and_is_idempotent(self):
        request_id = self._lead_and_request()
        self.assertEqual(self.dao.reply_targets(), [TARGET])
        first = self.reg.call("reply.poll", {"operator": "imap-test"})
        self.assertTrue(first.ok, first.to_json())
        self.assertEqual(first.data["polled"], 1)
        self.assertEqual(first.data["inserted"], 1)
        self.assertEqual(first.data["advanced"], 1)
        self.assertEqual(first.data["ambiguous"], 0)
        self.assertEqual(first.data["unmatched"], 0)
        item = first.data["items"][0]
        self.assertEqual(item["match_status"], "matched")
        self.assertEqual(item["request_id"], request_id)
        self.assertEqual(item["lead_stage"], "responded")
        self.assertEqual(self.dao.get_request(request_id)["state"], "business_response")
        detail = self.reg.call("reply.list", {"request_id": request_id})
        self.assertTrue(detail.ok)
        self.assertEqual(detail.data["count"], 1)
        self.assertEqual(detail.data["items"][0]["intent"], "positive")
        # 二次轮询：同一 Message-ID 幂等，不重复推进
        second = self.reg.call("reply.poll", {})
        self.assertTrue(second.ok, second.to_json())
        self.assertEqual(second.data["inserted"], 0)
        self.assertEqual(second.data["existing"], 1)
        self.assertEqual(second.data["advanced"], 0)
        self.assertEqual(len(self.dao.list_replies(request_id=request_id)), 1)

    def test_unmatched_reply_is_recorded_without_advancing(self):
        # 建一条请求后把发件人改为「已知但无匹配请求」的目标
        self._lead_and_request()
        other = "someone-else@example.com"
        self.adapter.senders = frozenset({other})
        self.inbox.messages["601"] = build_message(sender=other,
                                                  message_id="<other@example.com>")
        result = self.reg.call("reply.poll", {})
        self.assertTrue(result.ok, result.to_json())
        self.assertEqual(result.data["polled"], 1, "未命中发件人的邮件在适配器层被过滤")
        self.assertEqual(result.data["inserted"], 1)
        self.assertEqual(result.data["unmatched"], 1)
        self.assertEqual(result.data["advanced"], 0)

    def test_workflow_without_adapter_still_fake(self):
        workflow = ReplyWorkflow(self.dao, None)
        self.assertIsInstance(workflow.inbox, replies.FakeInboxAdapter)


# ---------------------------------------------------------------------------
class CliAndRetentionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / "retention.db"
        self.dao = DAO(self.db)
        self.dao.init_db()

    def _insert_reply(self, reply_id: str, *, body: str, received_at: str) -> None:
        with self.dao.connect() as conn:
            conn.execute(
                "INSERT INTO inbound_replies (reply_id, platform, channel, external_id,"
                " target_id, match_status, body, body_hash, intent, received_at)"
                " VALUES (?, 'email', 'email', ?, 'ops@example.com', 'unmatched', ?, ?,"
                " 'positive', ?)",
                (reply_id, f"ext-{reply_id}", body, replies.sha256_text(body), received_at))

    def test_cli_reply_poll_imap_without_env_is_capability_missing(self):
        result = run_cli("--db", str(self.db), "reply", "poll", "--inbox", "imap",
                         env=clean_env())
        self.assertEqual(result.returncode, 1, result.stderr)
        payload = json.loads(result.stdout)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], errors.CAPABILITY_MISSING)
        self.assertIn(ENV_HOST, payload["error"]["message"])

    def test_overdue_summary_counts_inbound_replies(self):
        self._insert_reply("rpl-old", body="旧回复正文", received_at="2025-01-01 08:00:00")
        self._insert_reply("rpl-new", body="新回复正文", received_at="2027-01-01 08:00:00")
        summary = privacy.overdue_summary(
            self.root, report_root=self.root / "reports",
            now=datetime(2027, 1, 1, 12, 0, 0), db_path=self.db)
        self.assertEqual(summary["replies"], 1)
        self.assertEqual(summary["overdue"], summary["reports"] + summary["backups"] + 1)
        self.assertEqual(privacy.overdue_summary(
            self.root, db_path=self.root / "nope.db")["replies"], 0)

    def test_prune_dry_run_then_apply_scrubs_reply_body_only(self):
        self._insert_reply("rpl-old", body="旧回复正文", received_at="2025-01-01 08:00:00")
        self._insert_reply("rpl-new", body="新回复正文", received_at="2027-01-01 08:00:00")
        now = datetime(2027, 1, 1, 12, 0, 0)

        dry = privacy.prune(self.root, db_path=self.db, keep_days=30, apply=False,
                            reports=False, logs=False, backups=False, audit=False,
                            replies=True, now=now)
        self.assertEqual(dry["replies"]["rows"], 1)
        self.assertEqual(dry["replies"]["scrubbed"], 0)
        self.assertEqual(self.dao.get_reply("rpl-old")["body"], "旧回复正文")

        applied = privacy.prune(self.root, db_path=self.db, keep_days=30, apply=True,
                                reports=False, logs=False, backups=False, audit=False,
                                replies=True, now=now, operator="tester")
        self.assertEqual(applied["replies"]["rows"], 1)
        self.assertEqual(applied["replies"]["scrubbed"], 1)
        old = self.dao.get_reply("rpl-old")
        self.assertEqual(old["body"], privacy.REDACTED)
        self.assertEqual(old["body_hash"], replies.sha256_text("旧回复正文"),
                         "必须保留 body_hash 作为哈希锚点")
        self.assertEqual(old["match_status"], "unmatched")
        self.assertEqual(self.dao.get_reply("rpl-new")["body"], "新回复正文")

        again = privacy.prune(self.root, db_path=self.db, keep_days=30, apply=True,
                              reports=False, logs=False, backups=False, audit=False,
                              replies=True, now=now)
        self.assertEqual(again["replies"]["rows"], 0)
        self.assertEqual(again["replies"]["scrubbed"], 0)

    def test_prune_without_replies_flag_does_not_touch_replies(self):
        self._insert_reply("rpl-old", body="旧回复正文", received_at="2025-01-01 08:00:00")
        plan = privacy.prune(self.root, db_path=self.db, keep_days=30, apply=True,
                             reports=False, logs=False, backups=False, audit=False,
                             replies=False,
                             now=datetime(2027, 1, 1, 12, 0, 0))
        self.assertEqual(plan["replies"], {"rows": 0, "scrubbed": 0, "error": None})
        self.assertEqual(self.dao.get_reply("rpl-old")["body"], "旧回复正文")

    def test_cli_prune_replies_flag_reports_scrub_plan(self):
        self._insert_reply("rpl-old", body="旧回复正文", received_at="2025-01-01 08:00:00")
        result = run_cli("--db", str(self.db), "prune", "--root", str(self.root),
                         "--keep-days", "30", "--replies", "--dry-run",
                         env=clean_env())
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn("回复正文: 超期 1 行", result.stdout)
        self.assertEqual(self.dao.get_reply("rpl-old")["body"], "旧回复正文")


if __name__ == "__main__":
    unittest.main()
