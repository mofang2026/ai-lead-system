"""W4 联络草稿与审核闸门（contact_drafts）。"""
from __future__ import annotations

from typing import Any

from src import errors, guard
from src.result import Result
from src.repositories._common import DRAFT_COLUMNS, _now, _sha256_text, _RepositoryMixin

class DraftRepository(_RepositoryMixin):
    # ---- W4 联络草稿与审核闸门（迁移 006）--------------------------------
    # 唯一写入口：草稿由 DAO.create_draft() 具名写入（review_state 恒为 pending），
    # 审核由 DAO.review_draft() 显式推进。不自动审核、不自动联络、不改 contact_requests.state。

    def create_draft(self, row: dict[str, Any]) -> Result:
        """落一条待审草稿；列值来自 `DraftResult.to_row()`，同 `draft_id` 幂等。"""
        unknown = sorted(set(row) - set(DRAFT_COLUMNS))
        missing = sorted(set(DRAFT_COLUMNS) - set(row))
        if unknown or missing:
            return Result.failure(errors.INVALID_PARAMS,
                                 f"草稿列不合契约：未知 {unknown}，缺少 {missing}")
        if not isinstance(row.get("draft_id"), str) or not row["draft_id"].strip():
            return Result.failure(errors.INVALID_PARAMS, "draft_id 必填")
        if not isinstance(row.get("created_by"), str) or not row["created_by"].strip():
            return Result.failure(errors.INVALID_PARAMS, "created_by 必填（触发生成的操作人/流程）")
        if row.get("content_hash") != _sha256_text(str(row.get("content") or "")):
            return Result.failure(errors.DRAFT_MISMATCH, "草稿内容哈希与正文不一致，拒绝落库")
        lead = self.get_lead(row["lead_id"])
        if lead is None or lead["qualified"] != 1:
            return Result.failure(errors.INVALID_PARAMS, "草稿必须绑定合格线索")
        if row.get("evidence_hash") != _sha256_text(lead["evidence"] or ""):
            return Result.failure(errors.DRAFT_MISMATCH,
                                 "草稿证据快照与线索当前 evidence 不一致，拒绝落库")
        with self.connect() as conn:
            existing = conn.execute(
                "SELECT * FROM contact_drafts WHERE draft_id = ?", (row["draft_id"],)
            ).fetchone()
            if existing is not None:
                return Result.success(
                    {"action": "existing", "draft_id": row["draft_id"],
                     "review_state": existing["review_state"], "lead_id": existing["lead_id"]},
                    evidence={"source": "dao.create_draft",
                              "note": "同编号幂等返回，不改变审核状态"})
            conn.execute(
                "INSERT INTO contact_drafts (" + ", ".join(DRAFT_COLUMNS) + ") VALUES ("
                + ", ".join("?" for _ in DRAFT_COLUMNS) + ")",
                tuple(row[c] for c in DRAFT_COLUMNS),
            )
        return Result.success(
            {"action": "inserted", "draft_id": row["draft_id"],
             "lead_id": row["lead_id"], "review_state": "pending",
             "content_hash": row["content_hash"]},
            evidence={"source": "dao.create_draft",
                      "note": "只落待审草稿；不审核、不预览、不发送"},
        )

    def get_draft(self, draft_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM contact_drafts WHERE draft_id = ?",
                               (draft_id,)).fetchone()
        return dict(row) if row else None

    def list_drafts(self, *, lead_id: int | None = None,
                    review_state: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM contact_drafts WHERE 1 = 1"
        args: list[str | int] = []
        if lead_id is not None:
            sql += " AND lead_id = ?"
            args.append(lead_id)
        if review_state is not None:
            sql += " AND review_state = ?"
            args.append(review_state)
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql + " ORDER BY id", args)]

    def review_draft(self, draft_id: str, state: str, *, operator: str,
                     note: str | None = None, reviewed_at: str | None = None) -> Result:
        """显式审核：pending → approved / rejected，写操作人与时间；终态不回退。"""
        failure = self._guard(guard.assert_draft_review, state, operator, note)
        if failure is not None:
            return failure
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM contact_drafts WHERE draft_id = ?",
                               (draft_id,)).fetchone()
            if row is None:
                return Result.failure(errors.DRAFT_REVIEW_REQUIRED, f"草稿不存在：{draft_id}")
            if row["review_state"] != "pending":
                return Result.failure(errors.DUPLICATE,
                                      f"草稿已处于终态 {row['review_state']}，不重复审核")
            conn.execute(
                "UPDATE contact_drafts SET review_state = ?, reviewed_by = ?, "
                "reviewed_at = ?, review_note = ? WHERE draft_id = ?",
                (state, operator.strip(), reviewed_at or _now(), note, draft_id),
            )
        return Result.success(
            {"draft_id": draft_id, "review_state": state, "reviewed_by": operator.strip()},
            evidence={"source": "dao.review_draft",
                      "note": "仅推进审核状态；不预览、不提交、不发送"},
        )

