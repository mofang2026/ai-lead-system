"""B 档验收：账号 / 角色 / 审计。

四层断言，全部离线（临时库 + 本地回环面板，不触网、不调模型）：

1. **口令与会话**：PBKDF2 派生可校验、脏数据不通过、令牌只在签发时可见、
   改口令/停用账号立即让旧会话失效；
2. **角色矩阵**：viewer < operator < reviewer < admin，越权给 AUTH_DENIED，
   未登录给 AUTH_MISSING，停用给 ACCOUNT_DISABLED——三者不折叠；
3. **注册表受控化**：strict 模式下自由文本 operator 被账号名覆盖，写动作留审计，
   被拒绝的调用也留 denied 痕（审计不是"只记成功"）；
4. **面板**：登录签发令牌 → 快照要求会话 → 子进程继承同一身份。
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from src import auth, errors
from src.dao import DAO
from src.registry import Registry, ToolSpec, build_registry, _p
from src.result import Result

ROOT = Path(__file__).resolve().parent.parent
AT = "2026-12-29 00:00:00"
EVIDENCE = ("我们想找品牌设计团队，需要报价，预算充足，本周尽快，"
            "找团队，有没有推荐，中小企业获客投放独立站")
CONTENT = "您好，看到您在找品牌设计团队，想了解是否方便进一步沟通。"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class AuthStoreCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "auth.db"
        DAO(self.db).init_db()
        self.store = auth.AuthStore(self.db)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_schema_migration_applied(self) -> None:
        import sqlite3
        with self.store.connect() as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            names = {r["name"] for r in conn.execute(
                "SELECT name FROM sqlite_master").fetchall()}
        self.assertEqual(version, 10)
        self.assertTrue({"operators", "operator_sessions", "audit_log"} <= names)
        DAO(self.db).init_db()          # 幂等：再跑一次不报错、不推进版本
        with self.store.connect() as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 10)

    def test_password_hash_roundtrip(self) -> None:
        stored = auth.hash_password("s3cret-pass")
        self.assertTrue(stored.startswith("pbkdf2_sha256$"))
        self.assertNotIn("s3cret-pass", stored)
        self.assertTrue(auth.verify_password(stored, "s3cret-pass"))
        self.assertFalse(auth.verify_password(stored, "s3cret-pas"))
        # 同口令不同盐 → 不同摘要（防彩虹表）
        self.assertNotEqual(auth.hash_password("s3cret-pass"), stored)

    def test_password_policy_and_dirty_data(self) -> None:
        with self.assertRaises(auth.AuthError) as ctx:
            auth.hash_password("short")
        self.assertEqual(ctx.exception.code, errors.INVALID_PARAMS)
        for broken in ("", "md5$1$a$b", "pbkdf2_sha256$1000$a$b", "pbkdf2_sha256$x$y$z"):
            self.assertFalse(auth.verify_password(broken, "whatever"))

    def test_operator_crud_and_case_insensitive_duplicate(self) -> None:
        account, plain = self.store.create("alice", "reviewer")
        self.assertEqual(account.role, "reviewer")
        self.assertEqual(len(plain), 12)                      # 随机一次性口令
        self.assertIsNotNone(self.store.get("ALICE"))          # 大小写不敏感
        with self.assertRaises(auth.AuthError) as ctx:
            self.store.create("Alice", "admin")
        self.assertEqual(ctx.exception.code, errors.DUPLICATE)
        with self.assertRaises(auth.AuthError) as ctx:
            self.store.create("bad name!", "admin")
        self.assertEqual(ctx.exception.code, errors.INVALID_PARAMS)
        with self.assertRaises(auth.AuthError) as ctx:
            self.store.create("bob", "root")
        self.assertEqual(ctx.exception.code, errors.INVALID_PARAMS)

    def test_login_paths_are_distinct(self) -> None:
        self.store.create("carol", "operator", password="carolpass")
        self.assertEqual(self.store.authenticate("carol", "carolpass").name, "carol")
        with self.assertRaises(auth.AuthError) as ctx:
            self.store.authenticate("carol", "wrongpass")
        self.assertEqual(ctx.exception.code, errors.AUTH_DENIED)
        with self.assertRaises(auth.AuthError) as ctx:
            self.store.authenticate("nobody", "whatever")
        self.assertEqual(ctx.exception.code, errors.AUTH_DENIED)
        self.store.set_status("carol", "disabled")
        with self.assertRaises(auth.AuthError) as ctx:
            self.store.authenticate("carol", "carolpass")
        self.assertEqual(ctx.exception.code, errors.ACCOUNT_DISABLED)

    def test_session_lifecycle(self) -> None:
        self.store.create("dave", "reviewer", password="davepass1")
        token, expires = self.store.issue_token("dave")
        self.assertEqual(self.store.resolve(token).name, "dave")
        self.assertTrue(expires)
        self.assertTrue(self.store.revoke(token))
        self.assertFalse(self.store.revoke(token))            # 重复吊销不再算成功
        with self.assertRaises(auth.AuthError) as ctx:
            self.store.resolve(token)
        self.assertEqual(ctx.exception.code, errors.AUTH_EXPIRED)
        self.assertIsNone(self.store.resolve_or_none(token))

    def test_session_invalidated_by_password_change_and_disable(self) -> None:
        self.store.create("erin", "admin", password="erinpass1")
        token, _ = self.store.issue_token("erin")
        self.store.set_password("erin", "erinpass2")
        with self.assertRaises(auth.AuthError) as ctx:
            self.store.resolve(token)
        self.assertEqual(ctx.exception.code, errors.AUTH_EXPIRED)

        token2, _ = self.store.issue_token("erin")
        self.store.set_status("erin", "disabled")
        # 停用会吊销所有会话：先撞到 AUTH_EXPIRED（会话已吊销），再登录才报 ACCOUNT_DISABLED
        with self.assertRaises(auth.AuthError) as ctx:
            self.store.resolve(token2)
        self.assertEqual(ctx.exception.code, errors.AUTH_EXPIRED)
        with self.assertRaises(auth.AuthError) as ctx:
            self.store.issue_token("erin")
        self.assertEqual(ctx.exception.code, errors.ACCOUNT_DISABLED)
        with self.assertRaises(auth.AuthError) as ctx:
            self.store.authenticate("erin", "erinpass2")
        self.assertEqual(ctx.exception.code, errors.ACCOUNT_DISABLED)

    def test_expired_session_rejected(self) -> None:
        self.store.create("frank", "operator", password="frankpass")
        token, _ = self.store.issue_token("frank")
        with self.store.connect() as conn:                    # 直接改成过去时间
            conn.execute("UPDATE operator_sessions SET expires_at = ? WHERE revoked_at IS NULL",
                         ("2000-01-01 00:00:00",))
        with self.assertRaises(auth.AuthError) as ctx:
            self.store.resolve(token)
        self.assertEqual(ctx.exception.code, errors.AUTH_EXPIRED)

    def test_role_matrix(self) -> None:
        viewer = auth.Account("v", "v", "viewer")
        operator = auth.Account("o", "o", "operator")
        reviewer = auth.Account("r", "r", "reviewer")
        admin = auth.Account("a", "a", "admin")
        self.assertEqual(auth.authorize(viewer, "read").name, "v")
        with self.assertRaises(auth.AuthError) as ctx:
            auth.authorize(viewer, "draft.review")
        self.assertEqual(ctx.exception.code, errors.AUTH_DENIED)
        self.assertEqual(auth.authorize(operator, "draft.generate").name, "o")
        with self.assertRaises(auth.AuthError):
            auth.authorize(operator, "draft.review")
        self.assertEqual(auth.authorize(reviewer, "draft.review").name, "r")
        with self.assertRaises(auth.AuthError):
            auth.authorize(reviewer, "contact.confirm")        # 提交/发送只给 admin
        self.assertEqual(auth.authorize(admin, "contact.confirm").name, "a")
        with self.assertRaises(auth.AuthError) as ctx:
            auth.authorize(None, "draft.review")
        self.assertEqual(ctx.exception.code, errors.AUTH_MISSING)
        with self.assertRaises(auth.AuthError) as ctx:
            auth.authorize(auth.Account("x", "x", "admin", "disabled"), "read")
        self.assertEqual(ctx.exception.code, errors.ACCOUNT_DISABLED)

    def test_every_write_tool_declares_permission(self) -> None:
        reg = build_registry(DAO(Path(self.tmp.name) / "specs.db"), None)
        missing = auth.unmapped_write_tools(reg.spec(n) for n in reg.names)
        self.assertEqual(missing, [], f"写工具未声明权限点：{missing}")

    def test_audit_detail_has_no_values(self) -> None:
        self.store.create("gina", "reviewer", password="ginapass1")
        self.store.audit("draft.review", operator="gina", role="reviewer",
                         target="draft_id=d-1", outcome="failed", code=errors.DRAFT_MISMATCH,
                         detail={"keys": ["draft_id"], "params_sha256": "x" * 64})
        rows = self.store.list_audit(limit=5)
        self.assertEqual(rows[0]["action"], "draft.review")
        self.assertEqual(rows[0]["outcome"], "failed")
        self.assertEqual(rows[0]["error_code"], errors.DRAFT_MISMATCH)
        self.assertEqual(self.store.list_audit(outcome="ok"), [])

    def test_mode_and_token_from_env(self) -> None:
        self.assertEqual(auth.mode_from_env({}), "off")
        self.assertEqual(auth.mode_from_env({"LEAD_AUTH": "strict"}), "strict")
        self.assertEqual(auth.mode_from_env({"LEAD_AUTH": "on"}), "strict")
        self.assertEqual(auth.mode_from_env({"LEAD_AUTH": "wat"}), "off")
        self.assertEqual(auth.token_from_env({"LEAD_AUTH_TOKEN": " t "}), "t")


class RegistryAuthCase(unittest.TestCase):
    """strict 模式下注册表的拦截与身份覆盖。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "reg.db"
        self.dao = DAO(self.db)
        self.dao.init_db()
        self.store = auth.AuthStore(self.db, strict=True)
        self.store.create("reviewer1", "reviewer", password="reviewpass")
        self.store.create("viewer1", "viewer", password="viewerpass")
        self.store.create("op1", "operator", password="operatorpass")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _registry(self, name: str | None) -> Registry:
        reg = Registry()
        reg.auth = self.store
        reg.actor = self.store.get(name) if name else None
        seen: list[dict] = []

        def handler(params: dict):
            from src.result import Result
            seen.append(params)
            return Result.success({"echo": params})

        reg.register(ToolSpec(
            name="probe.write", description="测试用写工具", capability="write",
            write=True, risk="low",
            params={"operator": _p("string", True), "draft_id": _p("string")},
            handler=handler))
        reg.register(ToolSpec(
            name="probe.high", description="测试用高风险动作", capability="write",
            write=True, risk="high", params={"operator": _p("string", True)},
            handler=handler))
        reg._seen = seen
        return reg

    def test_strict_requires_account(self) -> None:
        reg = self._registry(None)
        result = reg.call("probe.write", {"operator": "hacker", "draft_id": "d-1"})
        self.assertFalse(result.ok)
        self.assertEqual(result.error["code"], errors.AUTH_MISSING)
        self.assertEqual(reg._seen, [])                        # 没进 handler
        denied = self.store.list_audit(outcome="denied")
        self.assertEqual(len(denied), 1)
        self.assertEqual(denied[0]["action"], "probe.write")
        self.assertEqual(denied[0]["target"], "draft_id=d-1")

    def test_operator_is_overridden_by_account(self) -> None:
        reg = self._registry("reviewer1")
        result = reg.call("probe.write", {"operator": "hacker", "draft_id": "d-1"})
        self.assertTrue(result.ok, result.to_json())
        self.assertEqual(reg._seen[0]["operator"], "reviewer1")   # 冒名被覆盖
        ok_rows = [r for r in self.store.list_audit() if r["outcome"] == "ok"]
        self.assertEqual(ok_rows[0]["operator"], "reviewer1")
        self.assertEqual(ok_rows[0]["role"], "reviewer")

    def test_role_levels_enforced(self) -> None:
        viewer = self._registry("viewer1")
        result = viewer.call("probe.write", {"operator": "viewer1"})
        self.assertEqual(result.error["code"], errors.AUTH_DENIED)
        # 未在 TOOL_PERMISSIONS 声明的写工具按 write（operator）兜底
        op = self._registry("op1")
        self.assertTrue(op.call("probe.write", {"operator": "op1"}).ok)
        self.assertTrue(op.call("probe.high", {"operator": "op1"}).ok)

    def test_failed_write_is_audited(self) -> None:
        reg = Registry()
        reg.auth = self.store
        reg.actor = self.store.get("reviewer1")

        def boom(_params: dict):
            raise RuntimeError("db down")

        reg.register(ToolSpec(
            name="probe.boom", description="抛异常", capability="write", write=True,
            risk="low", params={"operator": _p("string", True)}, handler=boom))
        result = reg.call("probe.boom", {"operator": "reviewer1"})
        self.assertFalse(result.ok)
        self.assertEqual(result.error["code"], errors.DB_ERROR)
        rows = self.store.list_audit(outcome="failed")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["error_code"], errors.DB_ERROR)

    def test_non_strict_mode_keeps_free_text_but_audits(self) -> None:
        store = auth.AuthStore(self.db, strict=False)
        reg = Registry()
        reg.auth = store
        reg.register(ToolSpec(
            name="probe.free", description="自由文本", capability="write", write=True,
            risk="low", params={"operator": _p("string", True)},
            handler=lambda p: Result.success({"echo": p})))
        result = reg.call("probe.free", {"operator": "anyone"})
        self.assertTrue(result.ok)
        self.assertEqual(result.data["echo"]["operator"], "anyone")   # 不覆盖
        self.assertEqual(self.store.list_audit()[0]["operator"], "anyone")


class RegistryStrictEndToEndCase(unittest.TestCase):
    """真注册表 + 真草稿：reviewer 审核通过，operator 覆盖生效。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "e2e.db"
        self.dao = DAO(self.db)
        self.dao.init_db()
        self.store = auth.AuthStore(self.db, strict=True)
        self.store.create("hacker", "viewer", password="hackerpass")
        self.store.create("alice", "reviewer", password="alicepass1")
        lead = self.dao.record_creator(
            platform="rss", creator_id="u-e2e",
            homepage_url="https://example.com/u/e2e", strategy="A",
            qualified=1, evidence=EVIDENCE)
        self.lead_id = lead.data["id"]
        saved = self.dao.create_draft({
            "draft_id": "draft-e2e", "lead_id": self.lead_id, "content": CONTENT,
            "content_hash": _sha(CONTENT), "basis": json.dumps(["找品牌设计团队"]),
            "evidence_hash": _sha(self.dao.get_lead(self.lead_id)["evidence"]),
            "model": "stub", "prompt_version": "draft-v1", "degraded": 0,
            "checks": json.dumps(["length"]), "created_by": "seed", "created_at": AT})
        self.assertTrue(saved.ok, saved.to_json())

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _reg(self, name: str) -> Registry:
        from src.main import build
        token, _ = self.store.issue_token(name, hours=1)
        _, reg = build(self.db, auth_mode="strict", auth_token=token)
        return reg

    def test_viewer_cannot_review(self) -> None:
        reg = self._reg("hacker")
        result = reg.call("draft.review", {"draft_id": "draft-e2e",
                                           "state": "approved", "operator": "alice"})
        self.assertFalse(result.ok)
        self.assertEqual(result.error["code"], errors.AUTH_DENIED)
        self.assertEqual(self.dao.list_drafts()[0]["review_state"], "pending")

    def test_reviewer_approves_with_own_identity(self) -> None:
        reg = self._reg("alice")
        result = reg.call("draft.review", {"draft_id": "draft-e2e",
                                           "state": "approved", "operator": "hacker"})
        self.assertTrue(result.ok, result.to_json())
        self.assertEqual(result.data["reviewed_by"], "alice")     # 冒名被覆盖
        self.assertEqual(self.dao.list_drafts()[0]["review_state"], "approved")
        audit = self.store.list_audit()
        self.assertEqual(audit[0]["action"], "draft.review")
        self.assertEqual(audit[0]["operator"], "alice")

    def test_expired_token_is_not_silently_ignored(self) -> None:
        from src.main import build
        _, reg = build(self.db, auth_mode="strict", auth_token="not-a-real-token")
        result = reg.call("draft.review", {"draft_id": "draft-e2e",
                                           "state": "approved", "operator": "alice"})
        self.assertFalse(result.ok)
        self.assertEqual(result.error["code"], errors.AUTH_EXPIRED)


class AuthCliCase(unittest.TestCase):
    """CLI：账号管理、登录、strict 拦截与审计留痕。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "cli.db"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_cli(self, *args: str, env: dict | None = None) -> tuple[int, str]:
        base = dict(os.environ, PYTHONIOENCODING="utf-8", LEAD_AUTH="off")
        base.pop("LEAD_AUTH_TOKEN", None)
        base.update(env or {})
        proc = subprocess.run([sys.executable, "-m", "src.main", "--db", str(self.db), *args],
                              cwd=ROOT, env=base, capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")

    def test_full_cli_flow(self) -> None:
        code, out = self.run_cli("auth", "init", "--name", "admin", "--role", "admin",
                                 "--password", "adminpass1", "--json")
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(out)["operator"]["role"], "admin")

        code, out = self.run_cli("auth", "add", "--name", "bob", "--role", "reviewer", "--json")
        self.assertEqual(code, 0, out)
        shown = json.loads(out)["password"]
        self.assertEqual(len(shown), 12)

        code, out = self.run_cli("auth", "list", "--json")
        self.assertEqual(json.loads(out)["count"], 2)

        code, out = self.run_cli("auth", "login", "--name", "admin",
                                 "--password", "adminpass1", "--json")
        self.assertEqual(code, 0, out)
        token = json.loads(out)["token"]

        code, out = self.run_cli("auth", "whoami", "--json",
                                 env={"LEAD_AUTH_TOKEN": token})
        self.assertEqual(json.loads(out)["operator"]["name"], "admin")

        # strict：无令牌 → AUTH_MISSING；有令牌 → 正常返回
        code, out = self.run_cli("call", "lead.priority", "--params", "{}",
                                 env={"LEAD_AUTH": "strict"})
        self.assertEqual(code, 1)
        self.assertIn(errors.AUTH_MISSING, out)
        code, out = self.run_cli("call", "lead.priority", "--params", "{}",
                                 env={"LEAD_AUTH": "strict", "LEAD_AUTH_TOKEN": token})
        self.assertEqual(code, 0, out)

        code, out = self.run_cli("auth", "passwd", "--name", "bob", "--json")
        self.assertEqual(code, 0, out)
        code, out = self.run_cli("auth", "disable", "--name", "bob")
        self.assertEqual(code, 0, out)
        code, out = self.run_cli("auth", "login", "--name", "bob", "--password", "whatever1")
        self.assertEqual(code, 1)

        code, out = self.run_cli("auth", "audit", "--limit", "20")
        self.assertIn("auth.login", out)
        self.assertIn("AUTH_MISSING", out)                    # 未登录的调用也留痕

        code, out = self.run_cli("auth", "logout", "--token", token)
        self.assertEqual(code, 0, out)
        code, out = self.run_cli("call", "lead.priority", "--params", "{}",
                                 env={"LEAD_AUTH": "strict", "LEAD_AUTH_TOKEN": token})
        self.assertEqual(code, 1)
        self.assertIn(errors.AUTH_EXPIRED, out)


def _load_panel():
    spec = importlib.util.spec_from_file_location("demo_panel_server_b1",
                                                 ROOT / "demo" / "server.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


PANEL = _load_panel()


class PanelAuthCase(unittest.TestCase):
    """面板：auto 判定、登录签发令牌、快照 401、动作带身份。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db = Path(cls.tmp.name) / "panel-auth.db"
        DAO(cls.db).init_db()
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
        PANEL.AUTH.update({"mode": "off", "strict": False})
        cls.tmp.cleanup()

    def setUp(self) -> None:
        self.store = auth.AuthStore(self.db)
        PANEL.AUTH.update({"mode": "off", "strict": False})
        self._clear_login_failures()

    def tearDown(self) -> None:
        PANEL.AUTH.update({"mode": "off", "strict": False})
        self._clear_login_failures()

    def _clear_login_failures(self) -> None:
        """第 4 步：限速计数持久化在 audit_log，测试之间清掉 auth.login / denied 行。"""
        with self.store.connect() as conn:
            conn.execute("DELETE FROM audit_log "
                         "WHERE action = 'auth.login' AND outcome = 'denied'")

    def _headers(self, extra: dict | None = None) -> dict:
        headers = {"X-Panel-Token": PANEL.SECURITY["token"]}
        headers.update(extra or {})
        return headers

    def call(self, path: str, payload: dict | None = None, headers: dict | None = None):
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        hdrs = self._headers(headers)
        if data is not None:
            hdrs["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=hdrs,
                                     method="GET" if data is None else "POST")
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def _account(self) -> None:
        for name, role, pwd in (("admin", "admin", "adminpass1"),
                                ("alice", "reviewer", "alicepass1"),
                                ("vera", "viewer", "viewerpass1")):
            if self.store.get(name) is None:
                self.store.create(name, role, password=pwd)

    def test_auto_mode_follows_operator_table(self) -> None:
        with self.store.connect() as conn:                    # 先清空，验证「无账号 → off」
            conn.execute("DELETE FROM operator_sessions")
            conn.execute("DELETE FROM operators")
        self.assertEqual(PANEL.detect_auth_mode("auto"), "off")
        self._account()
        self.assertEqual(PANEL.detect_auth_mode("auto"), "strict")
        self.assertEqual(PANEL.detect_auth_mode("off"), "off")
        self.assertEqual(PANEL.detect_auth_mode("strict"), "strict")

    def test_snapshot_requires_login_when_strict(self) -> None:
        self._account()
        PANEL.AUTH.update({"mode": "strict", "strict": True})
        code, body = self.call("/api/snapshot")
        self.assertEqual(code, 401)
        self.assertEqual(body["code"], "AUTH_REQUIRED")
        self.assertNotIn("leads", body)                       # 未登录不返回任何业务数据

        code, body = self.call("/api/auth/login", {"name": "alice", "password": "alicepass1"})
        self.assertEqual(code, 200, body)
        token = body["token"]
        code, snap = self.call("/api/snapshot", headers={"X-Operator-Token": token})
        self.assertEqual(code, 200)
        self.assertEqual(snap["auth"]["operator"]["name"], "alice")
        self.assertTrue(snap["auth"]["strict"])
        # reviewer 能看到账号表与审计
        self.assertTrue(any(o["name"] == "admin" for o in snap["auth"]["operators"]))

    def test_wrong_password_is_audited_and_rejected(self) -> None:
        self._account()
        PANEL.AUTH.update({"mode": "strict", "strict": True})
        code, body = self.call("/api/auth/login", {"name": "alice", "password": "nope"})
        self.assertEqual(code, 401)
        self.assertEqual(body["code"], errors.AUTH_DENIED)
        denied = self.store.list_audit(outcome="denied")
        self.assertEqual(denied[0]["action"], "auth.login")

    def test_disabled_account_or_logout_rejects_token_immediately(self) -> None:
        """P1 回归：面板不得缓存身份——停用 / 登出后旧令牌必须立刻 401（无需重启）。"""
        self._account()
        PANEL.AUTH.update({"mode": "strict", "strict": True})
        code, body = self.call("/api/auth/login", {"name": "alice", "password": "alicepass1"})
        self.assertEqual(code, 200, body)
        token = body["token"]
        hdr = {"X-Operator-Token": token}
        self.assertEqual(self.call("/api/snapshot", headers=hdr)[0], 200)   # 预热：若有缓存此刻已命中
        self.assertEqual(self.call("/api/auth/whoami", headers=hdr)[0], 200)

        # 只把账号置为 disabled（不吊销会话）：若面板缓存身份，这里会误放行 200
        with self.store.connect() as conn:
            conn.execute("UPDATE operators SET status = 'disabled' WHERE name = 'alice'")
        try:
            code, body = self.call("/api/snapshot", headers=hdr)
            self.assertEqual(code, 401)
            self.assertEqual(body["code"], "AUTH_REQUIRED")
            self.assertEqual(self.call("/api/auth/whoami", headers=hdr)[0], 401)
        finally:
            with self.store.connect() as conn:
                conn.execute("UPDATE operators SET status = 'active' WHERE name = 'alice'")
        self.assertEqual(self.call("/api/snapshot", headers=hdr)[0], 200)

        code, _ = self.call("/api/auth/logout", {"token": token}, headers=hdr)
        self.assertEqual(code, 200)
        self.assertEqual(self.call("/api/snapshot", headers=hdr)[0], 401)
        self.assertEqual(self.call("/api/auth/whoami", headers=hdr)[0], 401)

    def test_viewer_cannot_run_commands(self) -> None:
        self._account()
        PANEL.AUTH.update({"mode": "strict", "strict": True})
        code, body = self.call("/api/auth/login", {"name": "vera", "password": "viewerpass1"})
        token = body["token"]
        code, body = self.call("/api/run", {"name": "tools"},
                               headers={"X-Operator-Token": token})
        self.assertEqual(code, 403)
        self.assertEqual(body["code"], errors.AUTH_DENIED)

    def test_action_overrides_operator_in_strict_mode(self) -> None:
        self._account()
        PANEL.AUTH.update({"mode": "strict", "strict": True})
        lead = DAO(self.db).record_creator(
            platform="rss", creator_id="u-panel-auth",
            homepage_url="https://example.com/u/pa", strategy="A",
            qualified=1, evidence=EVIDENCE)
        self.assertTrue(lead.ok, lead.to_json())
        dao = DAO(self.db)
        dao.create_draft({
            "draft_id": "draft-panel-auth", "lead_id": lead.data["id"], "content": CONTENT,
            "content_hash": _sha(CONTENT), "basis": json.dumps(["找品牌设计团队"]),
            "evidence_hash": _sha(dao.get_lead(lead.data["id"])["evidence"]),
            "model": "stub", "prompt_version": "draft-v1", "degraded": 0,
            "checks": json.dumps(["length"]), "created_by": "seed", "created_at": AT})

        _, body = self.call("/api/auth/login", {"name": "alice", "password": "alicepass1"})
        token = body["token"]
        code, body = self.call("/api/action", {
            "action": "draft.review",
            "params": {"draft_id": "draft-panel-auth", "state": "approved",
                       "operator": "someone-else"}},
            headers={"X-Operator-Token": token})
        self.assertEqual(code, 200, body)
        self.assertTrue(body["ok"], body)
        self.assertEqual(body["operator"], "alice")
        self.assertEqual(body["calls"][0]["result"]["data"]["reviewed_by"], "alice")

        # 同一动作换成 viewer 令牌 → 注册表按角色拒绝（面板不自己判角色）
        _, body = self.call("/api/auth/login", {"name": "vera", "password": "viewerpass1"})
        vtoken = body["token"]
        dao2 = DAO(self.db)
        dao2.create_draft({
            "draft_id": "draft-panel-auth-2", "lead_id": lead.data["id"], "content": CONTENT,
            "content_hash": _sha(CONTENT), "basis": json.dumps(["找品牌设计团队"]),
            "evidence_hash": _sha(dao2.get_lead(lead.data["id"])["evidence"]),
            "model": "stub", "prompt_version": "draft-v1", "degraded": 0,
            "checks": json.dumps(["length"]), "created_by": "seed", "created_at": AT})
        code, body = self.call("/api/action", {
            "action": "draft.review",
            "params": {"draft_id": "draft-panel-auth-2", "state": "approved"}},
            headers={"X-Operator-Token": vtoken})
        self.assertEqual(code, 200, body)
        self.assertFalse(body["ok"])
        self.assertEqual(body["calls"][0]["result"]["error"]["code"], errors.AUTH_DENIED)


if __name__ == "__main__":
    unittest.main()
