"""PII 脱敏清单与保留期：第 1 步的**唯一事实来源**。

四个口径，必须一起读：

1. **清单表驱动**：`COLUMN_RULES` 按 `表.列` 声明级别与理由。单测扫描 `PRAGMA table_info`，
   任何「疑似 PII 列」（昵称 / 邮箱 / 正文 / 证据 / 备注 / 目标 / URL…）只要没登记就红灯。
2. **脱敏函数**：
   - `name`   昵称：首尾保留，如 `张*` / `张*丰`；
   - `email`  邮箱：`a***@example.com`；
   - `url`    URL：去掉查询串与片段（`?utm=…` 这类跟踪参数不落出口）；
   - `text`   正文：前 20 字 + `…[len=N,sha256:8]`；
   - `target` 目标标识：只留 `key=hash8`（`email=` / `uid=` / `id=`）。
3. **读出口默认脱敏**：面板快照、`/api/file`、CSV 导出辅助与 notify 消息统一走这里；
   数据库内保留原文供证据链。未脱敏读取只给 `admin`（面板层），并写 `privacy.view_raw` 审计。
4. **保留期与删除**：
   - `prune()` 默认 dry-run（`apply=False` 时不改任何文件 / 库）；只删派生文件，
     `logs/notifications/open.json` 永不删；审计先按月归档 `logs/audit/YYYY-MM.jsonl` 再删库中行；
     第 3 步起 `inbound_replies` 超期行只抹正文为 `[已删除]`（保留 `body_hash` 与匹配骨架）；
   - `forget_lead()` 抹掉昵称 / 证据 / 草稿 / 回复 / 请求正文，置 `[已删除]` 并保留哈希锚点、
     事件链与转化骨架；二次执行幂等。
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import shutil
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from src import errors
from src.result import Result

REDACTED = "[已删除]"
DEFAULT_KEEP_DAYS = 30
NOTIFY_STATE_FILE = "notifications/open.json"   # 待办收件箱：永不自动删除
_ARCHIVE_DIR = "audit"                           # logs/audit/*.jsonl 归档区不参与 logs 清理
_HINT_DBS = {"lead.db", "demo-run.db"}           # 运行库：不在「测试残留库」提示里

# 级别 → 说明（导出 / 文档展示用）
LEVELS = {
    "name": "昵称：首尾保留（如 张* / 张*丰）",
    "email": "邮箱：a***@example.com",
    "url": "URL：去查询串与片段",
    "text": "正文：前 20 字 + …[len=N,sha256:8]",
    "target": "目标标识：只留 key=hash8",
    "keep": "保留：哈希锚点 / 引用 / 评分理由（不含原文，不脱敏）",
}

# 唯一清单：表.列 → (级别, 理由)。新增 PII 列必须先在这里登记。
# 单测 tests/test_privacy_retention.py 会扫描所有表的列名兜底「未登记」。
COLUMN_RULES: dict[str, tuple[str, str]] = {
    "lead_creators.nickname": ("name", "公开昵称（可识别到人）"),
    "lead_creators.homepage_url": ("url", "主页链接，查询串可能带追踪参数"),
    "lead_creators.source_url": ("url", "需求来源链接"),
    "lead_creators.evidence": ("text", "需求原文摘录"),
    "lead_creators.notes": ("text", "人工备注"),
    "comment_posts.post_url": ("url", "帖子链接"),
    "comment_posts.reply_content": ("text", "评论内容"),
    "comment_posts.reply_target_id": ("target", "被回复对象标识"),
    "contact_requests.target_id": ("target", "联络目标标识（邮箱 / 账号 ID）"),
    "contact_requests.content": ("text", "联络正文"),
    "contact_requests.source_url": ("url", "来源链接"),
    "contact_drafts.content": ("text", "草稿正文"),
    "contact_drafts.review_note": ("text", "审核备注"),
    "contact_events.note": ("text", "状态推进备注"),
    "inbound_replies.body": ("text", "回复正文"),
    "inbound_replies.target_id": ("target", "回复方标识"),
    "conversions.note": ("text", "成交说明"),
    "follow_ups.target_id": ("target", "跟进对象标识"),
    "follow_ups.reason": ("text", "跟进理由"),
    "todos.target_id": ("target", "待办对象标识"),
    "todos.reason": ("text", "待办理由"),
    # 以下列名命中「疑似 PII」模式，但语义是哈希锚点 / 引用 / 评分理由：
    # 显式登记为 keep（不脱敏、不删），测试扫描时同样要求「已登记」。
    "lead_creators.score_reason": ("keep", "评分理由（词表/信号），不含证据原文"),
    "contact_requests.content_hash": ("keep", "联络正文哈希锚点：删除后仍可校验"),
    "contact_drafts.content_hash": ("keep", "草稿正文哈希锚点"),
    "contact_drafts.evidence_hash": ("keep", "草稿证据哈希锚点"),
    "inbound_replies.body_hash": ("keep", "回复正文哈希锚点"),
    "inbound_replies.evidence_ref": ("keep", "收件箱来源引用（文件名/批次），不含凭据"),
    "conversions.evidence_ref": ("keep", "外部证据引用（合同号/回执路径）"),
    "contact_requests.evidence_level": ("keep", "证据等级枚举（none/platform-ack/…）"),
    "operator_sessions.note": ("text", "会话备注（login 渠道标记，不含令牌）"),
    "privacy_requests.reason": ("text", "数据主体删除请求的说明（限 200 字）"),
    "verification_records.unfinished_reason": ("keep", "未完成原因代码（枚举），非自由文本"),
}

# 列名 → 级别（读出口按 key 脱敏；同名列表级别必须一致，否则启动即报错）
COLUMN_LEVELS: dict[str, str] = {}
for _qualified, (_level, _why) in COLUMN_RULES.items():
    _column = _qualified.split(".", 1)[1]
    if _level not in LEVELS:
        raise ValueError(f"未知脱敏级别: {_qualified} → {_level}")
    if _column in COLUMN_LEVELS and COLUMN_LEVELS[_column] != _level:
        raise ValueError(f"同名列脱敏级别冲突: {_column}")
    COLUMN_LEVELS[_column] = _level

# 疑似 PII 的列名模式：单测用它扫描 PRAGMA table_info，未登记的匹配列直接失败
SUSPICIOUS_COLUMN_RE = re.compile(
    r"(^|_)(nickname|email|body|content|evidence|notes?|reason|target_id|"
    r"homepage_url|source_url|post_url|reply_content)($|_)")


# ---- 脱敏函数 ----------------------------------------------------------

def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def mask_name(value: Any) -> str:
    """昵称：首尾保留。1 字 → `*`；2 字 → `张*`；3+ 字 → `张*丰`。"""
    s = str(value or "").strip()
    if not s or s == REDACTED:
        return s
    if len(s) == 1:
        return "*"
    if len(s) == 2:
        return s[0] + "*"
    return s[0] + "*" + s[-1]


def mask_email(value: Any) -> str:
    """邮箱：`alice@example.com` → `a***@example.com`；非邮箱串不强行改写域名。"""
    s = str(value or "").strip()
    if not s or s == REDACTED:
        return s
    local, sep, domain = s.partition("@")
    if not sep or not domain:
        return mask_name(s)
    return f"{local[:1] or '*'}***@{domain}"


def mask_url(value: Any) -> str:
    """URL：只保留 scheme://host/path，去掉 `?query` 与 `#fragment`。"""
    s = str(value or "").strip()
    if not s or s == REDACTED:
        return s
    from urllib.parse import urlsplit, urlunsplit
    try:
        parts = urlsplit(s)
    except ValueError:
        return s.split("?", 1)[0].split("#", 1)[0]
    if not parts.scheme or not parts.netloc:
        return s.split("?", 1)[0].split("#", 1)[0]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def mask_text(value: Any, *, keep: int = 20) -> str:
    """正文：前 N 字 + `…[len=N,sha256:8]`。

    超过 N 字保留前 N 字；不超过 N 字的短文本只保留前半，避免「短正文被整段原样带出」。
    """
    s = str(value or "")
    if not s or s == REDACTED:
        return s
    shown = s[:keep] if len(s) > keep else s[:max(1, len(s) // 2)]
    return f"{shown}…[len={len(s)},sha256:{_sha256_hex(s)[:8]}]"


def mask_target(value: Any) -> str:
    """目标标识：只留 `key=hash8`；key 只区分邮箱 / 数字 ID / 其它 ID，不回溯原文。"""
    s = str(value or "").strip()
    if not s or s == REDACTED:
        return s
    if "@" in s:
        key = "email"
    elif s.isdigit():
        key = "uid"
    else:
        key = "id"
    return f"{key}={_sha256_hex(s)[:8]}"


_MASKERS: dict[str, Callable[[str], Any]] = {
    "name": mask_name,
    "email": mask_email,
    "url": mask_url,
    "text": mask_text,
    "target": mask_target,
}


def mask_value(level: str, value: Any) -> Any:
    fn = _MASKERS.get(level)
    if fn is None or not isinstance(value, str):
        return value
    return fn(value)


def mask_rows(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """按列名脱敏行列表；不修改入参，返回新字典。"""
    out: list[dict[str, Any]] = []
    for row in rows or []:
        if not isinstance(row, Mapping):
            continue
        item: dict[str, Any] = {}
        for key, value in row.items():
            level = COLUMN_LEVELS.get(key)
            item[key] = mask_value(level, value) if level and isinstance(value, str) else value
        out.append(item)
    return out


def mask_payload(obj: Any) -> Any:
    """递归脱敏任意 JSON 结构：键名命中清单就按级别脱敏，其余原样递归。"""
    if isinstance(obj, Mapping):
        out: dict[str, Any] = {}
        for key, value in obj.items():
            level = COLUMN_LEVELS.get(key)
            if level is not None and isinstance(value, str):
                out[key] = mask_value(level, value)
            else:
                out[key] = mask_payload(value)
        return out
    if isinstance(obj, list):
        return [mask_payload(v) for v in obj]
    return obj


# ---- 自由文本兜底（报告 / 文件 / 通知）----------------------------------

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_URL_RE = re.compile(r"https?://[^\s)\]>\"'，。；）】]+")


def scrub_text(text: Any, *, names: Iterable[str] = ()) -> Any:
    """自由文本脱敏：邮箱 → `a***@domain`；URL → 去查询串；已知昵称 → `张*`。"""
    if not isinstance(text, str) or not text or text == REDACTED:
        return text
    out = _EMAIL_RE.sub(lambda m: mask_email(m.group(0)), text)
    out = _URL_RE.sub(lambda m: mask_url(m.group(0)), out)
    for name in sorted({str(n).strip() for n in names or () if str(n or "").strip()},
                       key=len, reverse=True):
        if len(name) >= 2 and name != REDACTED and name in out:
            out = out.replace(name, mask_name(name))
    return out


def _scrub_tree(obj: Any, names: Iterable[str]) -> Any:
    if isinstance(obj, Mapping):
        out: dict[str, Any] = {}
        for key, value in obj.items():
            level = COLUMN_LEVELS.get(key)
            if level is not None and isinstance(value, str):
                out[key] = mask_value(level, value)
            else:
                out[key] = _scrub_tree(value, names)
        return out
    if isinstance(obj, list):
        return [_scrub_tree(v, names) for v in obj]
    if isinstance(obj, str):
        return scrub_text(obj, names=names)
    return obj


def mask_file_text(text: str, *, suffix: str = "", names: Iterable[str] = ()) -> str:
    """读出口的文件脱敏：JSON 结构化脱敏 + 残留字符串兜底；其它文本按自由文本脱敏。"""
    if (suffix or "").lower() == ".json":
        try:
            data = json.loads(text)
        except ValueError:
            return scrub_text(text, names=names)
        return json.dumps(_scrub_tree(data, names), ensure_ascii=False, indent=2)
    return scrub_text(text, names=names)


def mask_csv_text(text: str, *, names: Iterable[str] = ()) -> str:
    """CSV 导出脱敏辅助：按表头列名命中清单脱敏，其余单元格走自由文本兜底。"""
    reader = csv.reader(io.StringIO(text))
    rows = list(reader)
    if not rows:
        return text
    header = rows[0]
    levels = [COLUMN_LEVELS.get(col) for col in header]
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(header)
    for row in rows[1:]:
        out: list[str] = []
        for idx, cell in enumerate(row):
            level = levels[idx] if idx < len(levels) else None
            if level:
                out.append(str(mask_value(level, cell)))
            else:
                out.append(str(scrub_text(cell, names=names)))
        writer.writerow(out)
    return buf.getvalue()


# ---- 保留期：超期统计 + prune -------------------------------------------

def _mtime(path: Path) -> datetime:
    return datetime.fromtimestamp(path.stat().st_mtime)


def _backup_mtime(entry: Path) -> datetime:
    manifest = entry / "manifest.json"
    try:
        if manifest.is_file():
            return _mtime(manifest)
        if entry.is_dir():
            latest = max((_mtime(p) for p in entry.rglob("*") if p.is_file()),
                         default=_mtime(entry))
            return latest
    except OSError:
        pass
    return _mtime(entry)


def _scan_overdue(root: Path, *, report_root: Path | None, keep_days: int,
                  now: datetime) -> tuple[list[Path], list[Path]]:
    cutoff = now - timedelta(days=keep_days)
    rep_dir = report_root or (root / "reports")
    old_reports = ([p for p in rep_dir.rglob("*") if p.is_file() and _mtime(p) < cutoff]
                   if rep_dir.is_dir() else [])
    bak_dir = root / "backups"
    old_backups = ([p for p in sorted(bak_dir.iterdir()) if _backup_mtime(p) < cutoff]
                   if bak_dir.is_dir() else [])
    return old_reports, old_backups


def _scrub_replies(db_path: Path, *, cutoff_text: str, apply: bool) -> dict[str, Any]:
    """第 3 步：超期 `inbound_replies` 行只抹正文为 `[已删除]`，保留 body_hash 与匹配骨架。

    只抹不删行：`conversions.reply_id` 与状态推进仍可追溯到同一条回复证据；
    `body_hash` 保留，事后仍能校验「抹除前是哪条原文」（哈希锚点）。
    dry-run 只统计行数。
    """
    result: dict[str, Any] = {"rows": 0, "scrubbed": 0, "error": None}
    if not db_path.is_file():
        return result
    try:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='inbound_replies'"
            ).fetchone()
            if not has_table:
                return result
            rows = conn.execute(
                "SELECT id FROM inbound_replies WHERE body <> ? "
                "AND COALESCE(NULLIF(received_at, ''), created_at, '') <> '' "
                "AND COALESCE(NULLIF(received_at, ''), created_at, '') < ? "
                "ORDER BY id", (REDACTED, cutoff_text)).fetchall()
            ids = [int(r["id"]) for r in rows]
            result["rows"] = len(ids)
            if not apply or not ids:
                return result
            scrubbed = 0
            for start in range(0, len(ids), 500):
                batch = ids[start:start + 500]
                marks = ",".join("?" for _ in batch)
                cur = conn.execute(
                    f"UPDATE inbound_replies SET body = ? WHERE id IN ({marks}) "
                    "AND body <> ?", [REDACTED, *batch, REDACTED])
                scrubbed += max(0, cur.rowcount)
            conn.commit()
            result["scrubbed"] = scrubbed
            return result
        finally:
            conn.close()
    except (sqlite3.Error, OSError) as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
        return result


def overdue_summary(root: str | Path, *, report_root: str | Path | None = None,
                    keep_days: int = DEFAULT_KEEP_DAYS,
                    now: datetime | None = None,
                    db_path: str | Path | None = None) -> dict[str, Any]:
    """超期保留项计数（health 的 retention-overdue 与面板共用；只读不删）。"""
    root_path = Path(root)
    now = now or datetime.now()
    rep = Path(report_root) if report_root else None
    old_reports, old_backups = _scan_overdue(root_path, report_root=rep,
                                             keep_days=keep_days, now=now)
    cutoff = (now - timedelta(days=keep_days)).strftime("%Y-%m-%d %H:%M:%S")
    db = Path(db_path) if db_path else (root_path / "data" / "lead.db")
    replies = _scrub_replies(db, cutoff_text=cutoff, apply=False)["rows"]
    return {
        "keep_days": keep_days,
        "cutoff": cutoff,
        "reports": len(old_reports),
        "backups": len(old_backups),
        "replies": replies,
        "overdue": len(old_reports) + len(old_backups) + replies,
    }


def _rel(root: Path, path: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return str(path)


def _prune_files(paths: list[Path], *, root: Path, apply: bool, limit: int = 200) -> dict[str, Any]:
    listed = [_rel(root, p) for p in sorted(paths)[:limit]]
    removed = 0
    if apply:
        for p in paths:
            try:
                if p.is_dir():
                    shutil.rmtree(p)
                else:
                    p.unlink()
                removed += 1
            except OSError:
                continue
    return {"count": len(paths), "removed": removed,
            "candidates": listed, "truncated": len(paths) > limit}


def _archive_audit(db_path: Path, root: Path, *, cutoff_text: str,
                   apply: bool) -> dict[str, Any]:
    """把超期 audit_log 行按 YYYY-MM 追加到 logs/audit/YYYY-MM.jsonl，再删库中行。

    dry-run 只统计；归档写入成功后才按 id 删除，避免「删了但没归档」。
    """
    result: dict[str, Any] = {"rows": 0, "months": {}, "archived": False,
                              "archive_dir": "logs/audit", "error": None}
    if not db_path.is_file():
        return result
    try:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='audit_log'"
            ).fetchone()
            if not has_table:
                return result
            rows = [dict(r) for r in conn.execute(
                "SELECT id, at, operator, role, action, target, outcome, error_code, detail "
                "FROM audit_log WHERE at < ? ORDER BY id", (cutoff_text,))]
            by_month: dict[str, list[dict[str, Any]]] = {}
            for row in rows:
                month = str(row.get("at") or "")[:7] or "unknown"
                by_month.setdefault(month, []).append(row)
            result["rows"] = len(rows)
            result["months"] = {m: len(v) for m, v in sorted(by_month.items())}
            if not rows or not apply:
                return result
            archive_root = root / "logs" / _ARCHIVE_DIR
            archive_root.mkdir(parents=True, exist_ok=True)
            for month, month_rows in by_month.items():
                path = archive_root / f"{month}.jsonl"
                existing: set[int] = set()
                if path.is_file():
                    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                        try:
                            existing.add(int(json.loads(line)["id"]))
                        except (ValueError, KeyError, TypeError):
                            continue
                with path.open("a", encoding="utf-8") as fh:
                    for row in month_rows:
                        if int(row["id"]) in existing:
                            continue
                        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            ids = [int(r["id"]) for r in rows]
            for start in range(0, len(ids), 500):
                batch = ids[start:start + 500]
                marks = ",".join("?" for _ in batch)
                conn.execute(f"DELETE FROM audit_log WHERE id IN ({marks})", batch)
            conn.commit()
            result["archived"] = True
            return result
        finally:
            conn.close()
    except (sqlite3.Error, OSError) as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
        return result


def prune(root: str | Path, *, db_path: str | Path | None = None,
          keep_days: int = DEFAULT_KEEP_DAYS, apply: bool = False,
          reports: bool = True, logs: bool = True, backups: bool = True,
          audit: bool = True, replies: bool = True,
          now: datetime | None = None, operator: str = "") -> dict[str, Any]:
    """保留期清理：默认 dry-run（apply=False 不改任何文件与库）。

    - reports/ 与 backups/：按 mtime 超过 keep_days 的派生文件 / 旧备份目录；
    - logs/：超期回执 / 验证日志 / 通知摘要等；`logs/notifications/open.json` 永不删，
      `logs/audit/` 归档区不参与 logs 清理；
    - audit_log：先按月归档 `logs/audit/YYYY-MM.jsonl`，再删库中行；
    - inbound_replies（第 3 步）：超期行正文抹为 `[已删除]`（保留 body_hash 与匹配骨架）；
    - data/*.db 里的测试残留库只提示，不自动删除。
    """
    root_path = Path(root)
    now = now or datetime.now()
    cutoff = now - timedelta(days=keep_days)
    cutoff_text = cutoff.strftime("%Y-%m-%d %H:%M:%S")
    db = Path(db_path) if db_path else (root_path / "data" / "lead.db")

    plan: dict[str, Any] = {
        "ok": True, "dry_run": not apply, "keep_days": keep_days,
        "cutoff": cutoff_text, "root": str(root_path),
    }

    # reports
    rep_dir = root_path / "reports"
    old_reports = ([p for p in rep_dir.rglob("*") if p.is_file() and _mtime(p) < cutoff]
                   if (reports and rep_dir.is_dir()) else [])
    plan["reports"] = _prune_files(old_reports, root=root_path, apply=apply) if reports else {
        "count": 0, "removed": 0, "candidates": [], "truncated": False}

    # logs（跳过 logs/audit 归档区与 open.json 状态文件）
    log_candidates: list[Path] = []
    log_dir = root_path / "logs"
    if logs and log_dir.is_dir():
        for p in log_dir.rglob("*"):
            if not p.is_file() or _mtime(p) >= cutoff:
                continue
            rel = p.relative_to(log_dir).as_posix()
            if rel == NOTIFY_STATE_FILE or rel.startswith(_ARCHIVE_DIR + "/"):
                continue
            log_candidates.append(p)
    plan["logs"] = _prune_files(log_candidates, root=root_path, apply=apply) if logs else {
        "count": 0, "removed": 0, "candidates": [], "truncated": False}

    # backups
    bak_dir = root_path / "backups"
    old_backups = ([p for p in sorted(bak_dir.iterdir()) if _backup_mtime(p) < cutoff]
                   if (backups and bak_dir.is_dir()) else [])
    plan["backups"] = _prune_files(old_backups, root=root_path, apply=apply) if backups else {
        "count": 0, "removed": 0, "candidates": [], "truncated": False}

    # audit_log 归档 + 删除
    if audit:
        plan["audit"] = _archive_audit(db, root_path, cutoff_text=cutoff_text, apply=apply)
        if plan["audit"].get("error"):
            plan["ok"] = False
    else:
        plan["audit"] = {"rows": 0, "months": {}, "archived": False,
                         "archive_dir": "logs/audit", "error": None}

    # inbound_replies：超期正文脱敏（只抹不删行）
    if replies:
        plan["replies"] = _scrub_replies(db, cutoff_text=cutoff_text, apply=apply)
        if plan["replies"].get("error"):
            plan["ok"] = False
    else:
        plan["replies"] = {"rows": 0, "scrubbed": 0, "error": None}

    # 测试残留库只提示（data/*.db 中除运行库外的其余库）
    data_dir = root_path / "data"
    test_dbs: list[str] = []
    if data_dir.is_dir():
        for p in sorted(data_dir.glob("*.db")):
            if p.name in _HINT_DBS or (db_path and p.resolve() == db.resolve()):
                continue
            test_dbs.append(p.name)
    plan["hints"] = {"test_dbs": test_dbs, "count": len(test_dbs),
                     "note": "测试残留库不在自动删除范围，只提示；由使用者自行确认后清理"}

    total_removed = (plan["reports"]["removed"] + plan["logs"]["removed"]
                     + plan["backups"]["removed"])
    plan["removed_total"] = total_removed

    if apply and plan["ok"]:
        # 实删才写审计；dry-run 不改库（含审计表）
        try:
            from src import auth as auth_module
            store = auth_module.AuthStore(db)
            store.audit(
                "privacy.prune", operator=operator or "prune", role="",
                target=f"keep_days={keep_days}", outcome="ok",
                detail={"reports": plan["reports"]["removed"],
                        "logs": plan["logs"]["removed"],
                        "backups": plan["backups"]["removed"],
                        "audit_rows": plan["audit"]["rows"],
                        "replies_scrubbed": plan["replies"]["scrubbed"]})
        except Exception:
            pass
    return plan


# ---- 数据主体删除：lead.forget -------------------------------------------

def _now() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


def forget_lead(dao: Any, *, lead_id: Any, confirm: bool = False,
                operator: str | None = None, reason: str | None = None) -> Result:
    """数据主体删除：抹原文、留锚点与骨架，幂等。

    - 抹掉：lead_creators 的 nickname / evidence / notes / homepage_url / source_url；
      关联草稿的 content / review_note；关联请求的 content；回复的 body；
      转化的 note；跟进 / 待办的 reason；联络事件的 note；
    - 保留：lead id / platform / creator_id / 阶段 / 评分 / lead_events / contact_events 骨架 /
      conversions 金额与快照；content_hash / body_hash / evidence_hash 作为哈希锚点不动；
    - 同时写 `privacy_requests` 留痕（request_id 幂等），strict 模式下需要 admin 权限点。
    """
    if not confirm:
        return Result.failure(
            errors.INVALID_PARAMS,
            "数据主体删除必须显式确认：confirm=true（CLI 用 --confirm）")
    if isinstance(lead_id, str) and lead_id.isdigit():
        lead_id = int(lead_id)
    if isinstance(lead_id, bool) or not isinstance(lead_id, int) or lead_id <= 0:
        return Result.failure(errors.INVALID_PARAMS, "lead_id 必须是正整数")

    now = _now()
    with dao.connect() as conn:
        lead = conn.execute(
            "SELECT * FROM lead_creators WHERE id = ?", (lead_id,)).fetchone()
        if lead is None:
            return Result.failure(errors.NO_DATA, f"线索不存在: {lead_id}")
        existing = conn.execute(
            "SELECT request_id, created_at FROM privacy_requests "
            "WHERE lead_id = ? AND action = 'forget' ORDER BY id LIMIT 1",
            (lead_id,)).fetchone()
        if lead["forgotten_at"]:
            return Result.success(
                {"lead_id": lead_id, "already": True,
                 "request_id": existing["request_id"] if existing else "",
                 "forgotten_at": lead["forgotten_at"],
                 "anchor": lead["forgotten_hash"], "scrubbed": {}},
                evidence={"source": "privacy.forget_lead", "captured_at": now,
                          "note": "已删除：幂等返回，不再改写任何行"})

        raw_anchor = "|".join([lead["nickname"] or "", lead["evidence"] or ""])
        anchor = hashlib.sha256(raw_anchor.encode("utf-8")).hexdigest()[:16] if raw_anchor else None
        request_id = "prv-" + hashlib.sha256(f"{lead_id}|{now}".encode("utf-8")).hexdigest()[:16]
        counts: dict[str, int] = {}

        counts["lead_creators"] = conn.execute(
            "UPDATE lead_creators SET nickname = ?, evidence = ?, notes = ?, "
            "homepage_url = ?, source_url = ?, forgotten_at = ?, forgotten_hash = ? "
            "WHERE id = ?",
            (REDACTED, REDACTED, REDACTED, REDACTED, REDACTED, now, anchor, lead_id)).rowcount

        draft_ids = [r["draft_id"] for r in conn.execute(
            "SELECT draft_id FROM contact_drafts WHERE lead_id = ?", (lead_id,)).fetchall()]
        counts["contact_drafts"] = conn.execute(
            "UPDATE contact_drafts SET content = ?, "
            "review_note = CASE WHEN review_note IS NULL OR review_note = '' "
            "THEN review_note ELSE ? END WHERE lead_id = ?",
            (REDACTED, REDACTED, lead_id)).rowcount

        request_ids = {r["request_id"] for r in conn.execute(
            "SELECT request_id FROM contact_requests WHERE platform = ? AND target_id = ?",
            (lead["platform"], lead["creator_id"])).fetchall()}
        if draft_ids:
            marks = ",".join("?" for _ in draft_ids)
            request_ids |= {r["request_id"] for r in conn.execute(
                f"SELECT request_id FROM contact_requests WHERE draft_id IN ({marks})",
                draft_ids).fetchall()}
        request_ids_sorted = sorted(request_ids)
        counts["contact_requests"] = 0
        counts["inbound_replies"] = 0
        counts["contact_events"] = 0
        if request_ids_sorted:
            marks = ",".join("?" for _ in request_ids_sorted)
            counts["contact_requests"] = conn.execute(
                f"UPDATE contact_requests SET content = ? WHERE request_id IN ({marks})",
                [REDACTED, *request_ids_sorted]).rowcount
            counts["contact_events"] = conn.execute(
                f"UPDATE contact_events SET note = ? WHERE request_id IN ({marks}) "
                "AND note IS NOT NULL AND note <> ?",
                [REDACTED, *request_ids_sorted, REDACTED]).rowcount
            counts["inbound_replies"] = conn.execute(
                f"UPDATE inbound_replies SET body = ? WHERE request_id IN ({marks}) "
                "AND body <> ?", [REDACTED, *request_ids_sorted, REDACTED]).rowcount
        # 未匹配到请求、但以该对象标识为回复方的回复，一并未命中则补抹
        extra = conn.execute(
            "UPDATE inbound_replies SET body = ? WHERE target_id = ? AND body <> ?",
            (REDACTED, lead["creator_id"], REDACTED)).rowcount
        counts["inbound_replies"] += extra

        counts["conversions"] = conn.execute(
            "UPDATE conversions SET note = ? WHERE lead_id = ? "
            "AND note IS NOT NULL AND note <> ?",
            (REDACTED, lead_id, REDACTED)).rowcount
        counts["follow_ups"] = conn.execute(
            "UPDATE follow_ups SET reason = ? WHERE target_id = ? AND reason <> ?",
            (REDACTED, lead["creator_id"], REDACTED)).rowcount
        counts["todos"] = conn.execute(
            "UPDATE todos SET reason = ? WHERE target_id = ? AND reason <> ?",
            (REDACTED, lead["creator_id"], REDACTED)).rowcount

        detail = json.dumps({"scrubbed": counts, "anchor": anchor}, ensure_ascii=False)
        conn.execute(
            "INSERT OR IGNORE INTO privacy_requests "
            "(request_id, lead_id, action, operator, reason, detail, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (request_id, lead_id, "forget", operator or "", (reason or "")[:200],
             detail, now))

    return Result.success(
        {"lead_id": lead_id, "already": False, "request_id": request_id,
         "forgotten_at": now, "anchor": anchor, "scrubbed": counts,
         "kept": ["lead.id", "platform", "creator_id", "stage", "score",
                  "lead_events", "contact_events", "conversions.amount"]},
        evidence={"source": "privacy.forget_lead", "captured_at": now,
                  "note": "原文已抹为 [已删除]；hash 锚点与事件链保留，二次执行幂等"})
