"""统一返回封装（方案 §5）。

所有工具返回同一形状，Agent 只看到结构化结果与 raw_ref，
原始回包写 logs/raw/，不进模型上下文。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any


@dataclass
class Result:
    ok: bool
    data: dict[str, Any] = field(default_factory=dict)
    evidence: dict[str, Any] = field(default_factory=dict)
    error: dict[str, str] | None = None

    @classmethod
    def success(
        cls,
        data: dict[str, Any] | None = None,
        evidence: dict[str, Any] | None = None,
    ) -> "Result":
        return cls(True, dict(data or {}), dict(evidence or {}), None)

    @classmethod
    def failure(
        cls,
        code: str,
        message: str,
        evidence: dict[str, Any] | None = None,
    ) -> "Result":
        return cls(False, {}, dict(evidence or {}), {"code": code, "message": message})

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "data": self.data,
            "evidence": self.evidence,
            "error": self.error,
        }

    def to_json(self, **kwargs: Any) -> str:
        options: dict[str, Any] = {"ensure_ascii": False, "indent": 2}
        options.update(kwargs)
        return json.dumps(self.to_dict(), **options)
