"""0.6.0/0.6.1 云端模型设置验收：预设 / 校验 / 落盘脱敏 / 密钥来源策略 / 云端客户端 / 面板接口。

全离线：本地 ThreadingHTTPServer 充当 OpenAI 兼容服务；面板 `test` 接口用
mock 替换真实探测，绝不在单测里出网、绝不写入用户的真实配置文件。
"""
from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from src import model_settings as ms
from src.adapters.cloud_llm import CloudChatClient, from_config, test_connection
from src.adapters.llm import LLMError
from src.dao import DAO

ROOT = Path(__file__).resolve().parent.parent
KEY = "sk-unit-test-abcdefgh1234"


def _load_panel():
    spec = importlib.util.spec_from_file_location("demo_panel_settings", ROOT / "demo" / "server.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


PANEL = _load_panel()


class StubHandler(BaseHTTPRequestHandler):
    def log_message(self, *args) -> None:
        pass

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw.decode("utf-8"))
        except ValueError:
            body = {}
        self.server.calls.append({"path": self.path, "headers": dict(self.headers),
                                 "body": body})
        mode = self.server.mode
        if mode == "slow":
            import time
            time.sleep(0.35)
        if mode == "http_error":
            payload = {"error": {"message": f"bad key {self.server.calls[-1]['headers'].get('Authorization')}"}}
            self._reply(401, json.dumps(payload).encode())
            return
        if mode == "not_json":
            self._reply(200, b"not-json-at-all")
            return
        if mode == "empty":
            self._reply(200, json.dumps({"choices": [{"message": {"content": ""}}]}).encode())
            return
        if mode == "garbage":
            self._reply(200, b"{}")
            return
        self._reply(200, json.dumps({
            "choices": [{"message": {"content": '{"ok": true, "score": 0.7}'}}],
            "usage": {"total_tokens": 12},
        }).encode())

    def _reply(self, code: int, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (ConnectionAbortedError, BrokenPipeError, OSError):
            pass          # 客户端超时主动断开时，stub 不再抛堆栈


class ProviderAndValidationTests(unittest.TestCase):
    def test_provider_list_has_three_presets(self) -> None:
        ids = [p["id"] for p in ms.provider_list()]
        self.assertEqual(ids, ["deepseek", "siliconflow", "custom"])
        for p in ms.provider_list():
            self.assertNotIn("api_key", p["defaults"])
            self.assertNotIn("api_key", p)

    def test_preset_defaults(self) -> None:
        d = ms.preset_defaults("siliconflow")
        self.assertEqual(d["endpoint"], "https://api.siliconflow.cn")
        self.assertEqual(d["chat_path"], "/v1/chat/completions")
        self.assertEqual(d["model"], "Qwen/Qwen2.5-7B-Instruct")
        self.assertEqual(d["api_key"], "")
        self.assertFalse(d["enabled"])
        with self.assertRaises(ValueError):
            ms.preset_defaults("nope")

    def test_endpoint_rejects_insecure_and_internal(self) -> None:
        for bad in ("http://api.deepseek.com", "https://127.0.0.1", "https://localhost",
                    "https://10.1.2.3", "https://192.168.1.9", "https://[::1]",
                    "https://user:pw@api.example.com", "https://api.example.com/v1",
                    "https://api.example.com?x=1", "https://api.example.com#f", ""):
            _, err = ms.validate_patch({"endpoint": bad})
            self.assertIsNotNone(err, bad)

    def test_endpoint_accepts_public_https(self) -> None:
        clean, err = ms.validate_patch({"endpoint": "https://api.example.com:8443/"})
        self.assertIsNone(err)
        self.assertEqual(clean["endpoint"], "https://api.example.com:8443")

    def test_field_validation(self) -> None:
        cases = [
            ({"provider": "nope"}, "provider"),
            ({"chat_path": "v1/chat"}, "补全路径"),
            ({"chat_path": "/v1/chat?x=1"}, "补全路径"),
            ({"model": "a b"}, "模型名"),
            ({"model": ""}, "模型名"),
            ({"timeout": 1}, "timeout"),
            ({"timeout": True}, "timeout"),
            ({"temperature": 3}, "temperature"),
            ({"max_tokens": 5}, "max_tokens"),
            ({"max_tokens": 1.5}, "max_tokens"),
            ({"enabled": "yes"}, "enabled"),
            ({"api_key": "a b"}, "api_key"),
            ({"unknown": 1}, "未知字段"),
            ([], "对象"),
        ]
        for patch, needle in cases:
            _, err = ms.validate_patch(patch)
            self.assertIsNotNone(err, patch)
            self.assertIn(needle, err)

    def test_normalize_drops_unknown_keys(self) -> None:
        cfg = ms.normalize({"provider": "custom", "unknown": "x", "model": "m/1"})
        self.assertNotIn("unknown", cfg)
        self.assertEqual(cfg["provider"], "custom")
        self.assertEqual(cfg["model"], "m/1")


class SettingsStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.env = {"LEAD_CLOUD_API_KEY": "", "DEEPSEEK_API_KEY": "",
                    "SILICONFLOW_API_KEY": ""}

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_default_is_disabled_and_public_view_has_no_plaintext(self) -> None:
        cfg = ms.load_settings(self.root)
        self.assertFalse(cfg["enabled"])
        view = ms.public_view(cfg, self.env)
        self.assertNotIn("api_key", view)
        self.assertFalse(view["has_api_key"])
        self.assertEqual(view["api_key_source"], "none")

    def test_save_then_load_and_file_content(self) -> None:
        patch = {"provider": "deepseek", "endpoint": "https://api.deepseek.com",
                 "chat_path": "/chat/completions", "model": "deepseek-chat",
                 "api_key": KEY, "enabled": True, "timeout": 45}
        cfg, err = ms.save_settings(self.root, patch, operator="alice")
        self.assertIsNone(err)
        self.assertEqual(cfg["api_key"], KEY)
        path = ms.settings_path(self.root)
        self.assertTrue(path.is_file())
        raw = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(raw["api_key"], KEY)
        self.assertEqual(raw["updated_by"], "alice")
        loaded = ms.load_settings(self.root)
        self.assertEqual(ms.resolve_api_key(loaded, self.env), KEY)
        self.assertNotIn("api_key", ms.public_view(loaded, self.env))
        self.assertEqual(ms.public_view(loaded, self.env)["api_key_masked"],
                         ms.mask_key(KEY))
        self.assertEqual(ms.public_view(loaded, self.env)["api_key_source"], "file")

    def test_empty_key_keeps_existing(self) -> None:
        ms.save_settings(self.root, {"api_key": KEY, "enabled": True})
        cfg, err = ms.save_settings(self.root, {"model": "deepseek-reasoner"})
        self.assertIsNone(err)
        self.assertEqual(cfg["api_key"], KEY)
        self.assertEqual(cfg["model"], "deepseek-reasoner")

    def test_clear_key(self) -> None:
        ms.save_settings(self.root, {"api_key": KEY, "enabled": True})
        cfg, err = ms.save_settings(self.root, {"clear_key": True})
        self.assertIsNone(err)
        self.assertEqual(cfg["api_key"], "")
        self.assertFalse(ms.public_view(cfg, self.env)["has_api_key"])

    def test_provider_switch_fills_defaults(self) -> None:
        ms.save_settings(self.root, {"provider": "deepseek", "api_key": KEY})
        cfg, err = ms.save_settings(self.root, {"provider": "siliconflow"})
        self.assertIsNone(err)
        self.assertEqual(cfg["endpoint"], "https://api.siliconflow.cn")
        self.assertEqual(cfg["model"], "Qwen/Qwen2.5-7B-Instruct")
        self.assertEqual(cfg["api_key"], KEY, "切换 provider 不应丢密钥")

    def test_explicit_override_wins_on_provider_switch(self) -> None:
        cfg, err = ms.save_settings(self.root, {
            "provider": "custom", "endpoint": "https://llm.example.com",
            "chat_path": "/v1/chat/completions", "model": "my/model-1"})
        self.assertIsNone(err)
        self.assertEqual(cfg["endpoint"], "https://llm.example.com")
        self.assertEqual(cfg["model"], "my/model-1")

    def test_env_key_overrides_file(self) -> None:
        ms.save_settings(self.root, {"api_key": KEY})
        cfg = ms.load_settings(self.root)
        self.assertEqual(ms.resolve_api_key(cfg, {"LEAD_CLOUD_API_KEY": "sk-env-12345678"}),
                         "sk-env-12345678")
        self.assertEqual(ms.public_view(cfg, {"LEAD_CLOUD_API_KEY": "sk-env-12345678"})
                         ["api_key_source"], "env")

    def test_ready_reasons(self) -> None:
        cfg = ms.load_settings(self.root)
        ok, reason = ms.ready(cfg, self.env)
        self.assertFalse(ok)
        self.assertIn("未启用", reason)
        ms.save_settings(self.root, {"enabled": True})
        ok, reason = ms.ready(ms.load_settings(self.root), self.env)
        self.assertFalse(ok)
        self.assertIn("API Key", reason)
        ms.save_settings(self.root, {"api_key": KEY})
        self.assertEqual(ms.ready(ms.load_settings(self.root), self.env), (True, None))

    def test_atomic_write_no_tmp_left(self) -> None:
        ms.save_settings(self.root, {"api_key": KEY})
        self.assertFalse((self.root / "config" / "model_settings.json.tmp").exists())


class KeySourcePolicyTests(unittest.TestCase):
    """0.6.1：密钥来源策略——阻止用户级环境变量被静默继承。"""
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.file_key = "sk-file-only-abcdefgh1234"
        self.env_key = "sk-env-only-abcdefgh1234"
        self.env = {"LEAD_CLOUD_API_KEY": "", "DEEPSEEK_API_KEY": self.env_key,
                    "SILICONFLOW_API_KEY": ""}
        self.empty = {"LEAD_CLOUD_API_KEY": "", "DEEPSEEK_API_KEY": "",
                      "SILICONFLOW_API_KEY": ""}
        ms.save_settings(self.root, {"api_key": self.file_key, "enabled": True})

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_default_auto_inherits_env_key_and_names_it(self) -> None:
        cfg = ms.load_settings(self.root)
        self.assertEqual(cfg["key_source"], "auto")
        self.assertEqual(ms.resolve_api_key(cfg, self.env), self.env_key)
        view = ms.public_view(cfg, self.env)
        self.assertEqual(view["api_key_source"], "env")
        self.assertEqual(view["key_env_name"], "DEEPSEEK_API_KEY")
        self.assertTrue(view["env_key_present"])
        self.assertEqual(view["api_key_masked"], ms.mask_key(self.env_key))
        self.assertNotIn("api_key", view)
        self.assertNotIn(self.env_key, json.dumps(view, ensure_ascii=False))

    def test_file_mode_ignores_env_key(self) -> None:
        _, err = ms.save_settings(self.root, {"key_source": "file"})
        self.assertIsNone(err)
        cfg = ms.load_settings(self.root)
        self.assertEqual(cfg["key_source"], "file")
        self.assertEqual(ms.resolve_api_key(cfg, self.env), self.file_key)
        view = ms.public_view(cfg, self.env)
        self.assertEqual(view["api_key_source"], "file")
        self.assertEqual(view["api_key_masked"], ms.mask_key(self.file_key))
        self.assertTrue(view["env_key_present"], "环境变量仍在，但已不生效")
        self.assertNotIn(self.env_key, json.dumps(view, ensure_ascii=False))

    def test_env_mode_ignores_file_key(self) -> None:
        ms.save_settings(self.root, {"key_source": "env"})
        cfg = ms.load_settings(self.root)
        self.assertEqual(ms.resolve_api_key(cfg, self.env), self.env_key)
        self.assertEqual(ms.public_view(cfg, self.env)["api_key_source"], "env")
        self.assertEqual(ms.resolve_api_key(cfg, self.empty), "")
        self.assertIn("API Key", ms.ready(cfg, self.empty)[1])

    def test_file_mode_is_independent_of_env(self) -> None:
        ms.save_settings(self.root, {"key_source": "file"})
        cfg = ms.load_settings(self.root)
        self.assertEqual(ms.resolve_api_key(cfg, self.empty), self.file_key)
        self.assertEqual(ms.ready(cfg, self.empty), (True, None))

    def test_policy_is_persisted_without_touching_key(self) -> None:
        ms.save_settings(self.root, {"key_source": "file"})
        raw = json.loads(ms.settings_path(self.root).read_text(encoding="utf-8"))
        self.assertEqual(raw["key_source"], "file")
        self.assertEqual(raw["api_key"], self.file_key)

    def test_validate_rejects_unknown_policy(self) -> None:
        clean, err = ms.validate_patch({"key_source": "public"})
        self.assertEqual(clean, {})
        self.assertIn("key_source", err)

    def test_unknown_policy_normalizes_to_auto(self) -> None:
        self.assertEqual(ms.key_source_mode(ms.normalize({"key_source": "whatever"})), "auto")

    def test_preset_override_env_name_is_reported(self) -> None:
        cfg = ms.normalize({"provider": "siliconflow", "key_source": "env"})
        view = ms.public_view(cfg, {"SILICONFLOW_API_KEY": "sk-sf-1234567890abcd"})
        self.assertEqual(view["key_env_name"], "SILICONFLOW_API_KEY")
        self.assertEqual(view["api_key_source"], "env")


class CloudClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), StubHandler)
        cls.srv.calls = []
        cls.srv.mode = "ok"
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()
        cls.endpoint = f"http://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self) -> None:
        self.srv.calls.clear()
        self.srv.mode = "ok"

    def client(self, **kw) -> CloudChatClient:
        base = {"endpoint": self.endpoint, "chat_path": "/v1/chat/completions",
                "model": "stub-model", "api_key": KEY, "timeout": 2.0}
        base.update(kw)
        return CloudChatClient(**base)

    def test_request_shape_and_chat_json(self) -> None:
        data = self.client(json_mode=True, max_tokens=128, temperature=0.3).chat_json("SYS", "USR")
        self.assertEqual(data, {"ok": True, "score": 0.7})
        call = self.srv.calls[-1]
        self.assertEqual(call["path"], "/v1/chat/completions")
        self.assertEqual(call["headers"]["Authorization"], f"Bearer {KEY}")
        self.assertEqual(call["headers"]["Content-Type"], "application/json")
        body = call["body"]
        self.assertEqual(body["model"], "stub-model")
        self.assertEqual(body["messages"], [{"role": "system", "content": "SYS"},
                                            {"role": "user", "content": "USR"}])
        self.assertFalse(body["stream"])
        self.assertEqual(body["max_tokens"], 128)
        self.assertEqual(body["response_format"], {"type": "json_object"})

    def test_json_mode_off(self) -> None:
        self.client(json_mode=False).chat("S", "U")
        self.assertNotIn("response_format", self.srv.calls[-1]["body"])

    def test_endpoint_with_base_path(self) -> None:
        self.client(endpoint=self.endpoint + "/v1", chat_path="/v1/chat/completions").chat("S", "U")
        self.assertEqual(self.srv.calls[-1]["path"], "/v1/chat/completions")

    def test_missing_key_is_config_error(self) -> None:
        with self.assertRaises(LLMError) as cm:
            self.client(api_key="").chat("S", "U")
        self.assertEqual(cm.exception.kind, "config")

    def test_http_error_redacts_key(self) -> None:
        self.srv.mode = "http_error"
        with self.assertRaises(LLMError) as cm:
            self.client().chat("S", "U")
        self.assertEqual(cm.exception.kind, "http_error")
        self.assertNotIn(KEY, str(cm.exception))

    def test_invalid_response_and_empty_content(self) -> None:
        for mode, kind in (("not_json", "invalid_response"), ("empty", "empty_content"),
                           ("garbage", "empty_content")):
            self.srv.mode = mode
            with self.assertRaises(LLMError) as cm:
                self.client().chat("S", "U")
            self.assertEqual(cm.exception.kind, kind)

    def test_timeout_closes_socket(self) -> None:
        self.srv.mode = "slow"
        with self.assertRaises(LLMError) as cm:
            self.client(timeout=0.05).chat("S", "U")
        self.assertEqual(cm.exception.kind, "timeout")

    def test_from_config_and_probe(self) -> None:
        cfg = ms.client_config(ms.normalize({
            "provider": "custom", "endpoint": self.endpoint,
            "chat_path": "/v1/chat/completions", "model": "stub-model",
            "api_key": KEY, "timeout": 2.0, "json_mode": True}))
        client = from_config(cfg)
        result = test_connection(client)
        self.assertTrue(result["ok"])
        self.assertEqual(result["model"], "stub-model")
        self.assertIn('"ok": true', result["content_preview"])
        self.srv.mode = "http_error"
        failed = test_connection(client)
        self.assertFalse(failed["ok"])
        self.assertEqual(failed["kind"], "http_error")
        self.assertNotIn(KEY, failed["error"])


class PanelSettingsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        cls.dao = DAO(cls.root / "panel.db")
        cls.dao.init_db()
        cls.old_db, cls.old_root = PANEL.DB, PANEL.SETTINGS_ROOT
        PANEL.DB = cls.root / "panel.db"
        PANEL.SETTINGS_ROOT = cls.root
        PANEL.Handler.log_message = lambda *a: None
        PANEL._unittest_count = lambda: "300"
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), PANEL.Handler)
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.srv.shutdown()
        cls.srv.server_close()
        PANEL.DB, PANEL.SETTINGS_ROOT = cls.old_db, cls.old_root
        cls.tmp.cleanup()

    def setUp(self) -> None:
        path = ms.settings_path(self.root)
        if path.exists():
            path.unlink()

    def _headers(self, extra: dict | None = None) -> dict:
        h = {"X-Panel-Token": PANEL.SECURITY["token"]}
        if extra:
            h.update(extra)
        return h

    def call(self, path: str, method: str = "GET", payload: dict | None = None):
        data = json.dumps(payload, ensure_ascii=False).encode() if payload is not None else None
        h = self._headers({"Content-Type": "application/json"} if data else None)
        req = urllib.request.Request(self.base + path, data=data, headers=h, method=method)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_get_settings_is_desensitized(self) -> None:
        code, body = self.call("/api/settings/model")
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(len(body["providers"]), 3)
        self.assertNotIn("api_key", body["settings"])
        self.assertIn("api_key_masked", body["settings"])
        self.assertTrue(body["can_edit"])
        self.assertEqual(body["test_timeout"], 30.0)
        self.assertNotIn(KEY, json.dumps(body, ensure_ascii=False))

    def test_get_requires_panel_token(self) -> None:
        req = urllib.request.Request(self.base + "/api/settings/model")
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req, timeout=10)
        self.assertEqual(cm.exception.code, 403)

    def test_get_test_endpoint_is_post_only(self) -> None:
        code, body = self.call("/api/settings/model/test")
        self.assertEqual(code, 405)
        self.assertIn("POST", body["error"])

    def test_save_writes_and_never_returns_key(self) -> None:
        patch = {"provider": "deepseek", "endpoint": "https://api.deepseek.com",
                 "chat_path": "/chat/completions", "model": "deepseek-chat",
                 "api_key": KEY, "enabled": True}
        code, body = self.call("/api/settings/model", "POST", {"settings": patch})
        self.assertEqual(code, 200, body)
        self.assertTrue(body["ok"])
        self.assertNotIn(KEY, json.dumps(body, ensure_ascii=False))
        self.assertNotIn("api_key", body["settings"])
        self.assertTrue(body["settings"]["has_api_key"])
        self.assertTrue(body["settings"]["enabled"])
        self.assertEqual(ms.load_settings(self.root)["api_key"], KEY)
        with self.dao.connect() as conn:
            row = conn.execute("SELECT action, outcome, detail FROM audit_log "
                               "WHERE action = 'settings.model.save'").fetchone()
        self.assertIsNotNone(row)
        self.assertNotIn(KEY, json.dumps(dict(row), ensure_ascii=False))

    def test_save_key_source_policy_is_reflected_in_read(self) -> None:
        code, body = self.call("/api/settings/model", "POST",
                               {"settings": {"key_source": "file"}})
        self.assertEqual(code, 200, body)
        self.assertEqual(body["settings"]["key_source"], "file")
        self.assertNotIn("api_key", body["settings"])
        code, got = self.call("/api/settings/model")
        self.assertEqual(code, 200)
        self.assertEqual(got["settings"]["key_source"], "file")
        self.assertIn("key_env_name", got["settings"])
        self.assertEqual(ms.load_settings(self.root)["key_source"], "file")

    def test_save_rejects_bad_endpoint_before_writing(self) -> None:
        code, body = self.call("/api/settings/model", "POST",
                               {"settings": {"endpoint": "http://127.0.0.1"}})
        self.assertEqual(code, 400)
        self.assertIn("https", body["error"])
        self.assertFalse(ms.settings_path(self.root).exists())

    def test_test_endpoint_refuses_when_disabled(self) -> None:
        code, body = self.call("/api/settings/model/test", "POST", {"settings": {}})
        self.assertEqual(code, 400)
        self.assertIn("未启用", body["error"])
        self.assertNotIn("api_key", body["settings"])

    def test_test_endpoint_returns_probe_result_without_network(self) -> None:
        patch = {"provider": "custom", "endpoint": "https://llm.example.com",
                 "chat_path": "/v1/chat/completions", "model": "x/model",
                 "api_key": KEY, "enabled": True}
        fake = {"ok": True, "model": "x/model", "endpoint": "https://llm.example.com",
                "latency_ms": 123, "content_preview": '{"ok": true}', "usage": {}}
        with mock.patch("src.adapters.cloud_llm.test_connection", return_value=fake) as m:
            code, body = self.call("/api/settings/model/test", "POST", {"settings": patch})
        self.assertEqual(code, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["result"]["latency_ms"], 123)
        self.assertNotIn(KEY, json.dumps(body, ensure_ascii=False))
        self.assertFalse(ms.settings_path(self.root).exists(), "探测不得落盘")
        self.assertTrue(m.called)
        with self.dao.connect() as conn:
            row = conn.execute("SELECT action, outcome FROM audit_log "
                               "WHERE action = 'settings.model.test' "
                               "ORDER BY id DESC LIMIT 1").fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["outcome"], "ok")

    def test_strict_mode_requires_admin(self) -> None:
        PANEL.AUTH["mode"], PANEL.AUTH["strict"] = "strict", True
        try:
            code, body = self.call("/api/settings/model", "POST", {"settings": {"enabled": True}})
            self.assertEqual(code, 401)
            self.assertEqual(body["code"], "AUTH_REQUIRED")
            # 造一个 reviewer 会话令牌，验证非 admin 仍被拒绝
            store = PANEL.auth_store()
            store.create("bob", "reviewer", password="Demo-bob-2027")
            token, _ = store.issue_token("bob", note="panel test")
            h = self._headers({"Content-Type": "application/json",
                               "X-Operator-Token": token})
            req = urllib.request.Request(
                self.base + "/api/settings/model",
                data=json.dumps({"settings": {"enabled": True}}).encode(),
                headers=h, method="POST")
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(req, timeout=10)
            self.assertEqual(cm.exception.code, 403)
            self.assertIn("admin", cm.exception.read().decode("utf-8"))
        finally:
            PANEL.AUTH["mode"], PANEL.AUTH["strict"] = "off", False

    def test_settings_payload_in_snapshot_is_desensitized(self) -> None:
        patch = {"api_key": KEY, "enabled": True}
        self.call("/api/settings/model", "POST", {"settings": patch})
        payload = PANEL._settings_payload()
        self.assertNotIn(KEY, json.dumps(payload, ensure_ascii=False))
        self.assertTrue(payload["settings"]["has_api_key"])
        self.assertEqual(PANEL.PANEL_VERSION, "0.6.1 · 密钥来源策略")


if __name__ == "__main__":
    unittest.main()
