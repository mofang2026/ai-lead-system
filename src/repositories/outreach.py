"""帖子互动去重、采集运行记录与联络请求状态机（comment_posts / collection_runs / contact_requests）。"""
from __future__ import annotations

from typing import Any

from src import errors, guard
from src.result import Result
from src.repositories._common import _now, _RepositoryMixin

class OutreachRepository(_RepositoryMixin):
    # ---- 帖子互动去重 ------------------------------------------------

    def check_post(self, platform: str, post_url: str, strategy: str) -> Result:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM comment_posts WHERE platform = ? AND post_url = ? AND strategy = ?",
                (platform, post_url, strategy),
            ).fetchone()
        return Result.success(
            {"exists": row is not None, "record": dict(row) if row else None},
            evidence={"captured_at": _now(), "source": "dao.check_post"},
        )

    def record_post(
        self,
        *,
        platform: str,
        post_url: str,
        strategy: str,
        post_title: str | None = None,
    ) -> Result:
        if strategy not in ("A", "B"):
            return Result.failure(errors.INVALID_PARAMS, "strategy 只能是 A 或 B")
        if not guard.is_http_url(post_url):
            return Result.failure(errors.INVALID_PARAMS, "post_url 必须是真实 URL")
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO comment_posts (platform, post_title, post_url, strategy)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(platform, post_url, strategy) DO NOTHING
                """,
                (platform, post_title, post_url, strategy),
            )
            row = conn.execute(
                "SELECT id FROM comment_posts WHERE platform = ? AND post_url = ? AND strategy = ?",
                (platform, post_url, strategy),
            ).fetchone()
        return Result.success(
            {"id": row["id"], "replied": 0},
            evidence={"captured_at": _now(), "source": "dao.record_post"},
        )

    # ---- 采集运行记录（P1 消费，P0 建表并留最小写入口）---------------

    def record_run(
        self,
        *,
        platform: str,
        strategy: str,
        keyword: str | None = None,
        requested_count: int = 0,
        returned_count: int = 0,
        status: str = "ok",
        error_code: str | None = None,
        started_at: str | None = None,
    ) -> Result:
        allowed = {"ok", "partial", "rate_limited", "blocked", "insufficient_sample"}
        if status not in allowed:
            return Result.failure(errors.INVALID_PARAMS, f"status 必须是 {sorted(allowed)}")
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO collection_runs
                  (platform, strategy, keyword, requested_count, returned_count,
                   status, error_code, started_at, finished_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (platform, strategy, keyword, requested_count, returned_count,
                 status, error_code, started_at or _now(), _now()),
            )
        return Result.success(
            {"id": cur.lastrowid, "status": status},
            evidence={"captured_at": _now(), "source": "dao.record_run"},
        )

    # ---- 联络请求状态机（P2）--------------------------------------------

    def get_request(self, request_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM contact_requests WHERE request_id = ?", (request_id,)
            ).fetchone()
        return dict(row) if row else None

    def list_contact_requests(self, *, state: str | None = None,
                              limit: int = 500) -> list[dict[str, Any]]:
        """只读联络请求列表（巡检 / 面板用）；默认按 id 升序，`state` 可选过滤。"""
        sql = "SELECT * FROM contact_requests WHERE 1 = 1"
        args: list[str | int] = []
        if state is not None:
            sql += " AND state = ?"
            args.append(state)
        sql += " ORDER BY id LIMIT ?"
        args.append(max(1, min(int(limit), 2000)))
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql, args)]

    def has_authorization(self, request: dict[str, Any]) -> bool:
        return (request.get("state") in guard.RESUMABLE_STATES
                and request.get("authorized_at") is not None)

    def target_has_pending_or_success(self, platform: str, target_id: str,
                                     *, exclude_request_id: str | None = None) -> bool:
        sql = ("SELECT 1 FROM contact_requests WHERE platform = ? AND target_id = ? "
               "AND state IN ('submitting','unknown','platform_ack',"
               "'business_response','user_confirmed')")
        args: list[Any] = [platform, target_id]
        if exclude_request_id is not None:
            sql += " AND request_id <> ?"
            args.append(exclude_request_id)
        with self.connect() as conn:
            return conn.execute(sql, args).fetchone() is not None

    def create_preview(
        self, *, request_id: str, platform: str, account_id: str, target_id: str,
        target_type: str, channel: str, content: str, content_hash: str,
        source_url: str | None, authorized: bool,
        draft_id: str | None = None, authorized_by: str | None = None,
    ) -> Result:
        """只写 preview / authorized；同编号幂等返回 existing，不新增行。"""
        with self.connect() as conn:
            existing = conn.execute(
                "SELECT * FROM contact_requests WHERE request_id = ?", (request_id,)
            ).fetchone()
            if existing is not None:
                return Result.success(
                    {"action": "existing", "request_id": request_id,
                     "content_hash": existing["content_hash"], "state": existing["state"],
                     "draft_id": existing["draft_id"],
                     "authorized_by": existing["authorized_by"]},
                    evidence={"captured_at": _now(), "source": "dao.create_preview"},
                )
            # #4：换编号绕过保护——同目标已有成功或未知结果时拒绝新建预览
            blocked = conn.execute(
                "SELECT 1 FROM contact_requests WHERE platform = ? AND target_id = ? "
                "AND state IN ('submitting','unknown','platform_ack',"
                "'business_response','user_confirmed')",
                (platform, target_id),
            ).fetchone()
            if blocked is not None:
                return Result.failure(errors.DUPLICATE,
                                     "该目标已有成功或未知结果，禁止换 request_id 重发")
            state = "authorized" if authorized else "preview"
            conn.execute(
                """
                INSERT INTO contact_requests
                  (request_id, platform, account_id, target_id, target_type, channel,
                   content_hash, content, source_url, state, evidence_level,
                   authorized_at, authorized_by, draft_id, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'none', ?, ?, ?, ?, ?)
                """,
                (request_id, platform, account_id, target_id, target_type, channel,
                 content_hash, content, source_url, state,
                 _now() if authorized else None, authorized_by, draft_id, _now(), _now()),
            )
        return Result.success(
            {"action": "inserted", "request_id": request_id,
             "content_hash": content_hash, "state": state,
             "draft_id": draft_id, "authorized_by": authorized_by},
            evidence={"captured_at": _now(), "source": "dao.create_preview"},
        )

    def authorize_preview(self, request_id: str,
                          authorized_by: str | None = None) -> Result:
        """W4：把已存在的 `preview` 显式升级到 `authorized`，写操作人与授权时间。

        用于「先预览、后授权」：稳定幂等键相同，`create_preview` 会返回 existing，
        此时不能重新插入，只能走 guard 允许的 preview → authorized 转移。
        已授权的请求幂等返回，绝不改写已有操作人/授权时间；不构成提交、不产生回执。
        """
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM contact_requests WHERE request_id = ?",
                               (request_id,)).fetchone()
            if row is None:
                return Result.failure(errors.DUPLICATE, f"请求不存在：{request_id}")
            if row["state"] == "authorized":
                return Result.success(
                    {"action": "existing", "request_id": request_id,
                     "state": "authorized", "authorized_by": row["authorized_by"],
                     "draft_id": row["draft_id"]},
                    evidence={"source": "dao.authorize_preview",
                              "note": "已授权，幂等返回，不改写已有授权留痕"})
            if row["state"] != "preview":
                return Result.failure(errors.DUPLICATE,
                                      f"状态 {row['state']} 不可再授权；不换编号绕过")
            try:
                guard.assert_transition("preview", "authorized")
            except guard.GuardError as exc:
                return Result.failure(exc.code, exc.message)
            conn.execute(
                "UPDATE contact_requests SET state = 'authorized', authorized_at = ?, "
                "authorized_by = ?, updated_at = ? WHERE request_id = ?",
                (_now(), authorized_by, _now(), request_id),
            )
        return Result.success(
            {"action": "authorized", "request_id": request_id,
             "state": "authorized", "authorized_by": authorized_by,
             "draft_id": row["draft_id"]},
            evidence={"source": "dao.authorize_preview",
                      "note": "仅推进授权状态；预览 ≠ 提交，未产生任何发送"},
        )

    def set_state(self, request_id: str, state: str, *,
                  receipt_path: str | None = None,
                  error_code: str | None = None) -> Result:
        """状态与证据等级只在这里推进；非法转移由 guard 断言拒绝。"""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT state FROM contact_requests WHERE request_id = ?", (request_id,)
            ).fetchone()
            if row is None:
                return Result.failure(errors.DUPLICATE, f"请求不存在：{request_id}")
            try:
                guard.assert_transition(row["state"], state)
            except guard.GuardError as exc:
                return Result.failure(exc.code, exc.message)
            conn.execute(
                """
                UPDATE contact_requests
                   SET state = ?, evidence_level = ?, receipt_path = COALESCE(?, receipt_path),
                       error_code = COALESCE(?, error_code),
                       submitted_at = CASE WHEN ? = 'submitting' THEN ? ELSE submitted_at END,
                       updated_at = ?
                 WHERE request_id = ?
                """,
                (state, guard.EVIDENCE_BY_STATE[state], receipt_path, error_code,
                 state, _now(), _now(), request_id),
            )
        return Result.success(
            {"request_id": request_id, "state": state,
             "evidence_level": guard.EVIDENCE_BY_STATE[state]},
            evidence={"captured_at": _now(), "source": "dao.set_state"},
        )

    def mark_post_replied(self, *, platform: str, post_url: str, strategy: str,
                          request_id: str) -> Result:
        """#6：以库内真实状态为准，仅用户核实结案（user_confirmed）可写 replied=1。"""
        request = self.get_request(request_id)
        if request is None:
            return Result.failure(errors.DUPLICATE, f"请求不存在：{request_id}")
        try:
            guard.assert_replied_allowed(request["state"])
        except guard.GuardError as exc:
            return Result.failure(exc.code, exc.message)
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE comment_posts SET replied = 1, reply_target_id = ? "
                "WHERE platform = ? AND post_url = ? AND strategy = ?",
                (request_id, platform, post_url, strategy),
            )
        return Result.success(
            {"updated": cur.rowcount, "state": request["state"],
             "replied": 1 if cur.rowcount else 0},
            evidence={"captured_at": _now(), "source": "dao.mark_post_replied"},
        )

    def contactable(self) -> list[dict[str, Any]]:
        """v_contactable 视图：排除已有成功或未知结果的目标。"""
        with self.connect() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM v_contactable")]

