"""W4 草稿工作流：生成待审草稿 / 查询 / 显式审核。

对应 `draft.generate` / `draft.list` / `draft.review` 三个工具，落在 W3 评分的
「建议动作」与 P2 联络授权闸门之间：

    lead.priority → draft.generate（只写 pending 草稿）
                  → draft.review（人工 approve / reject，留操作人 + 时间）
                  → contact.preview（校验 approved + content_hash + 证据未漂移）
                  → contact.confirm（仍须 guard 授权与状态机断言）

边界：
- 生成失败（模型不可用 / 输出不合规）返回 `DRAFT_UNAVAILABLE`，**不降级成模板草稿**；
- 审核只推进 `review_state`，不改 `contact_requests.state`、不预览、不发送；
- 草稿正文返回给审核人查看，但不进报告、不写凭据或原始回包。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from src import errors
from src.adapters.llm import ollama_from_env
from src.drafting import DraftError, DraftGenerator
from src.result import Result


def _now() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


class DraftWorkflow:
    def __init__(self, dao: Any, generator: Any = None) -> None:
        self.dao = dao
        self.generator = generator or DraftGenerator(ollama_from_env())

    def generate(self, p: dict[str, Any]) -> Result:
        """依据单条合格线索的 evidence 生成一条 pending 草稿；不审核、不预览。"""
        lead_id = p.get("lead_id")
        if not isinstance(lead_id, int):
            return Result.failure(errors.INVALID_PARAMS, "lead_id 必须是整数")
        lead = self.dao.get_lead(lead_id)
        if lead is None:
            return Result.failure(errors.INVALID_PARAMS, f"线索不存在：{lead_id}")
        created_by = str(p.get("created_by") or "draft.generate")
        try:
            draft = self.generator.generate(
                lead=lead, created_by=created_by, created_at=_now(),
                topic=str(p.get("topic") or ""),
            )
        except DraftError as exc:
            return Result.failure(
                errors.DRAFT_UNAVAILABLE, f"[{exc.kind}] {exc}",
                evidence={"source": "workflow.draft.generate", "lead_id": lead_id,
                          "note": "模型失败或产出不合规时不降级成模板草稿、不自动联络"})
        saved = self.dao.create_draft(draft.to_row())
        if not saved.ok:
            return saved
        return Result.success(
            {"draft_id": draft.draft_id, "lead_id": draft.lead_id,
             "review_state": "pending", "action": saved.data["action"],
             "content": draft.content, "content_hash": draft.content_hash,
             "basis": list(draft.basis), "checks": list(draft.checks),
             "prompt_version": draft.prompt_version, "model": draft.model},
            evidence={"source": "workflow.draft.generate",
                      "note": "只落待审草稿；须经 draft.review 人工审核后才可进入 contact.preview"},
        )

    def list(self, p: dict[str, Any]) -> Result:
        items = self.dao.list_drafts(lead_id=p.get("lead_id"),
                                     review_state=p.get("review_state"))
        # 列表只给可审字段摘要，不回传正文全文之外的凭据/回包
        rows = [{k: r.get(k) for k in (
            "draft_id", "lead_id", "review_state", "content_hash", "basis",
            "evidence_hash", "model", "prompt_version", "checks", "created_by",
            "created_at", "reviewed_by", "reviewed_at", "review_note")}
            for r in items]
        return Result.success({"items": rows, "count": len(rows)},
                              evidence={"source": "workflow.draft.list",
                                        "note": "只读草稿与审核留痕"})

    def review(self, p: dict[str, Any]) -> Result:
        """人工审核：pending → approved / rejected，必须带 operator。"""
        draft_id = p.get("draft_id")
        if not isinstance(draft_id, str) or not draft_id.strip():
            return Result.failure(errors.INVALID_PARAMS, "draft_id 必填")
        result = self.dao.review_draft(
            draft_id, str(p.get("state") or ""),
            operator=p.get("operator"), note=p.get("note"), reviewed_at=_now(),
        )
        if not result.ok:
            return result
        draft = self.dao.get_draft(draft_id)
        return Result.success(
            dict(result.data, lead_id=draft["lead_id"] if draft else None,
                 content_hash=draft["content_hash"] if draft else None),
            evidence={"source": "workflow.draft.review",
                      "note": "仅推进审核状态；预览与提交仍须显式调用且过 guard"},
        )
