"""巡检通知收件箱（文件态）：把 health gate 的命中项回灌成可跟踪的待办。

为什么落在 `logs/notifications/` 而不是复用 `todos`：

- `todos` 绑定 `follow_ups`（外键 + 到期日），巡检问题没有跟进项，硬塞会破坏语义；
- 巡检是运维事实，不参与业务查询，和 `reports/`、`logs/receipts/` 一样按落盘管理；
- 因此不必为一张通知表推进 schema 版本（当前 v7 已被多处契约测试锁定）。

口径：

- `open.json` 就是"待办收件箱"：同一 `ref`（= 检查项 code）只留一条，命中次数累加；
- 本轮不再命中的条目自动移出，并在 digest 里记为"已恢复"；
- 只写 code / 标题 / 原因 / 计数，**不写线索昵称等原文**，避免把 PII 复制到运维产物；
- 写入用临时文件 + `os.replace`，避免读到半截 JSON。
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any

OPEN_FILE = "open.json"
MAX_ITEMS = 50


def notif_dir(log_root: str | Path) -> Path:
    return Path(log_root) / "notifications"


def load_open(log_root: str | Path, *, limit: int = MAX_ITEMS) -> dict[str, Any]:
    """读收件箱；文件缺失/损坏都退化成空收件箱，面板不该因此 500。"""
    empty: dict[str, Any] = {"updated_at": None, "run_id": None, "items": [], "resolved": []}
    try:
        raw = json.loads((notif_dir(log_root) / OPEN_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return empty
    if not isinstance(raw, dict) or not isinstance(raw.get("items"), list):
        return empty
    return {
        "updated_at": raw.get("updated_at"),
        "run_id": raw.get("run_id"),
        "items": [i for i in raw["items"] if isinstance(i, dict)][:limit],
        "resolved": [i for i in raw.get("resolved") or [] if isinstance(i, dict)],
    }


def sync(log_root: str | Path, failing: list[dict[str, Any]], *, at: datetime,
         run_id: int, report: str) -> dict[str, Any]:
    """合并本轮命中项：新增 / 累加 / 恢复，并返回本轮变更摘要。"""
    now = at.strftime("%Y-%m-%d %H:%M:%S")
    directory = notif_dir(log_root)
    directory.mkdir(parents=True, exist_ok=True)
    previous = {item.get("ref"): item for item in load_open(log_root, limit=10_000)["items"]
                if item.get("ref")}

    order = {"error": 0, "warn": 1, "info": 2}
    opened = updated = 0
    items: list[dict[str, Any]] = []
    for check in sorted(failing, key=lambda c: order.get(str(c.get("level")), 9))[:MAX_ITEMS]:
        ref = str(check.get("code") or "").strip()
        if not ref:
            continue
        old = previous.get(ref)
        if old:
            updated += 1
        else:
            opened += 1
        items.append({
            "ref": ref,
            "level": str(check.get("level") or "warn"),
            "title": str(check.get("title") or ref),
            "why": str(check.get("why") or ""),
            "count": int(check.get("count") or 0),
            "first_seen_at": (old or {}).get("first_seen_at") or now,
            "last_seen_at": now,
            "run_id": run_id,
            "report": report,
        })

    current = {item["ref"] for item in items}
    resolved = [{"ref": ref, "title": item.get("title") or ref,
                 "count": int(item.get("count") or 0), "at": now}
                for ref, item in previous.items() if ref not in current]

    payload = {"updated_at": now, "run_id": run_id, "items": items, "resolved": resolved}
    _atomic_write(directory / OPEN_FILE,
                  json.dumps(payload, ensure_ascii=False, indent=2))
    digest = _write_digest(directory, items, resolved, at, run_id, report,
                           opened=opened, updated=updated)
    return {"opened": opened, "updated": updated, "resolved": len(resolved),
            "open": len(items), "file": str(directory / OPEN_FILE),
            "digest": str(digest)}


def _write_digest(directory: Path, items: list[dict[str, Any]],
                  resolved: list[dict[str, Any]], at: datetime, run_id: int,
                  report: str, *, opened: int, updated: int) -> Path:
    """人读摘要：只写 code / 标题 / 原因 / 计数，不写线索原文。"""
    target = directory / f"discover-{at:%Y%m%d-%H%M%S}-run{run_id}.md"
    lines = [f"# 巡检通知 · {at:%Y-%m-%d %H:%M} · run {run_id}", "",
             f"本轮打开 {opened} · 仍在 {updated} · 恢复 {len(resolved)} · 当前待办 {len(items)}", ""]
    if items:
        lines += ["## 待办", ""]
        for item in items:
            seen = str(item.get("first_seen_at") or "")[:10]
            lines += [f"- [{item['level']}] {item['title']} · 本轮 {item['count']} 条"
                      f"（首次 {seen}）", f"  {item['why']}"]
        lines.append("")
    if resolved:
        lines += ["## 已恢复", ""]
        lines += [f"- {item['ref']}（此前 {item['count']} 条）" for item in resolved]
        lines.append("")
    lines.append(f"巡检报告：{report}")
    target.write_text("\n".join(lines), encoding="utf-8")
    return target


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
