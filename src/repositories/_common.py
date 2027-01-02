"""repositories 公共件：具名写入列值契约与无状态工具函数。

这些常量原本在 src/dao.py 里，属于「写入契约」而非某个领域，
故单独成模块供各 repository 复用；src.dao 仍重新导出，调用方零改动。
"""
from __future__ import annotations

import hashlib
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

# W3：具名写入的列值契约（与 src/scoring.py 的 ScoreResult.to_columns() / score_event()
# 一一对应；这里显式列出，避免把任意字段名拼进 SQL，也不与 scoring 形成导入环）。
SCORE_COLUMNS = ("score", "grade", "tags", "stage", "owner", "attribution",
                 "scored_at", "score_version", "score_reason")
LEAD_EVENT_COLUMNS = ("lead_id", "event_type", "from_value", "to_value",
                      "score_version", "operator", "detail", "created_at")
# W4：草稿具名写入的列值契约（与 src/drafting.py 的 DraftResult.to_row() 一一对应；
# 同样显式列出，避免把任意字段名拼进 SQL，也不与 drafting 形成导入环）。
DRAFT_COLUMNS = ("draft_id", "lead_id", "content", "content_hash", "basis",
                 "evidence_hash", "model", "prompt_version", "degraded", "checks",
                 "created_by", "created_at")
# W6：回复与转化登记的具名写入列值契约（与 src/replies.py / src/conversion.py 对齐；
# 同样显式列出，避免把任意字段名拼进 SQL）。
REPLY_COLUMNS = ("reply_id", "platform", "account_id", "channel", "external_id",
                 "request_id", "target_id", "match_status", "body", "body_hash",
                 "intent", "evidence_ref", "received_at")
CONVERSION_COLUMNS = ("conversion_id", "lead_id", "request_id", "reply_id",
                      "outcome", "amount", "currency", "note", "evidence_ref",
                      "operator", "occurred_at")
_CONVERSION_SNAPSHOT_COLUMNS = ("score_at_record", "grade_at_record",
                                "score_version_at_record")


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _now() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


class _RepositoryMixin:
    """DAO 混入基类：各 repository 设计为只经 DAO（多继承）实例化后使用。

    connect / _guard / db_path 由 DAO 提供；在此声明以便混入类内部的方法
    能通过 mypy 检查（运行时被 DAO 的实现覆盖，不直接实例化本类）。
    """

    db_path: Path

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:  # pragma: no cover
        raise NotImplementedError("repository 须经 DAO 实例化后使用")

    def _guard(self, fn: Any, *args: Any, **kwargs: Any) -> Any:  # pragma: no cover
        raise NotImplementedError("repository 须经 DAO 实例化后使用")

    def get_lead(self, lead_id: int) -> dict[str, Any] | None:  # pragma: no cover
        raise NotImplementedError("repository 须经 DAO 实例化后使用")

    def verification_snapshot(self, date: str) -> dict[str, Any]:  # pragma: no cover
        raise NotImplementedError("repository 须经 DAO 实例化后使用")

    def platform_write_snapshot(self, date: str) -> dict[str, Any]:  # pragma: no cover
        raise NotImplementedError("repository 须经 DAO 实例化后使用")
