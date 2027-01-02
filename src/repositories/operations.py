"""P3 调度 / 待办 / 日报聚合与第 2 步周报聚合（schedules / follow_ups / todos 等）。"""
from __future__ import annotations

from typing import Any

from src import errors, guard
from src.result import Result
from src.repositories._common import _now, _RepositoryMixin

class OperationsRepository(_RepositoryMixin):
    # ---- 调度与待办（P3）------------------------------------------------

    def list_schedules(self, *, enabled_only: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM schedules" + (" WHERE enabled = 1" if enabled_only else "")
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql + " ORDER BY id")]

    def get_schedule(self, schedule_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM schedules WHERE id = ?", (schedule_id,)).fetchone()
        return dict(row) if row else None

    def count_schedules(self) -> int:
        with self.connect() as conn:
            return conn.execute("SELECT COUNT(*) AS n FROM schedules").fetchone()["n"]

    def create_schedule(self, *, task_type: str, scope: str, cron_expr: str,
                        user_confirmed: bool) -> Result:
        """只在已确认时写 enabled=1；同 (task_type, scope) 幂等返回 existing。"""
        with self.connect() as conn:
            existing = conn.execute(
                "SELECT * FROM schedules WHERE task_type = ? AND scope = ?",
                (task_type, scope),
            ).fetchone()
            if existing is not None:
                return Result.success(
                    {"action": "existing", "schedule_id": existing["id"],
                     "enabled": existing["enabled"]},
                    evidence={"captured_at": _now(), "source": "dao.create_schedule"},
                )
            cur = conn.execute(
                """
                INSERT INTO schedules
                  (task_type, scope, cron_expr, enabled, user_confirmed,
                   confirmed_at, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (task_type, scope, cron_expr, 1 if user_confirmed else 0,
                 1 if user_confirmed else 0, _now() if user_confirmed else None, _now(), _now()),
            )
        return Result.success(
            {"action": "inserted", "schedule_id": cur.lastrowid,
             "enabled": 1 if user_confirmed else 0},
            evidence={"captured_at": _now(), "source": "dao.create_schedule"},
        )

    def start_run(self, schedule_id: int, task_type: str, started_at: str) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT INTO schedule_runs (schedule_id, task_type, status, started_at) "
                "VALUES (?, ?, 'skipped', ?)",
                (schedule_id, task_type, started_at),
            )
        lastrowid = cur.lastrowid
        assert lastrowid is not None  # INSERT 必产生 rowid
        return lastrowid

    def finish_run(self, run_id: int, *, status: str, detail: str,
                   finished_at: str) -> None:
        if status not in ("ok", "partial", "failed", "skipped"):
            raise ValueError(f"非法运行状态: {status}")
        with self.connect() as conn:
            conn.execute(
                "UPDATE schedule_runs SET status = ?, detail = ?, finished_at = ? WHERE id = ?",
                (status, detail, finished_at, run_id),
            )

    def list_runs(self, schedule_id: int | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM schedule_runs"
        args: list[Any] = []
        if schedule_id is not None:
            sql += " WHERE schedule_id = ?"
            args.append(schedule_id)
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql + " ORDER BY id", args)]

    def add_follow_up(self, *, target_id: str, due_at: str, reason: str,
                      request_id: str | None = None) -> Result:
        """P3 跟进入口：显式登记；guard 断言目标、到期与理由，不自动创建调度。"""
        failure = self._guard(guard.assert_follow_up_recordable,
                              target_id=target_id, due_at=due_at, reason=reason)
        if failure is not None:
            return failure
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT INTO follow_ups (request_id, target_id, due_at, reason) "
                "VALUES (?, ?, ?, ?)",
                (request_id, target_id, due_at, reason),
            )
        return Result.success(
            {"id": cur.lastrowid, "target_id": target_id, "due_at": due_at,
             "state": "pending", "schedule_created": 0},
            evidence={"captured_at": _now(), "source": "dao.add_follow_up",
                      "note": "仅登记跟进记录；不自动创建周期任务、不自动联络"},
        )

    def get_follow_up(self, follow_up_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM follow_ups WHERE id = ?",
                               (follow_up_id,)).fetchone()
        return dict(row) if row else None

    def list_follow_ups(self, *, state: str | None = None,
                        due_before: str | None = None) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM follow_ups WHERE 1 = 1", []
        if state is not None:
            sql += " AND state = ?"
            args.append(state)
        if due_before is not None:
            sql += " AND due_at <= ?"
            args.append(due_before)
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql + " ORDER BY due_at, id", args)]

    def resolve_follow_up(self, follow_up_id: int, state: str) -> Result:
        """#5：终态只由显式操作推进；不联动 todos、不自动联络、不创建调度。"""
        failure = self._guard(guard.assert_follow_up_resolve, state=state)
        if failure is not None:
            return failure
        row = self.get_follow_up(follow_up_id)
        if row is None:
            return Result.failure(errors.INVALID_PARAMS, f"跟进记录不存在：{follow_up_id}")
        if row["state"] != "pending":
            return Result.failure(errors.DUPLICATE,
                                 f"跟进记录已处于终态 {row['state']}，不重复推进")
        with self.connect() as conn:
            cur = conn.execute("UPDATE follow_ups SET state = ? WHERE id = ?",
                               (state, follow_up_id))
        return Result.success(
            {"id": follow_up_id, "state": state, "updated": cur.rowcount},
            evidence={"captured_at": _now(), "source": "dao.resolve_follow_up",
                      "note": "不联动待办状态、不自动联络"},
        )

    def due_follow_ups(self, now: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM follow_ups WHERE state = 'pending' AND due_at <= ? ORDER BY due_at",
                (now,),
            )]

    def ensure_todo(self, *, follow_up_id: int, target_id: str, due_at: str,
                    reason: str, run_id: int) -> Result:
        """同一到期跟进项只生成一条待办，防止重复 tick 刷屏。"""
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO todos "
                "(follow_up_id, target_id, due_at, reason, run_id) VALUES (?, ?, ?, ?, ?)",
                (follow_up_id, target_id, due_at, reason, run_id),
            )
            row = conn.execute(
                "SELECT * FROM todos WHERE follow_up_id = ? AND due_at = ?",
                (follow_up_id, due_at),
            ).fetchone()
        return Result.success(
            {"action": "created" if cur.rowcount else "existing", "todo": dict(row)},
            evidence={"captured_at": _now(), "source": "dao.ensure_todo"},
        )

    def list_todos(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM todos ORDER BY id")]

    # ---- 日报聚合（P3）------------------------------------------------
    # 只做本地事实聚合，不查平台、不推断送达/已读、不虚构核验。
    # 时间字段统一为 '%Y-%m-%d %H:%M:%S' 字符串，用 substr(...,1,10) 取日期。

    def daily_snapshot(self, date: str) -> dict[str, Any]:
        def scalar(sql: str, args: tuple = ()) -> int:
            with self.connect() as conn:
                return conn.execute(sql, args).fetchone()["n"]

        def group(table: str, column: str, date_column: str,
                  by_date: bool = True) -> dict[str, int]:
            sql = f"SELECT {column} AS k, COUNT(*) AS n FROM {table}"
            args: tuple = ()
            if by_date:
                sql += f" WHERE substr({date_column}, 1, 10) = ?"
                args = (date,)
            sql += f" GROUP BY {column}"
            with self.connect() as conn:
                return {r["k"]: r["n"] for r in conn.execute(sql, args)}

        return {
            "date": date,
            "leads": {
                "new": scalar("SELECT COUNT(*) AS n FROM lead_creators "
                              "WHERE substr(COALESCE(first_seen_at, created_at),1,10) = ?", (date,)),
                "qualified": scalar("SELECT COUNT(*) AS n FROM lead_creators "
                                    "WHERE qualified = 1 AND "
                                    "substr(COALESCE(first_seen_at, created_at),1,10) = ?", (date,)),
            },
            "collection": {
                "total": scalar("SELECT COUNT(*) AS n FROM collection_runs "
                                "WHERE substr(COALESCE(started_at, finished_at),1,10) = ?", (date,)),
                "by_status": group("collection_runs", "status",
                                   "COALESCE(started_at, finished_at)"),
            },
            "contacts": {
                "new": scalar("SELECT COUNT(*) AS n FROM contact_requests "
                              "WHERE substr(created_at,1,10) = ?", (date,)),
                # 按当前状态口径，不是当日发生时的状态；日报中需注明
                "by_state": group("contact_requests", "state", "created_at"),
                "by_evidence": group("contact_requests", "evidence_level", "created_at"),
            },
            "schedules": {
                "total": scalar("SELECT COUNT(*) AS n FROM schedule_runs "
                                "WHERE substr(started_at,1,10) = ?", (date,)),
                "by_status": group("schedule_runs", "status", "started_at"),
                "by_task_type": group("schedule_runs", "task_type", "started_at"),
            },
            # follow_ups 无 updated_at，只能给全量状态快照与当日到期数
            "follow_ups": {
                "by_state": group("follow_ups", "state", "created_at", by_date=False),
                "due": scalar("SELECT COUNT(*) AS n FROM follow_ups "
                              "WHERE state = 'pending' AND due_at <= ?", (f"{date} 23:59:59",)),
            },
            "todos": {
                "new": scalar("SELECT COUNT(*) AS n FROM todos "
                              "WHERE substr(created_at,1,10) = ?", (date,)),
                "by_state": group("todos", "state", "created_at"),
            },
            "verification": self.verification_snapshot(date),
            "platform_write": self.platform_write_snapshot(date),
        }

    # ---- 周报聚合（第 2 步）--------------------------------------------
    # 只做本地事实聚合，不推断因果、不查平台；比率与中位数在 src/metrics.py 里
    # 显式计算（分子 / 分母 / 样本数都进报告，样本为 0 记 None 而不是 0）。
    # 首次联络口径：线索 = 请求绑定的草稿 lead_id，缺失时回退 conversions 的 lead_id；
    # 只认「该线索最早一条 authorized_at 落在本周」的样本，避免同一线索跨周重复计入。

    def weekly_snapshot(self, start_day: str, end_day: str) -> dict[str, Any]:
        span = (start_day, end_day)

        def rows(sql: str, args: tuple = ()) -> list[dict[str, Any]]:
            with self.connect() as conn:
                return [dict(r) for r in conn.execute(sql, args)]

        def scalar(sql: str, args: tuple = ()) -> int:
            with self.connect() as conn:
                return conn.execute(sql, args).fetchone()["n"]

        lead_span = "substr(COALESCE(first_seen_at, created_at),1,10) BETWEEN ? AND ?"
        outcome_rows = rows(
            "SELECT outcome, COUNT(*) AS n, COALESCE(SUM(amount), 0) AS amount,"
            " SUM(CASE WHEN amount IS NULL THEN 1 ELSE 0 END) AS missing"
            " FROM conversions WHERE substr(occurred_at,1,10) BETWEEN ? AND ?"
            " GROUP BY outcome", span)
        a_grade_rows = rows(
            "SELECT outcome, COUNT(*) AS n FROM conversions"
            " WHERE substr(occurred_at,1,10) BETWEEN ? AND ? AND grade_at_record = 'A'"
            " GROUP BY outcome", span)
        current_a = rows(
            "SELECT COUNT(*) AS total,"
            " COALESCE(SUM(CASE WHEN EXISTS (SELECT 1 FROM conversions c"
            "   WHERE c.lead_id = l.id AND c.outcome = 'won') THEN 1 ELSE 0 END), 0) AS won"
            " FROM lead_creators l WHERE l.grade = 'A' AND l.scored_at IS NOT NULL")[0]
        first_contact = rows(
            "SELECT l.id AS lead_id,"
            " (julianday(MIN(r.authorized_at)) - julianday(COALESCE(l.first_seen_at, l.created_at))) * 24.0 AS hours"
            " FROM contact_requests r"
            " JOIN (SELECT r2.request_id,"
            "         COALESCE(d.lead_id, (SELECT c.lead_id FROM conversions c"
            "           WHERE c.request_id = r2.request_id ORDER BY c.id LIMIT 1)) AS lead_id"
            "       FROM contact_requests r2"
            "       LEFT JOIN contact_drafts d ON d.draft_id = r2.draft_id) x"
            "   ON x.request_id = r.request_id"
            " JOIN lead_creators l ON l.id = x.lead_id"
            " WHERE r.authorized_at IS NOT NULL AND x.lead_id IS NOT NULL"
            " GROUP BY l.id"
            " HAVING substr(MIN(r.authorized_at),1,10) BETWEEN ? AND ?", span)
        return {
            "range": {"start": start_day, "end": end_day},
            "leads": {
                "new": scalar(f"SELECT COUNT(*) AS n FROM lead_creators WHERE {lead_span}", span),
                "qualified_new": scalar(
                    f"SELECT COUNT(*) AS n FROM lead_creators WHERE qualified = 1 AND {lead_span}",
                    span),
                "unscored_qualified": scalar(
                    "SELECT COUNT(*) AS n FROM lead_creators WHERE qualified = 1 AND scored_at IS NULL"),
                "scores_week": [r["score"] for r in rows(
                    "SELECT score FROM lead_creators WHERE scored_at IS NOT NULL"
                    " AND substr(scored_at,1,10) BETWEEN ? AND ?", span)],
                "scores_cumulative": [r["score"] for r in rows(
                    "SELECT score FROM lead_creators WHERE scored_at IS NOT NULL")],
                "grade_counts": {r["grade"]: r["n"] for r in rows(
                    "SELECT grade, COUNT(*) AS n FROM lead_creators"
                    " WHERE scored_at IS NOT NULL GROUP BY grade")},
            },
            "contacts": {
                "created": scalar(
                    "SELECT COUNT(*) AS n FROM contact_requests"
                    " WHERE substr(created_at,1,10) BETWEEN ? AND ?", span),
                "authorized": scalar(
                    "SELECT COUNT(*) AS n FROM contact_requests"
                    " WHERE substr(authorized_at,1,10) BETWEEN ? AND ?", span),
                "submitted": scalar(
                    "SELECT COUNT(*) AS n FROM contact_requests"
                    " WHERE substr(submitted_at,1,10) BETWEEN ? AND ?", span),
                "by_state": {r["k"]: r["n"] for r in rows(
                    "SELECT state AS k, COUNT(*) AS n FROM contact_requests"
                    " WHERE substr(created_at,1,10) BETWEEN ? AND ? GROUP BY state", span)},
                "first_contact_hours": [r["hours"] for r in first_contact],
            },
            "replies": {
                "by_match_intent": rows(
                    "SELECT match_status, intent, COUNT(*) AS n FROM inbound_replies"
                    " WHERE substr(COALESCE(received_at, created_at),1,10) BETWEEN ? AND ?"
                    " GROUP BY match_status, intent", span),
            },
            "reply_rate": {
                "numerator": scalar(
                    "SELECT COUNT(*) AS n FROM contact_requests r"
                    " WHERE substr(r.submitted_at,1,10) BETWEEN ? AND ?"
                    " AND EXISTS (SELECT 1 FROM inbound_replies p"
                    "   WHERE p.request_id = r.request_id AND p.match_status = 'matched')", span),
                "denominator": scalar(
                    "SELECT COUNT(*) AS n FROM contact_requests"
                    " WHERE substr(submitted_at,1,10) BETWEEN ? AND ?", span),
            },
            "conversions": {
                "by_outcome": {r["outcome"]: {"n": r["n"], "amount": r["amount"],
                                              "missing": r["missing"]}
                               for r in outcome_rows},
                "a_grade": {r["outcome"]: r["n"] for r in a_grade_rows},
            },
            "current_a": {"leads": current_a["total"], "won": current_a["won"]},
        }

