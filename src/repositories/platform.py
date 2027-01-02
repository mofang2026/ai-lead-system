"""L2 平台写操作与 #9 企业核验（platform_* / verification_*）。"""
from __future__ import annotations

from typing import Any

from src import errors, guard
from src.result import Result
from src.repositories._common import _now, _RepositoryMixin

class PlatformRepository(_RepositoryMixin):
    # ---- L2 平台写操作（迁移 004）--------------------------------------
    # 只存引用名与脱敏审计，不存 Cookie/token/OFB_KEY 值或平台原始回包。

    def record_platform_event(self, action: str, *, platform: str | None = None,
                              channel: str | None = None, request_id: str | None = None,
                              outcome: str | None = None, error_code: str | None = None,
                              detail: str | None = None) -> int:
        if action not in ("prepare", "preflight", "send"):
            raise ValueError(f"非法平台写事件：{action}")
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT INTO platform_write_events "
                "(action, platform, channel, request_id, outcome, error_code, detail) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (action, platform, channel, request_id, outcome, error_code, detail),
            )
        lastrowid = cur.lastrowid
        assert lastrowid is not None  # INSERT 必产生 rowid
        return lastrowid

    def list_platform_events(self, action: str | None = None) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM platform_write_events", []
        if action is not None:
            sql += " WHERE action = ?"
            args.append(action)
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql + " ORDER BY id", args)]

    def list_platform_sessions(self, *, enabled_only: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM platform_sessions"
        if enabled_only:
            sql += " WHERE enabled = 1"
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql + " ORDER BY id")]

    def get_platform_session(self, platform: str, channel: str,
                             session_ref: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM platform_sessions "
                "WHERE platform = ? AND channel = ? AND session_ref = ?",
                (platform, channel, session_ref),
            ).fetchone()
        return dict(row) if row else None

    def upsert_platform_session(self, *, platform: str, channel: str,
                                session_ref: str, signing_ref: str | None = None,
                                ticket_guard_ref: str | None = None,
                                ofb_key_ref: str | None = None,
                                user_confirmed: bool = False) -> Result:
        """登记当前动作的会话/签名材料引用；只存引用名，凭据值由外部运行库保管。"""
        failure = self._guard(guard.assert_platform_write_scope, platform, channel)
        if failure is not None:
            return failure
        failure = self._guard(guard.assert_platform_session_confirmed, user_confirmed)
        if failure is not None:
            return failure
        materials = {
            "session_ref": session_ref, "signing_ref": signing_ref,
            "ticket_guard_ref": ticket_guard_ref, "ofb_key_ref": ofb_key_ref,
        }
        materials = {k: v for k, v in materials.items() if v is not None}
        failure = self._guard(guard.assert_session_materials, materials)
        if failure is not None:
            return failure
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM platform_sessions "
                "WHERE platform = ? AND channel = ? AND session_ref = ?",
                (platform, channel, session_ref),
            ).fetchone()
            if row is None:
                cur = conn.execute(
                    "INSERT INTO platform_sessions "
                    "(platform, channel, session_ref, signing_ref, ticket_guard_ref, "
                    " ofb_key_ref, enabled, user_confirmed, confirmed_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, 1, 1, ?)",
                    (platform, channel, session_ref, signing_ref, ticket_guard_ref,
                     ofb_key_ref, _now()),
                )
                action, sid = "inserted", cur.lastrowid
            else:
                conn.execute(
                    "UPDATE platform_sessions SET signing_ref = ?, ticket_guard_ref = ?, "
                    "ofb_key_ref = ?, enabled = 1, user_confirmed = 1, "
                    "confirmed_at = ?, updated_at = ? WHERE id = ?",
                    (signing_ref, ticket_guard_ref, ofb_key_ref, _now(), _now(), row["id"]),
                )
                action, sid = "updated", row["id"]
        return Result.success(
            {"action": action, "id": sid, "platform": platform, "channel": channel,
             "session_ref": session_ref, "materials": sorted(materials)},
            evidence={"captured_at": _now(), "source": "dao.upsert_platform_session",
                      "note": "只登记引用名；不落地 Cookie、token 或 OFB_KEY 值"},
        )

    def platform_write_snapshot(self, date: str) -> dict[str, Any]:
        """日报 L2 段：按通道/结果分列，闸门缺口单独列出，不写「送达/已读」结论。"""
        with self.connect() as conn:
            sessions = conn.execute(
                "SELECT COUNT(*) AS n FROM platform_sessions WHERE enabled = 1"
            ).fetchone()["n"]
            sends = conn.execute(
                "SELECT COUNT(*) AS n FROM platform_write_events "
                "WHERE action = 'send' AND substr(created_at,1,10) = ?", (date,)
            ).fetchone()["n"]
            by_channel = {r["k"]: r["n"] for r in conn.execute(
                "SELECT channel AS k, COUNT(*) AS n FROM platform_write_events "
                "WHERE action = 'send' AND substr(created_at,1,10) = ? "
                "GROUP BY channel", (date,))}
            by_outcome = {r["k"]: r["n"] for r in conn.execute(
                "SELECT outcome AS k, COUNT(*) AS n FROM platform_write_events "
                "WHERE action = 'send' AND outcome IS NOT NULL "
                "AND substr(created_at,1,10) = ? GROUP BY outcome", (date,))}
            by_gap = {r["k"]: r["n"] for r in conn.execute(
                "SELECT error_code AS k, COUNT(*) AS n FROM platform_write_events "
                "WHERE action = 'preflight' AND error_code IS NOT NULL "
                "AND substr(created_at,1,10) = ? GROUP BY error_code", (date,))}
            l2_contacts = conn.execute(
                "SELECT COUNT(*) AS n FROM contact_requests "
                "WHERE channel IN ('dm','comment') AND substr(created_at,1,10) = ?", (date,)
            ).fetchone()["n"]
        return {"sessions": sessions, "sends": sends, "by_channel": by_channel,
                "by_outcome": by_outcome, "by_gap": by_gap, "l2_contacts": l2_contacts}

    # ---- #9 企业核验（迁移 003）----------------------------------------

    def record_verification_event(self, action: str, *, company: str | None = None,
                                  detail: str | None = None) -> int:
        if action not in ("quote", "install", "login", "query"):
            raise ValueError(f"非法核验事件：{action}")
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT INTO verification_events (action, company, detail) VALUES (?, ?, ?)",
                (action, company, detail),
            )
        lastrowid = cur.lastrowid
        assert lastrowid is not None  # INSERT 必产生 rowid
        return lastrowid

    def list_verification_events(self, action: str | None = None) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM verification_events", []
        if action is not None:
            sql += " WHERE action = ?"
            args.append(action)
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql + " ORDER BY id", args)]

    def get_verification(self, company: str, dimension: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM verification_records WHERE company = ? AND dimension = ?",
                (company, dimension),
            ).fetchone()
        return dict(row) if row else None

    def upsert_verification(self, *, company: str, dimension: str, status: str,
                            unfinished_reason: str | None = None,
                            credit_code: str | None = None, source: str = "天眼查 tyc",
                            command: str | None = None, result_ref: str | None = None,
                            head: int | None = None,
                            allow_update: bool = False) -> Result:
        """同 (company, dimension) 复用已有结果，不重复消耗查询额度。

        allow_update=True 用于把可恢复的未完成记录（未安装/未登录/额度不足等）
        更新为本轮最新结果；成功的记录仍由调用方拦截，不覆盖。
        """
        if status not in ("ok", "unfinished"):
            return Result.failure(errors.INVALID_PARAMS, f"非法核验状态：{status}")
        if status == "unfinished":
            failure = self._guard(guard.assert_unfinished_reason,
                                  reason=unfinished_reason or "")
            if failure is not None:
                return failure
        with self.connect() as conn:
            existing = conn.execute(
                "SELECT * FROM verification_records WHERE company = ? AND dimension = ?",
                (company, dimension),
            ).fetchone()
            if existing is not None:
                if not allow_update:
                    return Result.success(
                        {"action": "existing", "record": dict(existing)},
                        evidence={"captured_at": _now(), "source": "dao.upsert_verification",
                                  "note": "复用本轮已有结果，不重复消耗查询额度"},
                    )
                conn.execute(
                    """
                    UPDATE verification_records
                       SET credit_code = ?, source = ?, command = ?, status = ?,
                           unfinished_reason = ?, result_ref = ?, head = ?, queried_at = ?
                     WHERE company = ? AND dimension = ?
                    """,
                    (credit_code, source, command, status, unfinished_reason,
                     result_ref, head, _now(), company, dimension),
                )
                row = conn.execute(
                    "SELECT * FROM verification_records WHERE company = ? AND dimension = ?",
                    (company, dimension),
                ).fetchone()
                return Result.success(
                    {"action": "updated", "record": dict(row)},
                    evidence={"captured_at": _now(), "source": "dao.upsert_verification",
                              "note": "可恢复的未完成记录更新为本轮最新结果"},
                )
            cur = conn.execute(
                """
                INSERT INTO verification_records
                  (company, credit_code, dimension, source, command, status,
                   unfinished_reason, result_ref, head, head_limited, queried_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                """,
                (company, credit_code, dimension, source, command, status,
                 unfinished_reason, result_ref, head, _now()),
            )
        return Result.success(
            {"action": "inserted", "id": cur.lastrowid, "status": status,
             "unfinished_reason": unfinished_reason},
            evidence={"captured_at": _now(), "source": "dao.upsert_verification"},
        )

    def list_verifications(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM verification_records ORDER BY id")]

    def verification_snapshot(self, date: str) -> dict[str, Any]:
        """日报核验段：当日结果与未完成原因分列，不写「核验通过」结论。"""
        with self.connect() as conn:
            total = conn.execute(
                "SELECT COUNT(*) AS n FROM verification_records "
                "WHERE substr(created_at,1,10) = ?", (date,)).fetchone()["n"]
            by_status = {r["k"]: r["n"] for r in conn.execute(
                "SELECT status AS k, COUNT(*) AS n FROM verification_records "
                "WHERE substr(created_at,1,10) = ? GROUP BY status", (date,))}
            by_reason = {r["k"]: r["n"] for r in conn.execute(
                "SELECT unfinished_reason AS k, COUNT(*) AS n FROM verification_records "
                "WHERE status = 'unfinished' AND substr(created_at,1,10) = ? "
                "GROUP BY unfinished_reason", (date,))}
            gate_events = {r["k"]: r["n"] for r in conn.execute(
                "SELECT action AS k, COUNT(*) AS n FROM verification_events "
                "WHERE action IN ('quote','install','login') AND substr(created_at,1,10) = ? "
                "GROUP BY action", (date,))}
        return {"total": total, "by_status": by_status, "by_reason": by_reason,
                "gate_events": gate_events}
