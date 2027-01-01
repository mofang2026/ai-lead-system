"""账号 / 角色 / 审计（B 档，迁移 008）。

设计口径（与项目既有的「默认不发 / 默认不升级」一致）：

1. **默认不改变行为**：`LEAD_AUTH` 未设置时 `operator` 仍是自由文本（本地单用户 CLI
   与既有验收基线不变），只**追加审计行**；`LEAD_AUTH=strict` 才强制账号 + 角色，
   并把 `operator` / `created_by` / `authorized_by` 一律覆盖成登录账号名（防冒名）。
2. **角色最小化**：`viewer < operator < reviewer < admin`。每个写工具映射到一个权限点
   （`TOOL_PERMISSIONS`），映射缺项按 `write`（operator）兜底，并由巡检 `auth-perm`
   把缺项当 error 拦住——新增写工具必须先声明权限，不能默认放行给 admin 之外的人。
3. **不存明文**：口令 PBKDF2-HMAC-SHA256（随机盐 + 26 万次迭代，格式自带算法与参数，
   便于以后升级）；会话只存 `sha256(token)`，令牌原文只在签发时回显一次。
4. **审计不含隐私**：只记 谁 / 何时 / 哪个动作 / 对象 ID / 结果与错误码 / 参数名列表 +
   参数 sha256；不记正文、不记凭据、不记任何参数值。
5. **审计不阻断业务**：审计写入异常被吞掉（只影响可追溯性），绝不让工具调用失败。

`operator_sessions.expires_at` 与审计时间都用 `'YYYY-MM-DD HH:MM:SS'` 本地时间，
与库里既有时间列口径一致（字典序即时间序，可直接比较）。
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import secrets
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping

from src import errors

# ---- 口令与会话参数 ---------------------------------------------------
ROLES = ("viewer", "operator", "reviewer", "admin")
ROLE_LEVEL = {"viewer": 1, "operator": 2, "reviewer": 3, "admin": 4}
ROLE_LABEL = {"viewer": "只读", "operator": "执行", "reviewer": "审核", "admin": "管理员"}

PBKDF2_ALGO = "pbkdf2_sha256"
PBKDF2_ITERATIONS = 260_000
_MIN_ITERATIONS = 100_000          # 校验时低于此值视为脏数据（防被改弱）
MIN_PASSWORD_LEN = 8
NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{1,39}$")
SESSION_HOURS = 12.0
MAX_SESSION_HOURS = 168.0          # 最长 7 天
AUDIT_KEEP_DEFAULT = 50
# 登录限速（第 4 步）：计数口径落 audit_log（action='auth.login' AND outcome='denied'），
# 因此重启不归零、多进程（面板 + CLI）共享同一份事实；窗口滑动、不走额外内存状态。
LOGIN_WINDOW_MINUTES = 10
LOGIN_MAX_FAILS = 8

# ---- 权限点 → 最低角色 -----------------------------------------------
# 只在这里维护一次；注册表与面板都按工具名查 TOOL_PERMISSIONS。
PERMISSION_ROLE: dict[str, str] = {
    "read": "viewer",
    "write": "operator",
    "draft.generate": "operator",
    "draft.review": "reviewer",
    "contact.preview": "operator",
    "contact.advance": "reviewer",
    "contact.confirm": "admin",        # 提交/发送：最高门槛，不进面板白名单
    "conversion.record": "operator",
    "schedule.register": "admin",
    "platform.prepare": "admin",
    "verify.install": "admin",
    "verify.login": "admin",
    "operator.manage": "admin",
    "audit.read": "reviewer",
    "backup.run": "admin",
    "forget": "admin",                 # 数据主体删除：最高门槛
}

# 写工具 → 权限点。巡检 auth-perm 会把「写工具但没出现在这里」当 error。
TOOL_PERMISSIONS: dict[str, str] = {
    "lead.record_creator": "write",
    "lead.record_post": "write",
    "lead.score": "write",
    "draft.generate": "draft.generate",
    "draft.review": "draft.review",
    "reply.poll": "write",
    "contact.preview": "contact.preview",
    "contact.advance": "contact.advance",
    "contact.confirm": "contact.confirm",
    "conversion.record": "conversion.record",
    "conversion.feedback": "write",
    "report.write": "write",
    "report.daily": "write",
    "report.weekly": "write",
    "followup.add": "write",
    "followup.resolve": "write",
    "schedule.register": "schedule.register",
    "schedule.run": "write",
    "verify.install": "verify.install",
    "verify.login": "verify.login",
    "platform.prepare": "platform.prepare",
    "lead.forget": "forget",
}

# 审计里允许出现的「对象 ID」参数，按优先级取第一个命中项作为 target
_TARGET_KEYS = ("draft_id", "request_id", "conversion_id", "reply_id", "lead_id",
                "schedule_id", "id", "target_id", "name", "company")
_OPERATOR_KEYS = ("operator", "created_by", "authorized_by")
OPERATOR_KEYS = _OPERATOR_KEYS    # 供注册表做「身份覆盖」用


class AuthError(Exception):
    """账号/角色相关的显式失败；code 取 src.errors 中的错误码。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message

    def result(self):
        from src.result import Result
        return Result.failure(self.code, self.message,
                              evidence={"source": "auth"})


@dataclass(frozen=True)
class Account:
    name: str
    display_name: str
    role: str
    status: str = "active"

    @property
    def level(self) -> int:
        return ROLE_LEVEL.get(self.role, 0)

    @property
    def active(self) -> bool:
        return self.status == "active"

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "display_name": self.display_name,
                "role": self.role, "role_label": ROLE_LABEL.get(self.role, self.role),
                "status": self.status}


# ---- 口令派生 ---------------------------------------------------------

def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64d(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def hash_password(password: str, *, salt: bytes | None = None,
                  iterations: int = PBKDF2_ITERATIONS) -> str:
    """派生口令；格式 `pbkdf2_sha256$迭代$盐$摘要`，自带参数便于以后调参。"""
    if not isinstance(password, str) or len(password) < MIN_PASSWORD_LEN:
        raise AuthError(errors.INVALID_PARAMS, f"口令至少 {MIN_PASSWORD_LEN} 位")
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"{PBKDF2_ALGO}${iterations}${_b64e(salt)}${_b64e(digest)}"


def verify_password(stored: str, password: str) -> bool:
    """校验口令；脏数据一律 False（不抛异常，避免把格式问题暴露给调用方）。"""
    try:
        algo, iterations, salt, digest = str(stored).split("$")
        if algo != PBKDF2_ALGO:
            return False
        rounds = int(iterations)
        if rounds < _MIN_ITERATIONS:
            return False
        expected = _b64d(digest)
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                                     _b64d(salt), rounds)
        return secrets.compare_digest(actual, expected)
    except (ValueError, TypeError, binascii.Error):
        return False


_DUMMY: dict[str, str] = {}


def _dummy_hash() -> str:
    """账号不存在时也算一次派生，避免用响应时间枚举账号。"""
    if "v" not in _DUMMY:
        _DUMMY["v"] = hash_password("__no_such_operator__")
    return _DUMMY["v"]


def _now() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _parse_ts(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def permission_for(tool: str, spec: Any = None) -> str:
    """工具 → 权限点；未声明的写工具按 `write` 兜底，未声明的读工具按 `read`。"""
    if tool in TOOL_PERMISSIONS:
        return TOOL_PERMISSIONS[tool]
    if spec is not None and getattr(spec, "write", False):
        return "write"
    return "read"


def authorize(actor: Account | None, permission: str) -> Account:
    """校验角色是否够权限点；不够就抛 AuthError（不返回布尔，避免调用方忘记判断）。"""
    if actor is None:
        need = ROLE_LABEL.get(PERMISSION_ROLE.get(permission, "admin"), "管理员")
        raise AuthError(errors.AUTH_MISSING,
                        f"需要登录账号：{permission} 需 {need} 及以上角色")
    if not actor.active:
        raise AuthError(errors.ACCOUNT_DISABLED, f"账号已停用：{actor.name}")
    need_level = ROLE_LEVEL.get(PERMISSION_ROLE.get(permission, "admin"), 4)
    if actor.level < need_level:
        need = PERMISSION_ROLE.get(permission, "admin")
        raise AuthError(errors.AUTH_DENIED,
                        f"角色 {actor.role} 无 {permission} 权限（需 {need}）")
    return actor


def mode_from_env(env: Mapping[str, str] | None = None) -> str:
    """`LEAD_AUTH=strict` 才强制；其余一律 off，保证本地单用户用法不变。"""
    e = os.environ if env is None else env
    value = (e.get("LEAD_AUTH") or "").strip().lower()
    return "strict" if value in ("strict", "on", "1", "true") else "off"


def token_from_env(env: Mapping[str, str] | None = None) -> str:
    e = os.environ if env is None else env
    return (e.get("LEAD_AUTH_TOKEN") or "").strip()


def _target_of(params: Mapping[str, Any]) -> str:
    for key in _TARGET_KEYS:
        value = params.get(key)
        if value not in (None, ""):
            return f"{key}={value}"
    return ""


def _detail_of(params: Mapping[str, Any]) -> str:
    """只留参数名与整体摘要，不留值（正文/口令/凭据都不进审计）。"""
    payload = json.dumps(params, ensure_ascii=False, sort_keys=True, default=str)
    return json.dumps({"keys": sorted(params)[:24],
                       "params_sha256": hashlib.sha256(payload.encode("utf-8")).hexdigest()},
                      ensure_ascii=False)


class AuthStore:
    """账号与会话的唯一读写入口（自带连接，不走 DAO，避免继续加胖 dao.py）。"""

    def __init__(self, db_path: str | Path, *, strict: bool = False) -> None:
        self.db_path = Path(db_path)
        self.strict = bool(strict)

    # ---- 连接 ------------------------------------------------------
    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA synchronous = NORMAL")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    # ---- 账号 ------------------------------------------------------
    def create(self, name: str, role: str, *, password: str | None = None,
               display_name: str = "") -> tuple[Account, str]:
        """建账号；不传口令时生成一次性随机口令并回传（调用方负责只回显一次）。"""
        name = (name or "").strip()
        if not NAME_PATTERN.match(name):
            raise AuthError(errors.INVALID_PARAMS,
                            "账号名 2–40 位，只允许字母数字与 . _ @ -")
        if role not in ROLES:
            raise AuthError(errors.INVALID_PARAMS, f"角色只能是 {list(ROLES)}")
        plain = password if password else secrets.token_urlsafe(9)
        digest = hash_password(plain)
        now = _now()
        try:
            with self.connect() as conn:
                conn.execute(
                    "INSERT INTO operators (name, display_name, role, password_hash, "
                    "status, created_at, updated_at) VALUES (?,?,?,?,'active',?,?)",
                    (name, (display_name or name).strip(), role, digest, now, now))
        except sqlite3.IntegrityError:
            raise AuthError(errors.DUPLICATE, f"账号已存在：{name}") from None
        return Account(name, (display_name or name).strip(), role, "active"), plain

    def _row(self, name: str) -> sqlite3.Row | None:
        with self.connect() as conn:
            return conn.execute(
                "SELECT * FROM operators WHERE name = ? COLLATE NOCASE",
                ((name or "").strip(),)).fetchone()

    def get(self, name: str) -> Account | None:
        row = self._row(name)
        if row is None:
            return None
        return Account(row["name"], row["display_name"], row["role"], row["status"])

    def list_operators(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT name, display_name, role, status, created_at, last_seen_at "
                "FROM operators ORDER BY role DESC, name").fetchall()
        return [dict(r) for r in rows]

    def count_active(self) -> int:
        with self.connect() as conn:
            return conn.execute(
                "SELECT COUNT(*) AS n FROM operators WHERE status = 'active'"
            ).fetchone()["n"]

    def set_password(self, name: str, password: str | None = None) -> tuple[Account, str]:
        plain = password if password else secrets.token_urlsafe(9)
        digest = hash_password(plain)
        row = self._row(name)
        if row is None:
            raise AuthError(errors.INVALID_PARAMS, f"账号不存在：{name}")
        with self.connect() as conn:
            conn.execute("UPDATE operators SET password_hash = ?, updated_at = ? "
                         "WHERE id = ?", (digest, _now(), row["id"]))
            # 改口令即吊销该账号所有未过期会话，旧令牌立刻失效
            conn.execute("UPDATE operator_sessions SET revoked_at = ? "
                         "WHERE operator_id = ? AND revoked_at IS NULL",
                         (_now(), row["id"]))
        return Account(row["name"], row["display_name"], row["role"], row["status"]), plain

    def set_status(self, name: str, status: str) -> Account:
        if status not in ("active", "disabled"):
            raise AuthError(errors.INVALID_PARAMS, "status 只能是 active / disabled")
        row = self._row(name)
        if row is None:
            raise AuthError(errors.INVALID_PARAMS, f"账号不存在：{name}")
        now = _now()
        with self.connect() as conn:
            conn.execute("UPDATE operators SET status = ?, updated_at = ? WHERE id = ?",
                         (status, now, row["id"]))
            if status == "disabled":
                conn.execute("UPDATE operator_sessions SET revoked_at = ? "
                             "WHERE operator_id = ? AND revoked_at IS NULL",
                             (now, row["id"]))
        return Account(row["name"], row["display_name"], row["role"], status)

    def authenticate(self, name: str, password: str) -> Account:
        """口令登录；失败分别给 AUTH_DENIED / ACCOUNT_DISABLED，不折叠成一句。"""
        row = self._row(name)
        if row is None:
            verify_password(_dummy_hash(), password or "")   # 等时，防账号枚举
            raise AuthError(errors.AUTH_DENIED, "账号或口令不正确")
        if not verify_password(row["password_hash"], password or ""):
            raise AuthError(errors.AUTH_DENIED, "账号或口令不正确")
        if row["status"] != "active":
            raise AuthError(errors.ACCOUNT_DISABLED, f"账号已停用：{row['name']}")
        with self.connect() as conn:
            conn.execute("UPDATE operators SET last_seen_at = ? WHERE id = ?",
                         (_now(), row["id"]))
        return Account(row["name"], row["display_name"], row["role"], row["status"])

    # ---- 会话 ------------------------------------------------------
    def issue_token(self, name: str, *, hours: float = SESSION_HOURS,
                    note: str = "") -> tuple[str, str]:
        row = self._row(name)
        if row is None:
            raise AuthError(errors.INVALID_PARAMS, f"账号不存在：{name}")
        if row["status"] != "active":
            raise AuthError(errors.ACCOUNT_DISABLED, f"账号已停用：{row['name']}")
        hours = max(0.1, min(float(hours), MAX_SESSION_HOURS))
        token = secrets.token_urlsafe(32)
        now = datetime.now().astimezone()
        expires = (now + timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
        with self.connect() as conn:
            conn.execute("DELETE FROM operator_sessions WHERE expires_at < ?", (_now(),))
            conn.execute(
                "INSERT INTO operator_sessions (token_hash, operator_id, created_at, "
                "expires_at, note) VALUES (?,?,?,?,?)",
                (token_hash(token), row["id"], now.strftime("%Y-%m-%d %H:%M:%S"),
                 expires, (note or "")[:120]))
        return token, expires

    def resolve(self, token: str) -> Account:
        """按令牌取账号；过期/吊销/停用分别上报。"""
        if not isinstance(token, str) or not token.strip():
            raise AuthError(errors.AUTH_MISSING, "缺少会话令牌")
        with self.connect() as conn:
            row = conn.execute(
                "SELECT o.name, o.display_name, o.role, o.status, s.expires_at, s.revoked_at "
                "FROM operator_sessions s JOIN operators o ON o.id = s.operator_id "
                "WHERE s.token_hash = ?", (token_hash(token.strip()),)).fetchone()
        if row is None:
            raise AuthError(errors.AUTH_EXPIRED, "会话不存在或已失效，请重新登录")
        if row["revoked_at"]:
            raise AuthError(errors.AUTH_EXPIRED, "会话已登出或被吊销，请重新登录")
        expires = _parse_ts(row["expires_at"])
        if expires is None or expires < datetime.now().astimezone().replace(tzinfo=None):
            raise AuthError(errors.AUTH_EXPIRED, "会话已过期，请重新登录")
        if row["status"] != "active":
            raise AuthError(errors.ACCOUNT_DISABLED, f"账号已停用：{row['name']}")
        return Account(row["name"], row["display_name"], row["role"], row["status"])

    def resolve_or_none(self, token: str) -> Account | None:
        try:
            return self.resolve(token)
        except AuthError:
            return None

    def revoke(self, token: str) -> bool:
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE operator_sessions SET revoked_at = ? "
                "WHERE token_hash = ? AND revoked_at IS NULL",
                (_now(), token_hash((token or "").strip())))
            return cur.rowcount > 0

    def revoke_all(self, name: str) -> int:
        row = self._row(name)
        if row is None:
            raise AuthError(errors.INVALID_PARAMS, f"账号不存在：{name}")
        with self.connect() as conn:
            cur = conn.execute("UPDATE operator_sessions SET revoked_at = ? "
                               "WHERE operator_id = ? AND revoked_at IS NULL",
                               (_now(), row["id"]))
            return cur.rowcount

    # ---- 审计 ------------------------------------------------------
    def audit(self, action: str, *, operator: str = "", role: str = "",
              target: str = "", outcome: str = "ok",
              code: str | None = None, detail: Any = None) -> None:
        """写一条审计；失败静默（可追溯性不能反过来阻断业务）。"""
        try:
            with self.connect() as conn:
                conn.execute(
                    "INSERT INTO audit_log (at, operator, role, action, target, outcome, "
                    "error_code, detail) VALUES (?,?,?,?,?,?,?,?)",
                    (_now(), operator or "", role or "", str(action)[:80],
                     (target or "")[:120], outcome, code,
                     detail if isinstance(detail, str) or detail is None
                     else json.dumps(detail, ensure_ascii=False)))
        except Exception:
            pass

    def record_call(self, tool: str, params: Mapping[str, Any], *,
                    actor: Account | None, ok: bool, code: str | None) -> None:
        self.audit(tool, operator=actor.name if actor else
                   str(params.get("operator") or params.get("created_by") or ""),
                   role=actor.role if actor else "",
                   target=_target_of(params), outcome="ok" if ok else "failed",
                   code=code, detail=_detail_of(params))

    def record_denied(self, tool: str, params: Mapping[str, Any], *,
                      actor: Account | None, code: str, message: str) -> None:
        self.audit(tool, operator=actor.name if actor else "", role=actor.role if actor else "",
                   target=_target_of(params), outcome="denied", code=code,
                   detail={"keys": sorted(params)[:24], "reason": message[:120]})

    def list_audit(self, *, limit: int = AUDIT_KEEP_DEFAULT, operator: str | None = None,
                   action: str | None = None, outcome: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT at, operator, role, action, target, outcome, error_code FROM audit_log"
        where: list[str] = []
        args: list[Any] = []
        for column, value in (("operator", operator), ("action", action),
                              ("outcome", outcome)):
            if value:
                where.append(f"{column} = ?")
                args.append(value)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(max(1, min(int(limit), 500)))
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql, args).fetchall()]

    def login_failures(self, *, minutes: int = LOGIN_WINDOW_MINUTES,
                       now: datetime | None = None, name: str | None = None) -> int:
        """窗口内失败登录次数（持久化计数：读 audit_log，不存进程内列表）。

        只数 `action='auth.login'` 且 `outcome='denied'` 的行；`ok` 的登录与工具越权
        （`outcome='denied'` 但 action 是工具名）都不计入。表缺失/库不可读按 0 返回，
        真正的鉴权失败会在 authenticate 里报错，不会因此放行。
        """
        moment = now or datetime.now()
        since = (moment - timedelta(minutes=max(1, int(minutes)))).strftime(
            "%Y-%m-%d %H:%M:%S")
        sql = ("SELECT COUNT(*) AS n FROM audit_log "
               "WHERE action = 'auth.login' AND outcome = 'denied' AND at >= ?")
        args: list[Any] = [since]
        if name:
            sql += " AND operator = ?"
            args.append(name)
        try:
            with self.connect() as conn:
                return int(conn.execute(sql, args).fetchone()["n"] or 0)
        except sqlite3.Error:
            return 0

    def login_throttled(self, *, minutes: int = LOGIN_WINDOW_MINUTES,
                        now: datetime | None = None,
                        max_fails: int = LOGIN_MAX_FAILS) -> bool:
        """窗口内失败次数达到阈值即限速（面板登录口共用同一口径）。"""
        return self.login_failures(minutes=minutes, now=now) >= max_fails

    def denied_since(self, since: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT at, operator, role, action, target, error_code "
                "FROM audit_log WHERE outcome = 'denied' AND at >= ? "
                "ORDER BY id DESC", (since,)).fetchall()]


def audit_ready(store: AuthStore) -> bool:
    """审计/账号表是否已就绪（旧库还没跑迁移时不要让巡检报 error）。"""
    try:
        with store.connect() as conn:
            names = {r["name"] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
    except sqlite3.Error:
        return False
    return {"operators", "operator_sessions", "audit_log"} <= names


def unmapped_write_tools(specs: Iterable[Any]) -> list[str]:
    """写工具但没在 TOOL_PERMISSIONS 里声明权限点（巡检/单测用）。"""
    missing: list[str] = []
    for spec in specs:
        if getattr(spec, "write", False) and spec.name not in TOOL_PERMISSIONS:
            missing.append(spec.name)
    return sorted(missing)
