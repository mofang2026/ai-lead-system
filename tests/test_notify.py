"""独立出口：配置解析、消息口径、邮件/IM 载荷、失败收敛、默认不发。

这里不碰真实网络：webhook 用 `urlopen` 桩，邮件用 `smtplib` 桩；只有 dry-run 与
outbox 落盘是真实写文件。
"""

import io
import json
import os
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from src import notify
from src.main import main


class _Response:
    def __init__(self, body: bytes = b"{}", status: int = 200):
        self._body, self.status = body, status

    def read(self, size: int = -1) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class SettingsTest(unittest.TestCase):
    def test_defaults_are_off(self):
        settings = notify.from_env({})
        self.assertEqual(settings.channel, "none")
        self.assertFalse(settings.enabled)
        self.assertEqual(settings.smtp_port, 465)
        self.assertEqual(settings.timeout, 5.0)
        self.assertEqual(settings.target(), "none")

    def test_parse_email(self):
        settings = notify.from_env({
            "NOTIFY_CHANNEL": "email", "NOTIFY_SMTP_HOST": "smtp.example.com",
            "NOTIFY_SMTP_PORT": "587", "NOTIFY_MAIL_FROM": "ops@example.com",
            "NOTIFY_MAIL_TO": "a@example.com, b@example.com", "NOTIFY_TIMEOUT": "9"})
        self.assertTrue(settings.enabled)
        self.assertEqual(settings.mail_to, ("a@example.com", "b@example.com"))
        self.assertEqual(settings.smtp_port, 587)
        self.assertEqual(settings.timeout, 9.0)
        self.assertEqual(settings.target(), "smtp.example.com:587 → 2 个收件人")

    def test_unknown_values_fall_back(self):
        self.assertEqual(notify.from_env({"NOTIFY_CHANNEL": "sms"}).channel, "none")
        settings = notify.from_env({"NOTIFY_CHANNEL": "webhook",
                                    "NOTIFY_WEBHOOK_KIND": "wechat",
                                    "NOTIFY_SMTP_PORT": "abc"})
        self.assertEqual(settings.webhook_kind, "generic")
        self.assertEqual(settings.smtp_port, 465)

    def test_retry_settings_are_clamped(self):
        self.assertEqual(notify.from_env({}).retries, 2)
        self.assertEqual(notify.from_env({}).backoff, 0.5)
        settings = notify.from_env({"NOTIFY_RETRIES": "99", "NOTIFY_BACKOFF": "99"})
        self.assertEqual(settings.retries, notify.MAX_RETRIES)
        self.assertEqual(settings.backoff, notify.MAX_BACKOFF)
        self.assertEqual(notify.from_env({"NOTIFY_RETRIES": "-3"}).retries, 0)

    def test_cooldown_settings(self):
        self.assertEqual(notify.from_env({}).cooldown_hours, 24.0)
        self.assertEqual(notify.from_env({"NOTIFY_COOLDOWN_HOURS": "0"}).cooldown_hours, 0.0)
        self.assertEqual(notify.from_env({"NOTIFY_COOLDOWN_HOURS": "999"}).cooldown_hours,
                         notify.MAX_COOLDOWN_HOURS)
        self.assertEqual(notify.from_env({"NOTIFY_COOLDOWN_HOURS": "abc"}).cooldown_hours, 24.0)

    def test_validate(self):
        self.assertIsNone(notify.validate(notify.Settings(channel="dry-run")))
        self.assertIn("NOTIFY_SMTP_HOST", notify.validate(notify.Settings(channel="email")))
        self.assertIn("NOTIFY_WEBHOOK_URL", notify.validate(notify.Settings(channel="webhook")))
        self.assertIn("http", notify.validate(
            notify.Settings(channel="webhook", webhook_url="ftp://example.com/x")))


class ComposeTest(unittest.TestCase):
    def test_message_carries_counts_only(self):
        summary = {
            "opened": 1, "updated": 0, "resolved": [{"ref": "stale-drafts"}],
            "items": [{"level": "warn", "title": "待审草稿积压", "count": 2},
                      {"level": "error", "title": "成交阶段与转化登记一致", "count": 1}],
            "report": "reports/health/discover-20261228-090000-run1.json",
        }
        subject, text = notify.compose(summary, at=datetime(2026, 12, 31, 9, 0))
        self.assertIn("2 条", subject)
        self.assertIn("新开 1", text)
        self.assertIn("恢复 1", text)
        self.assertIn("待审草稿积压", text)
        self.assertIn("stale-drafts", text)
        self.assertIn("巡检报告", text)
        self.assertNotIn("昵称", text)

    def test_long_list_is_truncated(self):
        items = [{"level": "warn", "title": f"检查{i}", "count": 1} for i in range(14)]
        _, text = notify.compose({"items": items}, at=datetime(2026, 12, 31, 9, 0))
        self.assertIn("还有 4 条", text)


class DispatchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.logs = Path(self.tmp.name) / "logs"
        self.at = datetime(2026, 12, 31, 9, 0)

    def outbox(self):
        path = self.logs / "notifications" / notify.OUTBOX_FILE
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def test_dry_run_records_without_network(self):
        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("不应出网")):
            entry = notify.dispatch(notify.Settings(channel="dry-run"), "主题", "正文",
                                    log_root=self.logs, at=self.at,
                                    meta={"opened": 1, "open": 2, "run_id": 7})
        self.assertEqual(entry["status"], "dry-run")
        row = self.outbox()[-1]
        self.assertEqual((row["status"], row["opened"], row["open"], row["run_id"]),
                         ("dry-run", 1, 2, 7))
        self.assertNotIn("error", row)

    def test_disabled_does_not_send(self):
        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("不应出网")):
            entry = notify.dispatch(notify.Settings(channel="none"), "主题", "正文",
                                    log_root=self.logs, at=self.at)
        self.assertEqual(entry["status"], "disabled")

    def test_webhook_feishu_payload(self):
        settings = notify.Settings(channel="webhook", webhook_kind="feishu",
                                   webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/x")
        with mock.patch("urllib.request.urlopen",
                        return_value=_Response(b'{"code":0,"msg":"ok"}')) as send:
            entry = notify.dispatch(settings, "主题", "正文", log_root=self.logs, at=self.at)
        self.assertEqual(entry["status"], "ok")
        request = send.call_args[0][0]
        body = json.loads(request.data.decode("utf-8"))
        self.assertEqual(body["msg_type"], "text")
        self.assertIn("主题", body["content"]["text"])
        self.assertEqual(entry["target"], "https://open.feishu.cn (feishu)")

    def test_webhook_slack_and_generic_payloads(self):
        for kind, key in (("slack", "text"), ("generic", "subject")):
            settings = notify.Settings(channel="webhook", webhook_kind=kind,
                                       webhook_url="https://hooks.example.com/x")
            with mock.patch("urllib.request.urlopen", return_value=_Response()) as send:
                notify.dispatch(settings, "主题", "正文", log_root=self.logs, at=self.at)
            body = json.loads(send.call_args[0][0].data.decode("utf-8"))
            self.assertIn(key, body, kind)

    def test_webhook_business_error_is_failed(self):
        settings = notify.Settings(channel="webhook",
                                   webhook_url="https://open.feishu.cn/hook/x")
        with mock.patch("urllib.request.urlopen",
                        return_value=_Response(b'{"code":9499,"msg":"bad token"}')):
            entry = notify.dispatch(settings, "主题", "正文", log_root=self.logs, at=self.at)
        self.assertEqual(entry["status"], "failed")
        self.assertIn("9499", entry["error"])

    def test_network_error_is_captured(self):
        settings = notify.Settings(channel="webhook", webhook_url="https://h.example.com/x")
        with mock.patch("urllib.request.urlopen", side_effect=OSError("boom")):
            entry = notify.dispatch(settings, "主题", "正文", log_root=self.logs, at=self.at)
        self.assertEqual(entry["status"], "failed")
        self.assertIn("boom", entry["error"])
        self.assertEqual(self.outbox()[-1]["status"], "failed")

    def test_email_ssl_path(self):
        settings = notify.Settings(channel="email", smtp_host="smtp.example.com", smtp_port=465,
                                   smtp_user="ops", smtp_password="secret",
                                   mail_from="ops@example.com", mail_to=("a@example.com",))
        client = mock.MagicMock()
        client.__enter__.return_value = client
        client.__exit__.return_value = False
        with mock.patch("smtplib.SMTP_SSL", return_value=client) as ssl_cls:
            entry = notify.dispatch(settings, "主题", "正文", log_root=self.logs, at=self.at)
        self.assertEqual(entry["status"], "ok")
        ssl_cls.assert_called_once()
        client.login.assert_called_once_with("ops", "secret")
        message = client.send_message.call_args[0][0]
        self.assertEqual(message["To"], "a@example.com")
        self.assertEqual(message["Subject"], "主题")
        self.assertNotIn("secret", json.dumps(self.outbox(), ensure_ascii=False))

    def test_email_starttls_path(self):
        settings = notify.Settings(channel="email", smtp_host="smtp.example.com", smtp_port=587,
                                   mail_from="ops@example.com", mail_to=("a@example.com",))
        client = mock.MagicMock()
        client.__enter__.return_value = client
        client.__exit__.return_value = False
        with mock.patch("smtplib.SMTP", return_value=client):
            entry = notify.dispatch(settings, "主题", "正文", log_root=self.logs, at=self.at)
        self.assertEqual(entry["status"], "ok")
        client.starttls.assert_called_once()
        client.login.assert_not_called()


class DeliverFromEnvTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.logs = Path(self.tmp.name) / "logs"
        self.at = datetime(2026, 12, 31, 9, 0)
        self.summary = {"opened": 1, "updated": 0, "resolved": 0,
                        "items": [{"level": "warn", "title": "待审草稿积压", "count": 1}],
                        "report": "r.json", "run_id": 3}

    def test_default_is_disabled(self):
        entry = notify.deliver_from_env(self.summary, log_root=self.logs, at=self.at)
        self.assertEqual(entry["status"], "disabled")
        self.assertFalse((self.logs / "notifications" / notify.OUTBOX_FILE).exists())

    def test_skipped_when_nothing_changed(self):
        quiet = dict(self.summary, opened=0, resolved=0)
        with mock.patch.dict(os.environ, {"NOTIFY_CHANNEL": "dry-run"}):
            entry = notify.deliver_from_env(quiet, log_root=self.logs, at=self.at)
        self.assertEqual(entry["status"], "skipped")

    def test_send_when_opened(self):
        with mock.patch.dict(os.environ, {"NOTIFY_CHANNEL": "dry-run"}):
            entry = notify.deliver_from_env(self.summary, log_root=self.logs, at=self.at)
        self.assertEqual(entry["status"], "dry-run")
        self.assertEqual(entry["open"], 1)

    def test_force_overrides_skip(self):
        quiet = dict(self.summary, opened=0, resolved=0)
        with mock.patch.dict(os.environ, {"NOTIFY_CHANNEL": "dry-run"}):
            entry = notify.deliver_from_env(quiet, log_root=self.logs, at=self.at, force=True)
        self.assertEqual(entry["status"], "dry-run")


class RetryTest(unittest.TestCase):
    """失败重试：瞬时故障按指数退避重试，永久故障立即落库，整体不阻塞调度。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.logs = Path(self.tmp.name) / "logs"
        self.at = datetime(2026, 12, 31, 9, 0)

    def settings(self, **over):
        base = dict(channel="webhook", webhook_url="https://h.example.com/hook",
                    retries=2, backoff=0.5)
        base.update(over)
        return notify.Settings(**base)

    def test_retries_with_exponential_backoff_then_succeeds(self):
        calls = {"n": 0}

        def flaky(*_args, **_kwargs):
            calls["n"] += 1
            if calls["n"] < 3:
                raise OSError("temporary")
            return _Response()

        with mock.patch("urllib.request.urlopen", side_effect=flaky), \
                mock.patch("src.notify.time.sleep") as sleep:
            entry = notify.dispatch(self.settings(), "主题", "正文",
                                    log_root=self.logs, at=self.at)
        self.assertEqual(entry["status"], "ok")
        self.assertEqual(entry["attempts"], 3)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [0.5, 1.0])

    def test_all_attempts_fail_recorded_once(self):
        with mock.patch("urllib.request.urlopen", side_effect=OSError("down")), \
                mock.patch("src.notify.time.sleep") as sleep:
            entry = notify.dispatch(self.settings(), "主题", "正文",
                                    log_root=self.logs, at=self.at)
        self.assertEqual((entry["status"], entry["attempts"]), ("failed", 3))
        self.assertEqual(sleep.call_count, 2)
        rows = (self.logs / "notifications" / notify.OUTBOX_FILE).read_text(
            encoding="utf-8").splitlines()
        self.assertEqual(len(rows), 1, "重试不应写多条 outbox")

    def test_client_error_is_not_retried(self):
        error = urllib.error.HTTPError("https://h", 401, "unauthorized", {}, None)
        with mock.patch("urllib.request.urlopen", side_effect=error), \
                mock.patch("src.notify.time.sleep") as sleep:
            entry = notify.dispatch(self.settings(), "主题", "正文",
                                    log_root=self.logs, at=self.at)
        self.assertEqual(entry["attempts"], 1)
        sleep.assert_not_called()

    def test_server_error_is_retried(self):
        busy = urllib.error.HTTPError("https://h", 503, "busy", {}, None)
        with mock.patch("urllib.request.urlopen", side_effect=[busy, busy, _Response()]), \
                mock.patch("src.notify.time.sleep") as sleep:
            entry = notify.dispatch(self.settings(), "主题", "正文",
                                    log_root=self.logs, at=self.at)
        self.assertEqual((entry["status"], entry["attempts"]), ("ok", 3))
        self.assertEqual(sleep.call_count, 2)

    def test_business_code_is_not_retried(self):
        with mock.patch("urllib.request.urlopen",
                        return_value=_Response(b'{"code":9499,"msg":"bad token"}')), \
                mock.patch("src.notify.time.sleep") as sleep:
            entry = notify.dispatch(self.settings(), "主题", "正文",
                                    log_root=self.logs, at=self.at)
        self.assertEqual((entry["status"], entry["attempts"]), ("failed", 1))
        sleep.assert_not_called()

    def test_missing_config_is_not_retried(self):
        settings = notify.Settings(channel="email", retries=2, backoff=0.5)
        with mock.patch("src.notify.time.sleep") as sleep:
            entry = notify.dispatch(settings, "主题", "正文", log_root=self.logs, at=self.at)
        self.assertEqual((entry["status"], entry["attempts"]), ("failed", 1))
        self.assertIn("NOTIFY_SMTP_HOST", entry["error"])
        sleep.assert_not_called()

    def test_zero_retries_single_attempt(self):
        with mock.patch("urllib.request.urlopen", side_effect=OSError("down")), \
                mock.patch("src.notify.time.sleep") as sleep:
            entry = notify.dispatch(self.settings(retries=0), "主题", "正文",
                                    log_root=self.logs, at=self.at)
        self.assertEqual((entry["status"], entry["attempts"]), ("failed", 1))
        sleep.assert_not_called()

    def test_backoff_is_capped(self):
        with mock.patch("urllib.request.urlopen", side_effect=OSError("down")), \
                mock.patch("src.notify.time.sleep") as sleep:
            notify.dispatch(self.settings(retries=3, backoff=4.0), "主题", "正文",
                            log_root=self.logs, at=self.at)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [4.0, 5.0, 5.0])


class CooldownTest(unittest.TestCase):
    """告警收敛：同一条（ref）在 24h 内只发一次；跨窗口或 force 才重发。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.logs = Path(self.tmp.name) / "logs"
        self.at = datetime(2026, 12, 31, 9, 0)
        self.item = {"ref": "stale-drafts", "level": "warn",
                     "title": "待审草稿积压", "count": 1}

    def summary(self, items=None, **over):
        base = {"opened": 1, "updated": 0, "resolved": [],
                "items": [self.item] if items is None else items, "run_id": 1}
        base.update(over)
        return base

    def env(self, **over):
        values = {"NOTIFY_CHANNEL": "webhook",
                  "NOTIFY_WEBHOOK_URL": "https://h.example.com/x"}
        values.update(over)
        return mock.patch.dict(os.environ, values)

    def sent_file(self):
        return self.logs / "notifications" / notify.SENT_FILE

    def test_second_send_within_window_is_suppressed(self):
        with self.env(), mock.patch("urllib.request.urlopen",
                                    return_value=_Response()) as send:
            first = notify.deliver_from_env(self.summary(), log_root=self.logs, at=self.at)
            second = notify.deliver_from_env(self.summary(), log_root=self.logs,
                                             at=self.at + timedelta(hours=2))
        self.assertEqual(first["status"], "ok")
        self.assertEqual(second["status"], "cooldown")
        self.assertEqual(second["suppressed"], 1)
        self.assertEqual(send.call_count, 1)
        self.assertTrue(self.sent_file().is_file())

    def test_sends_again_after_window(self):
        with self.env(), mock.patch("urllib.request.urlopen",
                                    return_value=_Response()) as send:
            notify.deliver_from_env(self.summary(), log_root=self.logs, at=self.at)
            later = notify.deliver_from_env(self.summary(), log_root=self.logs,
                                            at=self.at + timedelta(hours=25))
        self.assertEqual(later["status"], "ok")
        self.assertEqual(send.call_count, 2)

    def test_boundary_exactly_24h_sends(self):
        with self.env(), mock.patch("urllib.request.urlopen",
                                    return_value=_Response()) as send:
            notify.deliver_from_env(self.summary(), log_root=self.logs, at=self.at)
            notify.deliver_from_env(self.summary(), log_root=self.logs,
                                    at=self.at + timedelta(hours=24))
        self.assertEqual(send.call_count, 2, "恰好 24h 应当重发，而不是无限压制")

    def test_only_new_items_are_sent(self):
        other = {"ref": "unscored", "level": "warn", "title": "合格线索的评分覆盖", "count": 4}
        with self.env(), mock.patch("urllib.request.urlopen",
                                    return_value=_Response()) as send:
            notify.deliver_from_env(self.summary(), log_root=self.logs, at=self.at)
            second = notify.deliver_from_env(self.summary(items=[self.item, other]),
                                             log_root=self.logs,
                                             at=self.at + timedelta(hours=1))
        self.assertEqual(second["status"], "ok")
        self.assertEqual(second["suppressed"], 1)
        body = json.loads(send.call_args[0][0].data.decode("utf-8"))
        self.assertIn("合格线索的评分覆盖", body["text"])
        self.assertNotIn("待审草稿积压", body["text"], "冷却中的条目不应重复出现在正文")

    def test_resolved_only_still_sends(self):
        with self.env(), mock.patch("urllib.request.urlopen",
                                    return_value=_Response()) as send:
            notify.deliver_from_env(self.summary(), log_root=self.logs, at=self.at)
            second = notify.deliver_from_env(
                self.summary(resolved=[{"ref": "stale-drafts", "count": 1}]),
                log_root=self.logs, at=self.at + timedelta(hours=1))
        self.assertEqual(second["status"], "ok", "恢复通知不受冷却压制")
        self.assertEqual(send.call_count, 2)

    def test_failure_does_not_start_cooldown(self):
        with self.env(), mock.patch("urllib.request.urlopen", side_effect=OSError("down")), \
                mock.patch("src.notify.time.sleep"):
            failed = notify.deliver_from_env(self.summary(), log_root=self.logs, at=self.at)
        self.assertEqual(failed["status"], "failed")
        self.assertFalse(self.sent_file().exists(), "发送失败不应写入冷却状态")
        with self.env(), mock.patch("urllib.request.urlopen", return_value=_Response()):
            retried = notify.deliver_from_env(self.summary(), log_root=self.logs,
                                              at=self.at + timedelta(hours=1))
        self.assertEqual(retried["status"], "ok")

    def test_zero_cooldown_disables_dedup(self):
        with self.env(NOTIFY_COOLDOWN_HOURS="0"), \
                mock.patch("urllib.request.urlopen", return_value=_Response()) as send:
            notify.deliver_from_env(self.summary(), log_root=self.logs, at=self.at)
            second = notify.deliver_from_env(self.summary(), log_root=self.logs,
                                             at=self.at + timedelta(hours=1))
        self.assertEqual(second["status"], "ok")
        self.assertEqual(send.call_count, 2)

    def test_force_bypasses_cooldown(self):
        with self.env(), mock.patch("urllib.request.urlopen",
                                    return_value=_Response()) as send:
            notify.deliver_from_env(self.summary(), log_root=self.logs, at=self.at)
            forced = notify.deliver_from_env(self.summary(), log_root=self.logs,
                                             at=self.at + timedelta(hours=1), force=True)
        self.assertEqual(forced["status"], "ok")
        self.assertEqual(send.call_count, 2)

    def test_corrupt_sent_file_is_tolerated(self):
        directory = self.logs / "notifications"
        directory.mkdir(parents=True)
        self.sent_file().write_text("{not json", encoding="utf-8")
        with self.env(), mock.patch("urllib.request.urlopen", return_value=_Response()):
            entry = notify.deliver_from_env(self.summary(), log_root=self.logs, at=self.at)
        self.assertEqual(entry["status"], "ok")
        json.loads(self.sent_file().read_text(encoding="utf-8"))

    def test_old_sent_entries_are_pruned(self):
        directory = self.logs / "notifications"
        directory.mkdir(parents=True)
        self.sent_file().write_text(json.dumps({
            "old-check": {"last_sent_at": "2026-11-01 09:00:00"},
            "stale-drafts": {"last_sent_at": "2026-12-30 12:00:00"},
        }), encoding="utf-8")
        with self.env(), mock.patch("urllib.request.urlopen", return_value=_Response()):
            entry = notify.deliver_from_env(self.summary(), log_root=self.logs, at=self.at)
        # stale-drafts 在窗口内被压制，不触发保存；换一个窗口外的新条目来触发
        self.assertEqual(entry["status"], "cooldown")
        newer = {"ref": "unscored", "level": "warn", "title": "评分覆盖", "count": 1}
        with self.env(), mock.patch("urllib.request.urlopen", return_value=_Response()):
            notify.deliver_from_env(self.summary(items=[newer], opened=1),
                                    log_root=self.logs, at=self.at)
        saved = json.loads(self.sent_file().read_text(encoding="utf-8"))
        self.assertIn("unscored", saved)
        self.assertIn("stale-drafts", saved)
        self.assertNotIn("old-check", saved, "超过保留期的记录应被清理")


class QueueTest(unittest.TestCase):
    """发送队列：失败入队，下一轮先重投；不重复积压、过期清理、每轮限速。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.logs = Path(self.tmp.name) / "logs"
        self.at = datetime(2026, 12, 31, 9, 0)
        self.item = {"ref": "stale-drafts", "level": "warn",
                     "title": "待审草稿积压", "count": 1}

    def summary(self, **over):
        base = {"opened": 1, "updated": 0, "resolved": [], "items": [self.item],
                "run_id": 1}
        base.update(over)
        return base

    def env(self, **over):
        values = {"NOTIFY_CHANNEL": "webhook",
                  "NOTIFY_WEBHOOK_URL": "https://h.example.com/x",
                  "NOTIFY_RETRIES": "0"}
        values.update(over)
        return mock.patch.dict(os.environ, values)

    def queue(self):
        path = self.logs / "notifications" / notify.QUEUE_FILE
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []

    def seed_queue(self, entries):
        directory = self.logs / "notifications"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / notify.QUEUE_FILE).write_text(
            json.dumps(entries, ensure_ascii=False), encoding="utf-8")

    def test_failure_enqueues_then_next_tick_delivers(self):
        with self.env(), mock.patch("urllib.request.urlopen",
                                    side_effect=OSError("down")):
            failed = notify.deliver_from_env(self.summary(), log_root=self.logs, at=self.at)
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["queue"], 1)
        self.assertEqual(len(self.queue()), 1)

        with self.env(), mock.patch("urllib.request.urlopen",
                                    return_value=_Response()) as send:
            second = notify.deliver_from_env(self.summary(), log_root=self.logs,
                                             at=self.at + timedelta(hours=1))
        self.assertEqual(send.call_count, 1, "重投一次即成功，不重复发送当前消息")
        self.assertEqual(second["status"], "ok")
        self.assertEqual(second["flushed"], 1)
        self.assertEqual(self.queue(), [])
        sent = json.loads((self.logs / "notifications" / notify.SENT_FILE)
                          .read_text(encoding="utf-8"))
        self.assertIn("stale-drafts", sent)

    def test_repeated_failure_does_not_duplicate(self):
        with self.env(), mock.patch("urllib.request.urlopen", side_effect=OSError("down")):
            notify.deliver_from_env(self.summary(), log_root=self.logs, at=self.at)
            second = notify.deliver_from_env(self.summary(), log_root=self.logs,
                                             at=self.at + timedelta(hours=1))
        self.assertEqual(second["status"], "queued")
        rows = self.queue()
        self.assertEqual(len(rows), 1, "同一组 ref 只保留一条待重投")
        self.assertEqual(rows[0]["attempts"], 2)

    def test_expired_entry_is_dropped(self):
        self.seed_queue([{
            "key": "k1", "subject": "旧消息", "text": "旧正文",
            "item_refs": ["stale-drafts"], "resolved_refs": [],
            "created_at": "2026-12-20 09:00:00", "attempts": 3,
            "last_error": "down", "last_attempt_at": "2026-12-20 09:00:00"}])
        with self.env(), mock.patch("urllib.request.urlopen",
                                    side_effect=AssertionError("过期不应发送")):
            entry = notify.deliver_from_env(self.summary(opened=0), log_root=self.logs,
                                            at=self.at)
        self.assertEqual(entry["status"], "skipped")
        self.assertEqual(self.queue(), [])
        outbox = (self.logs / "notifications" / notify.OUTBOX_FILE).read_text(encoding="utf-8")
        self.assertIn('"expired"', outbox)

    def test_flush_is_rate_limited_per_tick(self):
        self.seed_queue([
            {"key": f"k{i}", "subject": f"消息{i}", "text": "正文",
             "item_refs": [f"check-{i}"], "resolved_refs": [],
             "created_at": "2026-12-30 09:00:00", "attempts": 1,
             "last_error": "down", "last_attempt_at": "2026-12-30 09:00:00"}
            for i in range(3)])
        with self.env(), mock.patch("urllib.request.urlopen",
                                    return_value=_Response()) as send:
            first = notify.deliver_from_env(self.summary(opened=0), log_root=self.logs, at=self.at)
            self.assertEqual(first["flushed"], 2)
            self.assertEqual(len(self.queue()), 1)
            second = notify.deliver_from_env(self.summary(opened=0), log_root=self.logs,
                                             at=self.at + timedelta(hours=1))
        self.assertEqual(second["flushed"], 1)
        self.assertEqual(self.queue(), [])
        self.assertEqual(send.call_count, 3)

    def test_queue_is_capped(self):
        self.seed_queue([
            {"key": f"old{i}", "subject": f"旧{i}", "text": "正文",
             "item_refs": [f"check-{i}"], "resolved_refs": [],
             "created_at": "2026-12-30 09:00:00", "attempts": 1,
             "last_error": "down", "last_attempt_at": "2026-12-30 09:00:00"}
            for i in range(notify.MAX_QUEUE)])
        with self.env(), mock.patch("urllib.request.urlopen", side_effect=OSError("down")):
            entry = notify.deliver_from_env(self.summary(), log_root=self.logs, at=self.at)
        rows = self.queue()
        self.assertEqual(len(rows), notify.MAX_QUEUE)
        self.assertEqual(entry["queue"], notify.MAX_QUEUE)
        self.assertNotIn("old0", [row["key"] for row in rows], "超出上限时丢弃最旧的")

    def test_preview_does_not_touch_queue(self):
        self.seed_queue([{
            "key": "k1", "subject": "待重投", "text": "正文",
            "item_refs": ["stale-drafts"], "resolved_refs": [],
            "created_at": "2026-12-31 08:00:00", "attempts": 2,
            "last_error": "down", "last_attempt_at": "2026-12-31 08:00:00"}])
        settings = notify.Settings(channel="webhook", webhook_url="https://h.example.com/x")
        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("预览不应出网")):
            result = notify.flush_queue(settings, self.logs, at=self.at, apply=False)
        self.assertTrue(result["preview"])
        self.assertEqual(result["results"][0]["status"], "pending")
        self.assertEqual(result["remaining"], 1)
        self.assertEqual(len(self.queue()), 1, "预览不得改动队列")
        self.assertFalse((self.logs / "notifications" / notify.OUTBOX_FILE).exists())

    def test_stop_on_failure_keeps_remaining(self):
        self.seed_queue([
            {"key": f"k{i}", "subject": f"消息{i}", "text": "正文",
             "item_refs": [f"check-{i}"], "resolved_refs": [],
             "created_at": "2026-12-31 08:00:00", "attempts": 1,
             "last_error": "down", "last_attempt_at": "2026-12-31 08:00:00"}
            for i in range(2)])
        settings = notify.Settings(channel="webhook", webhook_url="https://h.example.com/x")
        with mock.patch("urllib.request.urlopen", side_effect=OSError("down")), \
                mock.patch("src.notify.time.sleep"):
            result = notify.flush_queue(settings, self.logs, at=self.at,
                                        limit=None, stop_on_failure=True)
        self.assertEqual(len(result["results"]), 1, "首个失败后不再空耗重试")
        self.assertEqual(result["remaining"], 2)
        rows = self.queue()
        self.assertEqual(rows[0]["attempts"], 2)
        self.assertEqual(rows[1]["attempts"], 1, "后续条目保持原样")


class NotifyCliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "notify.db"
        self.logs_root = Path(self.tmp.name) / "logs"

    def seed_queue(self):
        directory = self.logs_root / "notifications"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "queue.json").write_text(json.dumps([{
            "key": "k1", "subject": "[ai-lead] 巡检待办 1 条", "text": "正文",
            "item_refs": ["stale-drafts"], "resolved_refs": [],
            "created_at": "2026-12-31 08:00:00", "attempts": 1,
            "last_error": "down", "last_attempt_at": "2026-12-31 08:00:00",
        }], ensure_ascii=False), encoding="utf-8")

    def queue(self):
        path = self.logs_root / "notifications" / "queue.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []

    def test_dry_run_preview(self):
        buf = io.StringIO()
        with redirect_stdout(buf), mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NOTIFY_CHANNEL", None)
            code = main(["--db", str(self.db), "notify", "--log-root", str(self.logs_root)])
        self.assertEqual(code, 0, buf.getvalue())
        self.assertIn("巡检待办", buf.getvalue())
        self.assertIn("dry-run", buf.getvalue())

    def test_email_without_config_returns_2(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = main(["--db", str(self.db), "notify", "--channel", "email",
                         "--log-root", str(self.logs_root)])
        self.assertEqual(code, 2)
        self.assertIn("NOTIFY_SMTP_HOST", buf.getvalue())

    def test_flush_preview_keeps_queue(self):
        self.seed_queue()
        buf = io.StringIO()
        with redirect_stdout(buf), mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NOTIFY_CHANNEL", None)
            code = main(["--db", str(self.db), "notify", "--flush",
                         "--log-root", str(self.logs_root)])
        self.assertEqual(code, 0, buf.getvalue())
        self.assertIn("预览", buf.getvalue())
        self.assertIn("[pending]", buf.getvalue())
        self.assertEqual(len(self.queue()), 1, "dry-run 预览不得清空真实队列")

    def test_flush_delivers_and_clears(self):
        self.seed_queue()
        buf = io.StringIO()
        with redirect_stdout(buf), mock.patch.dict(os.environ, {
                "NOTIFY_CHANNEL": "webhook",
                "NOTIFY_WEBHOOK_URL": "https://h.example.com/x"}), \
                mock.patch("urllib.request.urlopen", return_value=_Response()):
            code = main(["--db", str(self.db), "notify", "--flush",
                         "--log-root", str(self.logs_root)])
        self.assertEqual(code, 0, buf.getvalue())
        self.assertIn("成功 1", buf.getvalue())
        self.assertEqual(self.queue(), [])

    def test_flush_failure_returns_1(self):
        self.seed_queue()
        buf = io.StringIO()
        with redirect_stdout(buf), mock.patch.dict(os.environ, {
                "NOTIFY_CHANNEL": "webhook", "NOTIFY_RETRIES": "0",
                "NOTIFY_WEBHOOK_URL": "https://h.example.com/x"}), \
                mock.patch("urllib.request.urlopen", side_effect=OSError("down")):
            code = main(["--db", str(self.db), "notify", "--flush",
                         "--log-root", str(self.logs_root)])
        self.assertEqual(code, 1, buf.getvalue())
        self.assertIn("[failed]", buf.getvalue())
        rows = self.queue()
        self.assertEqual(len(rows), 1, "失败应保留在队列里")
        self.assertEqual(rows[0]["attempts"], 2)

    def test_flush_empty_queue(self):
        buf = io.StringIO()
        with redirect_stdout(buf), mock.patch.dict(os.environ, {
                "NOTIFY_CHANNEL": "webhook",
                "NOTIFY_WEBHOOK_URL": "https://h.example.com/x"}):
            code = main(["--db", str(self.db), "notify", "--flush",
                         "--log-root", str(self.logs_root)])
        self.assertEqual(code, 0)
        self.assertIn("队列为空", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
