"""W5 审核台验收：写动作白名单、参数校验、审核闸门、批量不绕过 guard、快照字段。

全离线：临时 DB + 本地 ThreadingHTTPServer（随机端口），不依赖本机 Ollama，
不发送任何外部平台请求；`contact.confirm`（提交/发送）从不在白名单内。
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from src import privacy
from src.dao import DAO

ROOT = Path(__file__).resolve().parent.parent
AT = "2026-12-29 00:00:00"
EVIDENCE = ("我们想找品牌设计团队，需要报价，预算充足，本周尽快，"
            "找团队，有没有推荐，中小企业获客投放独立站")
CONTENT = "您好，看到您在找品牌设计团队，想了解是否方便进一步沟通。"
BASIS = ["找品牌设计团队"]


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _load_panel():
    spec = importlib.util.spec_from_file_location("demo_panel_server",
                                                 ROOT / "demo" / "server.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


PANEL = _load_panel()


class W5PanelCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db = Path(cls.tmp.name) / "w5-panel.db"
        cls.dao = DAO(cls.db)
        cls.dao.init_db()
        cls.old_db = PANEL.DB
        PANEL.DB = cls.db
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
        PANEL.DB = cls.old_db
        cls.tmp.cleanup()

    def _lead(self, creator_id: str = "u-1") -> int:
        r = self.dao.record_creator(
            platform="rss", creator_id=creator_id,
            homepage_url=f"https://example.com/u/{creator_id}", strategy="A",
            qualified=1, evidence=EVIDENCE,
            source_url="https://example.com/post/1", source_id=f"e-{creator_id}")
        self.assertTrue(r.ok, r.to_json())
        return r.data["id"]

    def _draft(self, lead_id: int, tag: str) -> str:
        evidence = self.dao.get_lead(lead_id)["evidence"]
        row = {
            "draft_id": f"draft-{tag}", "lead_id": lead_id,
            "content": CONTENT, "content_hash": _sha(CONTENT),
            "basis": json.dumps(BASIS, ensure_ascii=False),
            "evidence_hash": _sha(evidence),
            "model": "stub-model", "prompt_version": "draft-v1", "degraded": 0,
            "checks": json.dumps(["length", "no_link"], ensure_ascii=False),
            "created_by": "w5-test", "created_at": AT,
        }
        saved = self.dao.create_draft(row)
        self.assertTrue(saved.ok, saved.to_json())
        return row["draft_id"]

    def _headers(self, extra: dict | None = None) -> dict:
        """面板令牌：所有 /api/* 请求都要带；测试直接从模块读取进程内令牌。"""
        headers = {"X-Panel-Token": PANEL.SECURITY["token"]}
        if extra:
            headers.update(extra)
        return headers

    def get(self, path: str):
        req = urllib.request.Request(self.base + path, headers=self._headers(),
                                     method="GET")
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def post(self, payload: dict | None = None, *, raw: bytes | None = None):
        data = raw if raw is not None else json.dumps(
            payload or {}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(self.base + "/api/action", data=data,
                                     headers=self._headers(
                                         {"Content-Type": "application/json"}),
                                     method="POST")
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def action(self, name: str, params: dict):
        return self.post({"action": name, "params": params})


class TestActionWhitelist(W5PanelCase):
    def test_submit_never_exposed(self):
        tools = {spec["tool"] for spec in PANEL.ACTION_SPECS.values()}
        self.assertNotIn("contact.confirm", tools)
        self.assertNotIn("contact.confirm", PANEL.ACTION_SPECS)
        self.assertFalse(PANEL.snapshot()["panel"]["submit_exposed"])
        self.assertEqual(set(PANEL.ACTION_SPECS),
                         {"draft.review", "draft.review_batch",
                          "draft.generate", "contact.preview"})

    def test_unknown_action_rejected(self):
        calls, err = PANEL.validate_action("contact.confirm", {})
        self.assertIsNone(calls)
        self.assertIn("白名单", err)
        code, body = self.action("contact.confirm", {})
        self.assertEqual(code, 400)
        self.assertIn("白名单", body["error"])

    def test_non_string_action_rejected(self):
        self.assertIn("字符串", PANEL.validate_action(["x"], {})[1])

    def test_missing_operator_rejected(self):
        self.assertIn("operator", PANEL.validate_action(
            "draft.review", {"draft_id": "d", "state": "approved"})[1])
        code, body = self.action("draft.review", {"draft_id": "d", "state": "approved"})
        self.assertEqual(code, 400)

    def test_invalid_state_and_blank_operator_rejected(self):
        self.assertIn("只能取", PANEL.validate_action(
            "draft.review", {"draft_id": "d", "state": "auto", "operator": "a"})[1])
        self.assertIn("不能为空", PANEL.validate_action(
            "draft.review", {"draft_id": "d", "state": "approved", "operator": "  "})[1])

    def test_note_rules_and_unknown_params(self):
        base = {"draft_id": "d", "state": "approved", "operator": "alice"}
        self.assertIn("单行", PANEL.validate_action(
            "draft.review", dict(base, note="a\nb"))[1])
        self.assertIn("长度上限", PANEL.validate_action(
            "draft.review", dict(base, note="x" * 201))[1])
        self.assertIn("未知参数", PANEL.validate_action(
            "draft.review", dict(base, content="想偷偷换正文"))[1])

    def test_lead_id_must_be_integer(self):
        for bad in (True, "1", 1.5):
            self.assertIn("integer", PANEL.validate_action(
                "draft.generate", {"lead_id": bad})[1])

    def test_batch_validation(self):
        self.assertIn("非空数组", PANEL.validate_action(
            "draft.review_batch", {"state": "approved", "operator": "a"})[1])
        self.assertIn("上限", PANEL.validate_action(
            "draft.review_batch", {"draft_ids": ["d"] * (PANEL.MAX_BATCH + 1),
                                  "state": "approved", "operator": "a"})[1])
        self.assertIn("字符串", PANEL.validate_action(
            "draft.review_batch", {"draft_ids": ["d", 7],
                                   "state": "approved", "operator": "a"})[1])

    def test_batch_expands_to_one_call_each(self):
        calls, err = PANEL.validate_action(
            "draft.review_batch", {"draft_ids": ["a", "b"], "state": "rejected",
                                   "operator": "bob", "note": "不合格"})
        self.assertIsNone(err)
        self.assertEqual(len(calls), 2)
        self.assertEqual([p["draft_id"] for _, p in calls], ["a", "b"])
        self.assertTrue(all(t == "draft.review" for t, _ in calls))
        self.assertTrue(all(p["operator"] == "bob" for _, p in calls))

    def test_preview_requires_authorized_by_and_hides_content(self):
        self.assertIn("authorized_by", PANEL.validate_action(
            "contact.preview", {"draft_id": "d"})[1])
        calls, err = PANEL.validate_action(
            "contact.preview", {"draft_id": "d", "authorized_by": "alice"})
        self.assertIsNone(err)
        params = calls[0][1]
        self.assertEqual(params["_build"], "preview_from_draft")
        self.assertNotIn("content", params)
        self.assertNotIn("target_id", params)
        self.assertNotIn("platform", params)

    def test_preview_params_come_from_bound_lead(self):
        lead_id = self._lead("u-preview")
        did = self._draft(lead_id, "preview")
        params, err = PANEL.preview_params(self.db, {
            "draft_id": did, "authorized_by": "alice", "authorized": True})
        self.assertIsNone(err)
        self.assertEqual(params["platform"], "rss")
        self.assertEqual(params["target_id"], "u-preview")
        self.assertEqual(params["content"], CONTENT)
        self.assertEqual(params["authorized_by"], "alice")
        self.assertNotIn("source_url", params)   # 不伪造来源

    def test_preview_params_reject_unknown_draft(self):
        params, err = PANEL.preview_params(self.db, {
            "draft_id": "draft-missing", "authorized_by": "alice"})
        self.assertIsNone(params)
        self.assertIn("不存在", err)
        code, body = self.action("contact.preview",
                                 {"draft_id": "draft-missing", "authorized_by": "alice"})
        self.assertEqual(code, 400)
        self.assertIn("不存在", body["error"])


class TestHttpSurface(W5PanelCase):
    def test_snapshot_has_w5_fields(self):
        code, s = self.get("/api/snapshot")
        self.assertEqual(code, 200)
        for key in ("panel", "priority", "lead_events", "drafts", "contactable",
                    "scoring", "eval_v2", "eval_compare", "tables"):
            self.assertIn(key, s)
        self.assertEqual(s["panel"]["version"], PANEL.PANEL_VERSION)
        self.assertEqual(len(s["panel"]["write_actions"]), 4)
        self.assertEqual(s["user_version"], 10)
        self.assertEqual(len(s["tables"]), 22)
        self.assertIn("operator_sessions", s["tables"])
        self.assertIn("privacy_requests", s["tables"])
        self.assertIn("retention", s)

    def test_snapshot_has_migration_ledger(self):
        # 工程化第 2 批：面板可巡视迁移台账，且 checksum 与 sql/ 文件一致
        code, s = self.get("/api/snapshot")
        self.assertEqual(code, 200)
        self.assertIn("migrations", s)
        rows = s["migrations"]
        self.assertEqual(len(rows), 10)
        self.assertEqual([r["version"] for r in rows], list(range(1, 11)))
        for row in rows:
            f = ROOT / "sql" / row["name"]
            self.assertEqual(row["checksum"],
                             hashlib.sha256(f.read_bytes()).hexdigest())
        self.assertEqual(rows[-1]["source"], "migration")
        self.assertEqual(rows[0]["source"], "backfill")
        self.assertIn("schema_migrations", s["tables"])
        self.assertEqual(s["tables"]["schema_migrations"], 10)

    def test_file_read_still_restricted(self):
        code, body = self.get("/api/file?path=pyproject.toml")
        self.assertEqual(code, 403)
        self.assertIn("只允许", body["error"])

    def test_post_other_path_404(self):
        req = urllib.request.Request(self.base + "/api/nope", data=b"{}",
                                     headers=self._headers(
                                         {"Content-Type": "application/json"}),
                                     method="POST")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=10)
        self.assertEqual(ctx.exception.code, 404)

    def test_bad_body_rejected(self):
        self.assertEqual(self.post(raw=b"")[0], 400)
        self.assertEqual(self.post(raw=b"not json")[0], 400)
        self.assertEqual(self.post(raw=b"[]")[0], 400)

    def test_action_params_must_be_object(self):
        code, body = self.post({"action": "draft.review", "params": []})
        self.assertEqual(code, 400)
        self.assertIn("params", body["error"])


class TestPanelSecurity(W5PanelCase):
    """P0 回归：CSRF 与最小鉴权。

    面板只绑 127.0.0.1 并不等于安全——同机进程能被诱导、任意网页能向本机发简单请求。
    这里把四道闸门都钉住：Host 回环、令牌、同源 Origin、JSON Content-Type。
    """

    def _raw(self, path: str, *, method: str = "GET", headers: dict | None = None,
             data: bytes | None = None) -> tuple[int, str]:
        req = urllib.request.Request(self.base + path, data=data,
                                     headers=headers or {}, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.status, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", "replace")

    def test_host_whitelist(self):
        for ok in ("127.0.0.1:8765", "localhost", "[::1]:8765", "127.0.0.1"):
            self.assertTrue(PANEL.host_allowed(ok), ok)
        for bad in ("evil.example:8765", "192.168.1.9:8765", "", None):
            self.assertFalse(PANEL.host_allowed(bad), bad)

    def test_snapshot_requires_token(self):
        code, body = self._raw("/api/snapshot")
        self.assertEqual(code, 403)
        self.assertIn("令牌", body)

    def test_write_requires_token(self):
        payload = {"action": "draft.review_batch",
                   "params": {"draft_ids": ["d-1"], "state": "approved",
                              "operator": "attacker"}}
        code, body = self._raw("/api/action", method="POST",
                               headers={"Content-Type": "application/json"},
                               data=json.dumps(payload).encode("utf-8"))
        self.assertEqual(code, 403)
        self.assertIn("令牌", body)

    def test_wrong_token_rejected(self):
        code, _ = self._raw("/api/snapshot", headers={"X-Panel-Token": "wrong-token"})
        self.assertEqual(code, 403)

    def test_text_plain_simple_request_rejected(self):
        """跨站可用 text/plain 发「简单请求」绕过预检；必须 415 而不是执行。"""
        code, body = self._raw("/api/action", method="POST",
                               headers={"Content-Type": "text/plain",
                                        "X-Panel-Token": PANEL.SECURITY["token"]},
                               data=b'{"action":"draft.review_batch","params":{}}')
        self.assertEqual(code, 415)
        self.assertIn("application/json", body)

    def test_cross_origin_rejected(self):
        code, body = self._raw("/api/action", method="POST",
                               headers={"Content-Type": "application/json",
                                        "X-Panel-Token": PANEL.SECURITY["token"],
                                        "Origin": "http://evil.example"},
                               data=b'{"action":"draft.review","params":{}}')
        self.assertEqual(code, 403)
        self.assertIn("Origin", body)

    def test_same_origin_allowed(self):
        code, _ = self._raw("/api/snapshot", headers={
            "X-Panel-Token": PANEL.SECURITY["token"], "Origin": self.base})
        self.assertEqual(code, 200)

    def test_get_run_not_allowed(self):
        code, body = self._raw("/api/run?name=tools",
                               headers={"X-Panel-Token": PANEL.SECURITY["token"]})
        self.assertEqual(code, 405)
        self.assertIn("POST", body)

    def test_post_run_requires_token(self):
        code, _ = self._raw("/api/run", method="POST",
                            headers={"Content-Type": "application/json"},
                            data=b'{"name":"tools"}')
        self.assertEqual(code, 403)

    def test_index_carries_token_but_snapshot_does_not(self):
        code, html = self._raw("/", headers={"X-Panel-Token": PANEL.SECURITY["token"]})
        self.assertEqual(code, 200)
        self.assertIn('name="panel-token"', html)
        self.assertIn(PANEL.SECURITY["token"], html)
        _, snap = self.get("/api/snapshot")
        self.assertNotIn(PANEL.SECURITY["token"], json.dumps(snap, ensure_ascii=False))

    def test_health_is_public_and_data_free(self):
        code, body = self._raw("/api/health")
        self.assertEqual(code, 200)
        self.assertIn("ai-lead-demo", body)
        self.assertNotIn("tools", body)


class TestReviewFlow(W5PanelCase):
    def setUp(self):
        # 每个用例独立线索与草稿，避免用例间状态串味
        self.lead_id = self._lead(f"u-{self._testMethodName}")
        self.did = self._draft(self.lead_id, self._testMethodName)

    def test_review_writes_operator_time_note(self):
        code, body = self.action("draft.review", {
            "draft_id": self.did, "state": "approved",
            "operator": "alice", "note": "basis 与原文一致"})
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["count"], 1)
        self.assertEqual(body["calls"][0]["tool"], "draft.review")
        row = self.dao.get_draft(self.did)
        self.assertEqual(row["review_state"], "approved")
        self.assertEqual(row["reviewed_by"], "alice")
        self.assertEqual(row["review_note"], "basis 与原文一致")
        self.assertIsNotNone(row["reviewed_at"])

    def test_terminal_state_never_rolls_back(self):
        self.action("draft.review", {"draft_id": self.did,
                                    "state": "approved", "operator": "alice"})
        code, body = self.action("draft.review", {"draft_id": self.did,
                                                  "state": "rejected", "operator": "bob"})
        self.assertEqual(code, 200)
        self.assertFalse(body["ok"])
        self.assertEqual(body["calls"][0]["result"]["error"]["code"], "DUPLICATE")
        self.assertEqual(self.dao.get_draft(self.did)["review_state"], "approved")
        self.assertEqual(self.dao.get_draft(self.did)["reviewed_by"], "alice")

    def test_batch_review_each_call_goes_through_guard(self):
        second = self._draft(self.lead_id, self._testMethodName + "-2")
        third = self._draft(self.lead_id, self._testMethodName + "-3")
        # 先让 third 进入终态，批量里应逐条独立失败，不影响前两条
        self.action("draft.review", {"draft_id": third,
                                    "state": "approved", "operator": "alice"})
        code, body = self.action("draft.review_batch", {
            "draft_ids": [self.did, second, third],
            "state": "rejected", "operator": "bob"})
        self.assertEqual(code, 200)
        self.assertEqual(body["count"], 3)
        self.assertFalse(body["ok"])
        codes = [(c["result"].get("error") or {}).get("code") for c in body["calls"]]
        self.assertEqual(codes, [None, None, "DUPLICATE"])
        self.assertEqual(self.dao.get_draft(self.did)["review_state"], "rejected")
        self.assertEqual(self.dao.get_draft(second)["review_state"], "rejected")
        self.assertEqual(self.dao.get_draft(third)["review_state"], "approved")

    def test_review_does_not_preview_or_send(self):
        self.action("draft.review", {"draft_id": self.did,
                                     "state": "approved", "operator": "alice"})
        with self.dao.connect() as conn:
            n = conn.execute("SELECT COUNT(*) AS n FROM contact_requests").fetchone()["n"]
        self.assertEqual(n, 0)


class TestAuthorizationGate(W5PanelCase):
    def setUp(self):
        self.lead_id = self._lead(f"u-{self._testMethodName}")
        self.did = self._draft(self.lead_id, self._testMethodName)

    def test_preview_before_review_blocked(self):
        code, body = self.action("contact.preview", {
            "draft_id": self.did, "authorized_by": "alice", "authorized": True})
        self.assertEqual(code, 200)
        self.assertFalse(body["ok"])
        self.assertEqual(body["calls"][0]["result"]["error"]["code"],
                         "DRAFT_REVIEW_REQUIRED")

    def test_preview_after_review_stops_at_authorized(self):
        self.action("draft.review", {"draft_id": self.did,
                                     "state": "approved", "operator": "alice"})
        code, body = self.action("contact.preview", {
            "draft_id": self.did, "authorized_by": "alice", "authorized": True})
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"], json.dumps(body, ensure_ascii=False))
        data = body["calls"][0]["result"]["data"]
        self.assertEqual(data["state"], "authorized")
        self.assertEqual(data["draft_id"], self.did)
        self.assertIsNone(data["receipt_path"])
        with self.dao.connect() as conn:
            row = conn.execute(
                "SELECT * FROM contact_requests WHERE request_id = ?",
                (data["request_id"],)).fetchone()
        self.assertEqual(row["state"], "authorized")
        self.assertEqual(row["authorized_by"], "alice")
        self.assertIsNotNone(row["authorized_at"])
        self.assertIsNone(row["submitted_at"])
        self.assertEqual(row["content_hash"], _sha(CONTENT))

    def test_response_never_echoes_draft_content(self):
        self.action("draft.review", {"draft_id": self.did,
                                     "state": "approved", "operator": "alice"})
        _, body = self.action("contact.preview", {
            "draft_id": self.did, "authorized_by": "alice", "authorized": True})
        text = json.dumps(body, ensure_ascii=False)
        self.assertNotIn(CONTENT, text)
        self.assertIn("content_len", body["calls"][0]["params"])
        self.assertIn("<json>", body["calls"][0]["cmd"])  # 占位，正文不进命令回显

    def test_snapshot_shows_authorization_trace(self):
        self.action("draft.review", {"draft_id": self.did,
                                     "state": "approved", "operator": "alice"})
        self.action("contact.preview", {"draft_id": self.did,
                                        "authorized_by": "alice", "authorized": True})
        _, s = self.get("/api/snapshot")
        row = [r for r in s["contact_requests"] if r["draft_id"] == self.did]
        self.assertEqual(len(row), 1)
        self.assertEqual(row[0]["authorized_by"], "alice")
        self.assertIsNotNone(row[0]["authorized_at"])
        self.assertEqual(s["drafts"][0]["review_state"], "approved")
        self.assertEqual(s["drafts"][0]["reviewed_by"], "alice")
        # 第 1 步：面板读出口默认脱敏；第 4 步：列表只下发摘要，正文按需 /api/draft/<id>
        self.assertNotIn("content", s["drafts"][0])
        self.assertEqual(s["drafts"][0]["excerpt"], privacy.mask_text(CONTENT))
        self.assertNotIn(CONTENT, json.dumps(s, ensure_ascii=False))


class TestHeadProbe(W5PanelCase):
    """HEAD 探活：只回头不带 body；/ 与 /api/health 回 200，其余 404。"""

    def head(self, path: str):
        req = urllib.request.Request(self.base + path, headers=self._headers(),
                                     method="HEAD")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.headers, exc.read()

    def test_root_head_200_no_body(self):
        status, headers, body = self.head("/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers.get("Content-Type", ""))
        self.assertGreater(int(headers.get("Content-Length", 0)), 0)
        self.assertEqual(body, b"", "HEAD 不应返回 body")

    def test_health_head_200_no_body(self):
        status, headers, body = self.head("/api/health")
        self.assertEqual(status, 200)
        self.assertIn("application/json", headers.get("Content-Type", ""))
        self.assertGreater(int(headers.get("Content-Length", 0)), 0)
        self.assertEqual(body, b"")

    def test_unknown_head_404(self):
        status, _, body = self.head("/api/not-exist")
        self.assertEqual(status, 404)
        self.assertEqual(body, b"")

    def test_bad_host_head_denied(self):
        req = urllib.request.Request(self.base + "/", headers={"Host": "evil.example.com"},
                                     method="HEAD")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                status = resp.status
        except urllib.error.HTTPError as exc:
            status = exc.code
        self.assertEqual(status, 403)


class TestConsoleKeyword(W5PanelCase):
    """控制台自定义关键词：只放行 keyword，严格校验，白名单命令与只读边界不变。"""

    def run_cmd(self, payload: dict) -> tuple[int, dict]:
        req = urllib.request.Request(
            self.base + "/api/run",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"X-Panel-Token": PANEL.SECURITY["token"],
                     "Content-Type": "application/json"},
            method="POST")
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_validate_rules(self):
        for value, want in (("软件开发", "软件开发"), ("  AI 工具  ", "AI 工具"),
                            (None, None), ("", None), ("   ", None)):
            got, err = PANEL.validate_run_keyword(value)
            self.assertIsNone(err, f"{value!r}: {err}")
            self.assertEqual(got, want)
        for value in (123, ["软件开发"], "--strategy B", "-x",
                      "a" * (PANEL.MAX_RUN_KEYWORD_CHARS + 1), "a\nb", "a\x00b"):
            _, err = PANEL.validate_run_keyword(value)
            self.assertIsNotNone(err, f"{value!r} 应被拒绝")

    def test_keyword_overrides_discover(self):
        code, body = self.run_cmd({"name": "discover", "keyword": "软件开发"})
        self.assertEqual(code, 200, body)
        self.assertTrue(body["ok"], body)
        self.assertIn("--keyword 软件开发", body["cmd"])
        self.assertNotIn("品牌设计", body["cmd"])

    def test_empty_keyword_uses_command_default(self):
        code, body = self.run_cmd({"name": "discover"})
        self.assertEqual(code, 200, body)
        self.assertIn("--keyword 品牌设计", body["cmd"])

    def test_keyword_rejected_on_other_commands(self):
        for name in ("tools", "selftest", "weekly"):
            code, body = self.run_cmd({"name": name, "keyword": "软件开发"})
            self.assertEqual(code, 400, (name, body))
            self.assertIn("不支持自定义关键词", body["error"])

    def test_invalid_keyword_rejected(self):
        for kw in ("--strategy B", "a" * 61, "x\ny", 123):
            code, body = self.run_cmd({"name": "discover", "keyword": kw})
            self.assertEqual(code, 400, (kw, body))

    def test_whitelist_still_closed(self):
        code, body = self.run_cmd({"name": "contact.confirm", "keyword": "软件开发"})
        self.assertEqual(code, 400)
        self.assertIn("白名单", body["error"])
        self.assertIn("discover_software", PANEL.COMMANDS)
        self.assertEqual(PANEL.RUN_KEYWORD_COMMANDS,
                         frozenset({"discover", "discover_software"}))


if __name__ == "__main__":
    unittest.main()
