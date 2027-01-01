"""第 4 步验收：面板限速持久化 + 服务端分页 / 按需正文。

全离线：临时 DB + 本地 ThreadingHTTPServer（随机端口）；不触网、不连 Ollama。
覆盖：
- 登录失败计数落 audit_log（重启不归零、跨进程可见、窗口滑动、只数 auth.login/denied），
  达到阈值后面板返回 429（连正确口令也先被限速挡下）；
- `/api/snapshot` 的 `limit` / `cursor` 分页、`page` 元数据与 `aggregates` 全量口径；
- 草稿 / 回复列表只下发摘要（`excerpt`），正文按需 `/api/draft/<id>`、`/api/reply/<id>`；
- 详情读口默认脱敏，`raw=1` 仅 admin 且写 `privacy.view_raw` 审计。
"""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from http.server import ThreadingHTTPServer
from pathlib import Path

from src import auth, errors, privacy
from src.dao import DAO

ROOT = Path(__file__).resolve().parent.parent
AT = "2026-12-30 10:00:00"
EVIDENCE = ("我们想找品牌设计团队，需要报价，预算充足，本周尽快，"
            "找团队，有没有推荐，中小企业获客投放独立站")
CONTENT = "您好，看到您在找品牌设计团队，想了解是否方便进一步沟通。"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _draft_content(i: int) -> str:
    return f"您好，这是第 {i} 条待审草稿：{CONTENT}"


def _reply_body(i: int) -> str:
    return f"有兴趣，第 {i} 条回复可以聊聊合作方案，本周方便发个报价单。"


def _load_panel():
    spec = importlib.util.spec_from_file_location("demo_panel_step4",
                                                 ROOT / "demo" / "server.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


PANEL = _load_panel()


class _PanelCase(unittest.TestCase):
    """公共夹具：临时库 + 随机端口服务 + strict 账号（root 管理员 / rita 审核员）。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db = Path(cls.tmp.name) / "panel-step4.db"
        cls.dao = DAO(cls.db)
        cls.dao.init_db()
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
    def tearDownClass(cls) -> None:
        cls.srv.shutdown()
        cls.srv.server_close()
        PANEL.DB = cls.old_db
        PANEL.AUTH.clear()
        PANEL.AUTH.update(cls.old_auth)
        PANEL._unittest_count = cls.old_unittest
        cls.tmp.cleanup()

    def _headers(self, token: str | None = None, extra: dict | None = None) -> dict:
        headers = {"X-Panel-Token": PANEL.SECURITY["token"]}
        if token:
            headers["X-Operator-Token"] = token
        headers.update(extra or {})
        return headers

    def get(self, path: str, token: str | None = None):
        req = urllib.request.Request(self.base + path, method="GET",
                                     headers=self._headers(token))
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def post(self, path: str, payload: dict, token: str | None = None):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self.base + path, data=data, method="POST",
            headers=self._headers(token, {"Content-Type": "application/json"}))
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))


class PanelPagingDetailTest(_PanelCase):
    """分页 / 聚合 / 摘要 / 按需正文 / raw 审计。"""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.lead_ids = []
        for i in range(1, 8):
            r = cls.dao.record_creator(
                platform="rss", creator_id=f"u-{i}",
                homepage_url=f"https://example.com/u/{i}?utm=1", strategy="A",
                nickname=f"测试线索{i}", qualified=1, evidence=EVIDENCE,
                source_url=f"https://example.com/post/{i}", source_id=f"e-{i}")
            assert r.ok, r.to_json()
            cls.lead_ids.append(r.data["id"])
        with cls.dao.connect() as conn:
            conn.execute("UPDATE lead_creators SET score = 88, grade = 'A', "
                         "scored_at = '2026-12-30 10:00:00', stage = 'won' WHERE id = ?",
                         (cls.lead_ids[0],))
            conn.execute("UPDATE lead_creators SET score = 55, grade = 'C', "
                         "scored_at = '2026-12-30 10:05:00', stage = 'scored' WHERE id = ?",
                         (cls.lead_ids[1],))
        for i in range(1, 6):
            content = _draft_content(i)
            saved = cls.dao.create_draft({
                "draft_id": f"draft-s{i}", "lead_id": cls.lead_ids[i - 1],
                "content": content, "content_hash": _sha(content),
                "basis": json.dumps(["找品牌设计团队"], ensure_ascii=False),
                "evidence_hash": _sha(EVIDENCE), "model": "stub-model",
                "prompt_version": "draft-v1", "degraded": 0,
                "checks": json.dumps(["length"], ensure_ascii=False),
                "created_by": "step4", "created_at": AT})
            assert saved.ok, saved.to_json()
        with cls.dao.connect() as conn:
            for i in range(1, 5):
                body = _reply_body(i)
                conn.execute(
                    "INSERT INTO inbound_replies (reply_id, platform, account_id, channel,"
                    " external_id, request_id, target_id, match_status, body, body_hash,"
                    " intent) VALUES (?, 'fake', 'me@example.com', 'email', ?, NULL, ?, ?,"
                    " ?, ?, 'positive')",
                    (f"rpl-{i}", f"ext-{i}", f"bu-{i}",
                     "matched" if i <= 2 else "unmatched", body, _sha(body)))
            conn.execute(
                "INSERT INTO contact_requests (request_id, platform, account_id, target_id,"
                " target_type, channel, content_hash, content, state, evidence_level,"
                " authorized_at, draft_id) VALUES ('req-1', 'rss', 'me@example.com', 'u-1',"
                " 'creator', 'dm', ?, ?, 'authorized', 'platform-ack',"
                " '2026-12-30 12:00:00', 'draft-s1')", (_sha(CONTENT), CONTENT))
            conn.execute(
                "INSERT INTO contact_requests (request_id, platform, account_id, target_id,"
                " target_type, channel, content_hash, content, state, evidence_level)"
                " VALUES ('req-2', 'rss', 'me@example.com', 'u-2', 'creator', 'dm', ?, ?,"
                " 'platform_ack', 'platform-ack')", (_sha(CONTENT), CONTENT))
            conn.execute(
                "INSERT INTO conversions (conversion_id, lead_id, outcome, amount, operator,"
                " occurred_at, grade_at_record) VALUES ('conv-1', ?, 'won', 1000, 'tester',"
                " '2026-12-30 13:00:00', 'A')", (cls.lead_ids[0],))
            conn.execute(
                "INSERT INTO conversions (conversion_id, lead_id, outcome, amount, operator,"
                " occurred_at, grade_at_record) VALUES ('conv-2', ?, 'lost', NULL, 'tester',"
                " '2026-12-30 14:00:00', 'C')", (cls.lead_ids[1],))

    # ---- 分页 --------------------------------------------------------
    def test_default_page_is_untruncated_for_small_data(self):
        s = PANEL.snapshot()
        page = s["page"]
        self.assertEqual(page["limit"], PANEL.DEFAULT_PAGE_LIMIT)
        self.assertEqual(page["offset"], 0)
        self.assertFalse(page["truncated"])
        self.assertIsNone(page["next"])
        self.assertEqual(page["totals"]["leads"], 7)
        self.assertEqual(len(s["leads"]), 7)

    def test_cursor_walk_covers_all_rows_without_dup(self):
        seen: list[int] = []
        pages = 0
        cursor = None
        while True:
            s = PANEL.snapshot(limit=3, cursor=cursor)
            seen.extend(x["id"] for x in s["leads"])
            pages += 1
            cursor = s["page"]["next"]
            if not cursor:
                break
        self.assertEqual(pages, 3)                 # 7 条 / 每页 3 → 3 页
        self.assertEqual(len(seen), 7)
        self.assertEqual(sorted(seen), sorted(self.lead_ids))
        self.assertEqual(len(set(seen)), 7)
        # 同一游标反复访问幂等
        first = PANEL.snapshot(limit=3)
        again = PANEL.snapshot(limit=3, cursor=PANEL.encode_cursor(0))
        self.assertEqual([x["id"] for x in first["leads"]], [x["id"] for x in again["leads"]])

    def test_page_metadata_covers_every_paged_field(self):
        s = PANEL.snapshot(limit=2)
        self.assertEqual(set(s["page"]["totals"]), set(PANEL.PAGED_FIELDS))
        self.assertEqual(s["page"]["totals"]["drafts"], 5)
        self.assertEqual(s["page"]["totals"]["replies"], 4)
        self.assertEqual(s["page"]["totals"]["contact_requests"], 2)
        self.assertTrue(s["page"]["truncated"])
        self.assertTrue(all(len(s[k]) <= 2 for k in PANEL.PAGED_FIELDS))

    def test_cursor_and_limit_helpers(self):
        self.assertEqual(PANEL.decode_cursor(PANEL.encode_cursor(40)), 40)
        self.assertEqual(PANEL.decode_cursor(None), 0)
        self.assertEqual(PANEL.decode_cursor(""), 0)
        bad_prefix = base64.urlsafe_b64encode(b"x:3").decode().rstrip("=")
        for bad in ("!!!", bad_prefix, "a" * 80):
            with self.assertRaises(ValueError):
                PANEL.decode_cursor(bad)
        self.assertEqual(PANEL._parse_limit(None), PANEL.DEFAULT_PAGE_LIMIT)
        self.assertEqual(PANEL._parse_limit("5"), 5)
        self.assertEqual(PANEL._parse_limit("999999"), PANEL.MAX_PAGE_LIMIT)
        for bad_limit in ("0", "-3", "abc"):
            with self.assertRaises(ValueError):
                PANEL._parse_limit(bad_limit)

    # ---- 聚合 --------------------------------------------------------
    def test_aggregates_are_full_scope_and_paging_independent(self):
        full = PANEL.snapshot()
        a = full["aggregates"]
        self.assertEqual(a["leads"]["total"], 7)
        self.assertEqual(a["leads"]["scored"], 2)
        self.assertEqual(a["leads"]["by_grade"], {"A": 1, "C": 1, "D": 5})
        self.assertEqual(a["leads"]["by_stage"], {"won": 1, "scored": 1, "new": 5})
        self.assertEqual(a["drafts"]["total"], 5)
        self.assertEqual(a["drafts"]["by_state"], {"pending": 5})
        self.assertEqual(a["contact_requests"]["total"], 2)
        self.assertEqual(a["contact_requests"]["authorized"], 1)
        self.assertEqual(a["contact_requests"]["by_state"],
                         {"authorized": 1, "platform_ack": 1})
        self.assertEqual(a["replies"]["total"], 4)
        self.assertEqual(a["replies"]["by_match"], {"matched": 2, "unmatched": 2})
        self.assertEqual(a["conversions"]["total"], 2)
        self.assertEqual(a["conversions"]["by_outcome"], {"won": 1, "lost": 1})
        self.assertEqual(a["conversions"]["won_amount"], 1000)
        self.assertEqual(PANEL.snapshot(limit=1)["aggregates"], a,
                         "分页窗口不得改变全量聚合口径")

    # ---- 摘要与按需正文 ---------------------------------------------
    def test_summaries_have_no_bodies(self):
        s = PANEL.snapshot()
        self.assertTrue(s["drafts"] and s["replies"])
        for d in s["drafts"]:
            self.assertNotIn("content", d)
            self.assertTrue(d["has_content"])
            self.assertIn("excerpt", d)
        for r in s["replies"]:
            self.assertNotIn("body", r)
            self.assertTrue(r["has_body"])
            self.assertIn("excerpt", r)
        draft = next(d for d in s["drafts"] if d["draft_id"] == "draft-s1")
        self.assertEqual(draft["excerpt"], privacy.mask_text(_draft_content(1))[:80])
        self.assertEqual(draft["content_chars"], len(_draft_content(1)))
        reply = next(r for r in s["replies"] if r["reply_id"] == "rpl-1")
        self.assertEqual(reply["excerpt"], privacy.mask_text(_reply_body(1))[:80])
        blob = json.dumps(s, ensure_ascii=False)
        for i in range(1, 6):
            self.assertNotIn(_draft_content(i), blob)
        for i in range(1, 5):
            self.assertNotIn(_reply_body(i), blob)

    def test_detail_endpoints_mask_by_default(self):
        code, body = self.get("/api/draft/draft-s1", self.reviewer_token)
        self.assertEqual(code, 200, body)
        self.assertFalse(body["raw_view"])
        self.assertEqual(body["draft"]["content"], privacy.mask_text(_draft_content(1)))
        self.assertNotIn(_draft_content(1), json.dumps(body, ensure_ascii=False))

        code, body = self.get("/api/reply/rpl-1", self.reviewer_token)
        self.assertEqual(code, 200, body)
        self.assertFalse(body["raw_view"])
        self.assertEqual(body["reply"]["body"], privacy.mask_text(_reply_body(1)))
        self.assertEqual(body["reply"]["reply_id"], "rpl-1")

    def test_detail_requires_login_and_panel_token(self):
        self.assertEqual(self.get("/api/draft/draft-s1")[0], 401)
        req = urllib.request.Request(self.base + "/api/reply/rpl-1", method="GET",
                                     headers={"X-Operator-Token": self.reviewer_token})
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=10)
        self.assertEqual(ctx.exception.code, 403)

    def test_detail_not_found_and_bad_id(self):
        self.assertEqual(self.get("/api/draft/no-such", self.reviewer_token)[0], 404)
        self.assertEqual(self.get("/api/reply/no-such", self.reviewer_token)[0], 404)
        self.assertEqual(self.get("/api/draft/", self.reviewer_token)[0], 400)

    def test_detail_raw_only_admin_and_audited(self):
        for path in ("/api/draft/draft-s1?raw=1", "/api/reply/rpl-1?raw=1"):
            code, body = self.get(path, self.reviewer_token)
            self.assertEqual(code, 403, path)
            self.assertEqual(body["code"], errors.AUTH_DENIED)

        code, body = self.get("/api/draft/draft-s1?raw=1", self.admin_token)
        self.assertEqual(code, 200, body)
        self.assertTrue(body["raw_view"])
        self.assertEqual(body["draft"]["content"], _draft_content(1))

        code, body = self.get("/api/reply/rpl-1?raw=1", self.admin_token)
        self.assertEqual(code, 200, body)
        self.assertTrue(body["raw_view"])
        self.assertEqual(body["reply"]["body"], _reply_body(1))

        audit = auth.AuthStore(self.db).list_audit(action="privacy.view_raw")
        targets = {a["target"] for a in audit if a["operator"] == "root"}
        self.assertIn("draft:draft-s1", targets)
        self.assertIn("reply:rpl-1", targets)

    # ---- HTTP 分页参数 ------------------------------------------------
    def test_http_snapshot_limit_and_cursor(self):
        code, s = self.get("/api/snapshot?limit=2", self.reviewer_token)
        self.assertEqual(code, 200, s)
        self.assertEqual(s["page"]["limit"], 2)
        self.assertEqual(len(s["leads"]), 2)
        self.assertEqual(s["page"]["totals"]["leads"], 7)
        self.assertTrue(s["page"]["truncated"])
        nxt = s["page"]["next"]
        self.assertTrue(nxt)
        code, s2 = self.get(f"/api/snapshot?limit=2&cursor={nxt}", self.reviewer_token)
        self.assertEqual(code, 200, s2)
        self.assertEqual(s2["page"]["offset"], 2)
        self.assertEqual(s2["page"]["totals"]["leads"], 7)
        self.assertFalse({x["id"] for x in s["leads"]} & {x["id"] for x in s2["leads"]})

        code, s3 = self.get("/api/snapshot?limit=9999", self.reviewer_token)
        self.assertEqual(code, 200)
        self.assertEqual(s3["page"]["limit"], PANEL.MAX_PAGE_LIMIT)

        self.assertEqual(self.get("/api/snapshot?limit=0", self.reviewer_token)[0], 400)
        self.assertEqual(self.get("/api/snapshot?limit=abc", self.reviewer_token)[0], 400)
        self.assertEqual(self.get("/api/snapshot?cursor=!!!", self.reviewer_token)[0], 400)


class PersistentThrottleTest(_PanelCase):
    """登录限速：计数落 audit_log，重启不归零、跨进程可见。"""

    def setUp(self) -> None:
        PANEL.AUTH.update({"mode": "strict", "strict": True})
        with auth.AuthStore(self.db).connect() as conn:
            conn.execute("DELETE FROM audit_log WHERE action = 'auth.login'")

    def login(self, name: str, password: str):
        return self.post("/api/auth/login", {"name": name, "password": password})

    def test_failure_count_reads_audit_and_filters_scope(self):
        store = auth.AuthStore(self.db)
        self.assertEqual(store.login_failures(), 0)
        store.audit("auth.login", operator="rita", outcome="denied",
                    code=errors.AUTH_DENIED)
        store.audit("auth.login", operator="rita", outcome="ok")
        store.audit("auth.login", operator="rita", outcome="failed")
        store.audit("draft.review", operator="rita", outcome="denied",
                    code=errors.AUTH_DENIED)
        self.assertEqual(store.login_failures(), 1)
        self.assertEqual(store.login_failures(name="rita"), 1)
        self.assertEqual(store.login_failures(name="bob"), 0)

    def test_window_slides_and_threshold(self):
        store = auth.AuthStore(self.db)
        for _ in range(auth.LOGIN_MAX_FAILS):
            store.audit("auth.login", operator="rita", outcome="denied",
                        code=errors.AUTH_DENIED)
        self.assertEqual(store.login_failures(), auth.LOGIN_MAX_FAILS)
        self.assertTrue(store.login_throttled())
        later = datetime.now() + timedelta(minutes=auth.LOGIN_WINDOW_MINUTES + 1)
        self.assertEqual(store.login_failures(now=later), 0)
        self.assertFalse(store.login_throttled(now=later))

    def test_panel_returns_429_after_max_fails(self):
        for _ in range(auth.LOGIN_MAX_FAILS):
            code, body = self.login("rita", "wrongpass1")
            self.assertEqual(code, 401, body)
            self.assertEqual(body["code"], errors.AUTH_DENIED)
        code, body = self.login("rita", "rightpass1")
        self.assertEqual(code, 429, body)
        self.assertEqual(body["code"], "AUTH_THROTTLED")
        self.assertIn("10 分钟", body["error"])
        # 正确口令也先被限速挡下，不签发令牌
        self.assertNotIn("token", body)
        code, body = self.login("rita", "wrongpass1")
        self.assertEqual(code, 429)

    def test_no_in_memory_counter_and_visible_from_other_process(self):
        self.assertNotIn("_LOGIN_FAILS", vars(PANEL),
                         "失败计数不得再用进程内列表（重启会归零）")
        store = auth.AuthStore(self.db)
        for _ in range(auth.LOGIN_MAX_FAILS):
            store.audit("auth.login", operator="rita", outcome="denied",
                        code=errors.AUTH_DENIED)
        snippet = ("from src.auth import AuthStore\n"
                   f"s = AuthStore(r'{self.db}')\n"
                   "print(s.login_failures(), s.login_throttled())\n")
        proc = subprocess.run([sys.executable, "-c", snippet], cwd=ROOT,
                              capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), f"{auth.LOGIN_MAX_FAILS} True")


if __name__ == "__main__":
    unittest.main()
