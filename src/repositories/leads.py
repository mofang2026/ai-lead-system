"""潜客主体与 W3 评分 / 分级（lead_creators、lead_events、v_lead_priority）。"""
from __future__ import annotations

from typing import Any

from src import errors, guard
from src.result import Result
from src.repositories._common import LEAD_EVENT_COLUMNS, SCORE_COLUMNS, _now, _RepositoryMixin

class LeadRepository(_RepositoryMixin):
    # ---- 潜客主体 ----------------------------------------------------

    def check_creator(self, platform: str, creator_id: str) -> Result:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM lead_creators WHERE platform = ? AND creator_id = ?",
                (platform, creator_id),
            ).fetchone()
        return Result.success(
            {"exists": row is not None, "record": dict(row) if row else None},
            evidence={"captured_at": _now(), "source": "dao.check_creator"},
        )

    def record_creator(
        self,
        *,
        platform: str,
        creator_id: str,
        homepage_url: str,
        strategy: str,
        nickname: str | None = None,
        qualified: int = 0,
        evidence: str | None = None,
        source_url: str | None = None,
        source_id: str | None = None,
        notes: str | None = None,
        first_seen_at: str | None = None,
    ) -> Result:
        failure = self._guard(
            guard.assert_recordable_creator,
            platform=platform,
            creator_id=creator_id,
            homepage_url=homepage_url,
            strategy=strategy,
            qualified=qualified,
            source_url=source_url,
        )
        if failure is not None:
            return failure

        values = (
            platform, creator_id, nickname, homepage_url, strategy, qualified,
            evidence, source_url, source_id, notes, first_seen_at or _now(),
        )
        with self.connect() as conn:
            existed = conn.execute(
                "SELECT 1 FROM lead_creators WHERE platform = ? AND creator_id = ?",
                (platform, creator_id),
            ).fetchone() is not None
            # upsert：去重键 (platform, creator_id)；first_seen_at 只记首次
            conn.execute(
                """
                INSERT INTO lead_creators
                  (platform, creator_id, nickname, homepage_url, strategy,
                   qualified, evidence, source_url, source_id, notes, first_seen_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(platform, creator_id) DO UPDATE SET
                  nickname     = excluded.nickname,
                  homepage_url = excluded.homepage_url,
                  strategy     = excluded.strategy,
                  qualified    = excluded.qualified,
                  evidence     = excluded.evidence,
                  source_url   = excluded.source_url,
                  source_id    = excluded.source_id,
                  notes        = excluded.notes
                """,
                values,
            )
            row = conn.execute(
                "SELECT id FROM lead_creators WHERE platform = ? AND creator_id = ?",
                (platform, creator_id),
            ).fetchone()
            new_id = row["id"]
        return Result.success(
            {"action": "updated" if existed else "inserted", "id": new_id},
            evidence={"captured_at": _now(), "source": "dao.record_creator"},
        )

    def count_leads(self) -> int:
        with self.connect() as conn:
            return conn.execute("SELECT COUNT(*) AS n FROM lead_creators").fetchone()["n"]

    # ---- W3 线索评分与分级（迁移 005）----------------------------------
    # 唯一写入口：评分列与 lead_events.scored 事件必须同一次具名调用落库，
    # 上层不得直接 UPDATE lead_creators.stage / score（借鉴 xiaobei bd-record「只走具名脚本」）。
    # 不反写 qualified、不改 evidence / source_url；已推进的 stage 不回退。

    def get_lead(self, lead_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM lead_creators WHERE id = ?", (lead_id,)).fetchone()
        return dict(row) if row else None

    def score_lead(self, *, lead_id: int, columns: dict[str, Any],
                   event: dict[str, Any]) -> Result:
        """评分列 + scored 事件原子写入；列值来自 `ScoreResult.to_columns()`，事件来自 `score_event()`。

        幂等：同 `score_version` 且已评分（scored_at 非空）时返回 existing，不重复写事件。
        换规则：score_version 不同允许重新评分并追加新事件，历史分数不回填、不覆盖。
        """
        unknown_c = sorted(set(columns) - set(SCORE_COLUMNS))
        missing_c = sorted(set(SCORE_COLUMNS) - set(columns))
        if unknown_c or missing_c:
            return Result.failure(errors.INVALID_PARAMS,
                                 f"评分列不合契约：未知 {unknown_c}，缺少 {missing_c}")
        unknown_e = sorted(set(event) - set(LEAD_EVENT_COLUMNS))
        if unknown_e:
            return Result.failure(errors.INVALID_PARAMS, f"评分事件含未知字段：{unknown_e}")
        if event.get("lead_id") != lead_id or event.get("event_type") != "scored":
            return Result.failure(errors.INVALID_PARAMS,
                                 "评分事件必须匹配 lead_id 且 event_type=scored")
        if event.get("score_version") != columns.get("score_version"):
            return Result.failure(errors.INVALID_PARAMS, "评分事件的版本必须与列值一致")
        if columns.get("stage") != "scored":
            return Result.failure(errors.INVALID_PARAMS,
                                 "评分写入的 stage 只能是 scored（且由 DAO 决定是否推进）")
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM lead_creators WHERE id = ?", (lead_id,)).fetchone()
            if row is None:
                return Result.failure(errors.INVALID_PARAMS, f"线索不存在：{lead_id}")
            if row["qualified"] != 1:
                return Result.failure(errors.INVALID_PARAMS,
                                     "不合格线索不参与评分，评分不反写 qualified")
            if row["scored_at"] is not None and row["score_version"] == columns["score_version"]:
                return Result.success(
                    {"action": "existing", "lead_id": lead_id,
                     "score": row["score"], "grade": row["grade"],
                     "stage": row["stage"], "score_version": row["score_version"]},
                    evidence={"source": "dao.score_lead",
                              "note": "同版本已评分，幂等返回，不重复写事件"})
            # 已推进到 reviewing/contacted/... 的线索不因重评分回退阶段
            payload = dict(columns)
            payload["stage"] = "scored" if row["stage"] == "new" else row["stage"]
            conn.execute(
                "UPDATE lead_creators SET "
                + ", ".join(f"{c} = ?" for c in SCORE_COLUMNS)
                + " WHERE id = ?",
                tuple(payload[c] for c in SCORE_COLUMNS) + (lead_id,),
            )
            ev = {c: event.get(c) for c in LEAD_EVENT_COLUMNS}
            ev["created_at"] = ev["created_at"] or _now()
            event_id = conn.execute(
                "INSERT INTO lead_events ("
                + ", ".join(LEAD_EVENT_COLUMNS) + ") VALUES ("
                + ", ".join("?" for _ in LEAD_EVENT_COLUMNS) + ")",
                tuple(ev[c] for c in LEAD_EVENT_COLUMNS),
            ).lastrowid
            action = "rescored" if row["scored_at"] is not None else "scored"
        return Result.success(
            {"action": action, "lead_id": lead_id, "score": payload["score"],
             "grade": payload["grade"], "stage": payload["stage"],
             "score_version": payload["score_version"], "event_id": event_id},
            evidence={"source": "dao.score_lead",
                      "note": "评分列与 scored 事件同事务落库；不反写 qualified、不改 evidence"},
        )

    def lead_priority(self, *, grade: str | None = None,
                      limit: int = 50) -> list[dict[str, Any]]:
        """只读 v_lead_priority：排序与建议动作，不构成授权、不产生写操作。"""
        sql = "SELECT * FROM v_lead_priority"
        args: list[str | int] = []
        if grade is not None:
            sql += " WHERE grade = ?"
            args.append(grade)
        sql += " ORDER BY score DESC, id LIMIT ?"
        args.append(max(1, min(int(limit), 200)))
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql, args)]

    def list_leads(self, *, limit: int = 500) -> list[dict[str, Any]]:
        """只读线索池：给工作台展示「全部线索」，不套用 v_lead_priority 的联络排除口径。

        `v_lead_priority` 会隐藏已进入联络状态的线索（护栏口径），但线索池需要看到
        全量，否则联络过的线索会从界面上「消失」。本方法只读 `lead_creators`，不排序视图、
        不改任何状态。
        """
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM lead_creators ORDER BY score DESC, id DESC LIMIT ?",
                (max(1, min(int(limit), 1000)),))]

    def list_lead_events(self, *, lead_id: int | None = None,
                         event_type: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM lead_events WHERE 1 = 1"
        args: list[str | int] = []
        if lead_id is not None:
            sql += " AND lead_id = ?"
            args.append(lead_id)
        if event_type is not None:
            sql += " AND event_type = ?"
            args.append(event_type)
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql + " ORDER BY id", args)]

