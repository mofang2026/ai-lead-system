"""备份 / 恢复 / 校验：SQLite 在线备份 + manifest 校验 + 保留策略。

口径：

- **在线备份**：用 `sqlite3.Connection.backup()`，不是文件复制；库正在被面板或
  调度写时也能拿到一致快照（WAL 模式下尤其重要）。
- **可校验**：每份备份一个目录 `backups/<时间戳>/`，内含 `lead.db` 与
  `manifest.json`（sha256 / user_version / 表数量 / integrity_check 结果）；
  恢复前重算 sha256，不一致直接拒绝，不做「尽力恢复」。
- **可保留**：默认只留最近 10 份，超出按时间戳清理最旧。
- **恢复要显式**：目标库已存在时必须 `force=True`，避免误覆盖生产库；恢复过程
  持有写锁，避免与面板/调度同时写。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator

from src import lockfile

BACKUP_KEEP = 10
MANIFEST = "manifest.json"
DB_NAME = "lead.db"


class BackupError(RuntimeError):
    """备份/恢复的校验或前置条件失败；CLI 以退出码 2 上报。"""


def _now() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


@contextmanager
def _connect(path: Path) -> Iterator[sqlite3.Connection]:
    """`with sqlite3.connect(...)` 只提交事务、不关连接；Windows 下会锁住文件。"""
    conn = sqlite3.connect(path)
    try:
        yield conn
    finally:
        conn.close()


def _db_meta(path: Path) -> dict:
    with _connect(path) as conn:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        tables = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table'").fetchone()[0]
    return {"integrity": integrity, "user_version": version, "tables": tables}


def create_backup(db_path: str | Path, out_root: str | Path, *,
                  keep: int = BACKUP_KEEP, at: datetime | None = None) -> dict:
    """在线备份到 `out_root/<时间戳>/`，返回 manifest 内容 + 路径。"""
    source = Path(db_path)
    if not source.is_file():
        raise BackupError(f"数据库不存在：{source}")
    out_root = Path(out_root)
    out_root.mkdir(parents=True, exist_ok=True)

    stamp = (at or datetime.now()).strftime("%Y%m%d-%H%M%S")
    target_dir = out_root / stamp
    suffix = 1
    while target_dir.exists():
        target_dir = out_root / f"{stamp}-{suffix}"
        suffix += 1
    target_dir.mkdir(parents=True)

    with _connect(source) as src_conn, _connect(target_dir / DB_NAME) as dst_conn:
        src_conn.backup(dst_conn)

    meta = _db_meta(target_dir / DB_NAME)
    if meta["integrity"] != "ok":
        shutil.rmtree(target_dir, ignore_errors=True)
        raise BackupError(f"备份完整性校验失败：{meta['integrity']}")

    manifest = {
        "created_at": _now(),
        "source": str(source),
        "db": DB_NAME,
        "size": (target_dir / DB_NAME).stat().st_size,
        "sha256": _sha256(target_dir / DB_NAME),
        "user_version": meta["user_version"],
        "tables": meta["tables"],
        "integrity": meta["integrity"],
    }
    (target_dir / MANIFEST).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    removed = _prune(out_root, keep)
    return {**manifest, "path": str(target_dir), "pruned": removed}


def _prune(out_root: Path, keep: int) -> list[str]:
    if keep <= 0:
        return []
    dirs = sorted(p for p in out_root.iterdir() if p.is_dir() and (p / MANIFEST).is_file())
    removed: list[str] = []
    for old in dirs[:-keep]:
        shutil.rmtree(old, ignore_errors=True)
        removed.append(old.name)
    return removed


def verify(backup_dir: str | Path) -> dict:
    """校验备份：manifest 存在、sha256 一致、intact 为 ok。"""
    directory = Path(backup_dir)
    manifest_path = directory / MANIFEST
    if not manifest_path.is_file():
        raise BackupError(f"不是备份目录（缺 {MANIFEST}）：{directory}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    db_file = directory / str(manifest.get("db") or DB_NAME)
    if not db_file.is_file():
        raise BackupError(f"备份缺少数据库文件：{db_file}")
    actual = _sha256(db_file)
    if actual != manifest.get("sha256"):
        raise BackupError(f"备份校验失败：sha256 不一致（期望 {manifest.get('sha256')}，实际 {actual}）")
    meta = _db_meta(db_file)
    if meta["integrity"] != "ok":
        raise BackupError(f"备份完整性校验失败：{meta['integrity']}")
    return {**manifest, "path": str(directory), "verified": True}


def restore(backup_dir: str | Path, db_path: str | Path, *,
            force: bool = False) -> dict:
    """从备份恢复；目标存在需 force；恢复期间持有写锁。"""
    info = verify(backup_dir)
    target = Path(db_path)
    if target.exists() and not force:
        raise BackupError(f"目标已存在：{target}；确认覆盖请加 --force")
    target.parent.mkdir(parents=True, exist_ok=True)

    backup_file = Path(backup_dir) / str(info.get("db") or DB_NAME)
    with lockfile.write_lock(target.parent, name=target.name + ".restore", timeout=5.0):
        with _connect(backup_file) as src_conn, _connect(target) as dst_conn:
            src_conn.backup(dst_conn)
    for suffix in ("-wal", "-shm"):
        stale = Path(str(target) + suffix)
        if stale.exists():
            try:
                os.remove(stale)
            except OSError:
                pass
    meta = _db_meta(target)
    return {"restored_to": str(target), "user_version": meta["user_version"],
            "tables": meta["tables"], "integrity": meta["integrity"],
            "from": info.get("created_at")}
