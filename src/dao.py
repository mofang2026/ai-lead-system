"""薄 DAO 门面：唯一 DB 入口（方案 §4）。

不引入 ORM；Agent / 工具注册表只能通过这里读写 lead.db。
路径在代码内解析，不进模型上下文（零路径拼接）。

工程化清单第 2 批：领域方法按 repositories 拆分（mixin 组合），
本模块只留连接 / 迁移台账 / guard 与类声明；所有方法名、签名与导入点不变。
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from src import guard
from src.result import Result
from src.repositories._common import (
    CONVERSION_COLUMNS, DRAFT_COLUMNS, LEAD_EVENT_COLUMNS, REPLY_COLUMNS,
    SCORE_COLUMNS, _CONVERSION_SNAPSHOT_COLUMNS, _now, _sha256_text,
)
from src.repositories import (drafts, inbound_replies, leads,
                                operations, outreach, platform)

SCHEMA_DIR = Path(__file__).resolve().parent.parent / "sql"

LEDGER_VERSION = 10


def _migration_checksum(path: Path) -> str:
    """sha256(迁移文件 UTF-8 原文)：不含路径 / 时间戳，跨机器可复算。"""
    return _sha256_text(path.read_text(encoding="utf-8"))


def _sql_literal(value: str) -> str:
    """台账 INSERT 要拼进 executescript（不支持参数绑定），显式转义单引号。"""
    return "'" + value.replace("'", "''") + "'"



class DAO(leads.LeadRepository, outreach.OutreachRepository,
          drafts.DraftRepository, inbound_replies.ReplyConversionRepository,
          operations.OperationsRepository, platform.PlatformRepository):
    """门面：领域能力由 repositories mixin 提供，本类负责连接与迁移。"""
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """事务 + 明确关闭连接；Windows 下不关闭会导致临时库文件无法清理。

        WAL + busy_timeout：面板、调度 tick、CLI 可能同时写同一个库，
        没有 WAL 时读会被写阻塞，没有 busy_timeout 会直接抛 `database is locked`。
        """
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA synchronous = NORMAL")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def init_db(self) -> None:
        """按序号幂等应用 sql/NNN_*.sql；比对 PRAGMA user_version，只加表/列不删。

        每份迁移包在一个显式事务里（BEGIN … user_version … COMMIT）：中途失败会
        整体回滚，不会留下半成品 DDL 而版本号没推进（那会导致下次重跑报 duplicate
        column / table already exists）。

        工程化清单第 2 批：从 010 起同一事务里写 schema_migrations 台账；
        每次调用**先校验**已登记行的 checksum，再决定是否应用新迁移，最后回填
        早于台账表存在的历史版本。校验失败时不做任何 DDL，user_version 保持不变。
        """
        files = sorted(SCHEMA_DIR.glob("[0-9][0-9][0-9]_*.sql"))
        with self.connect() as conn:
            self._sync_ledger(conn, files, fill_missing=False)
            current = conn.execute("PRAGMA user_version").fetchone()[0]
            for index, path in enumerate(files, 1):
                if index <= current:
                    continue
                sql = path.read_text(encoding="utf-8")
                ledger_sql = ""
                if index >= LEDGER_VERSION:
                    # 010 及以上：CREATE TABLE 已在本次 script 内，可安全写台账
                    ledger_sql = (
                        "\nINSERT INTO schema_migrations "
                        "(version, name, checksum, applied_at, source) VALUES ("
                        f"{index}, {_sql_literal(path.name)}, "
                        f"{_sql_literal(_migration_checksum(path))}, "
                        f"{_sql_literal(_now())}, 'migration');")
                try:
                    conn.executescript(
                        f"BEGIN;\n{sql}\nPRAGMA user_version = {index};\n"
                        f"{ledger_sql}\nCOMMIT;")
                except Exception:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    raise
            self._sync_ledger(conn, files, fill_missing=True)

    def _sync_ledger(self, conn: sqlite3.Connection, files: list[Path],
                     *, fill_missing: bool) -> None:
        """校验已登记 checksum；fill_missing=True 时补登记历史迁移（backfill）。

        台账表不存在（旧库、或测试用裁剪过的 SCHEMA_DIR）时直接跳过，不改变既有
        迁移流程。已登记行与磁盘文件不一致时抛 RuntimeError，不静默覆盖。
        """
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' "
            "AND name = 'schema_migrations'").fetchone()
        if exists is None:
            return
        for index, path in enumerate(files, 1):
            checksum = _migration_checksum(path)
            row = conn.execute(
                "SELECT checksum, source FROM schema_migrations WHERE version = ?",
                (index,)).fetchone()
            if row is None:
                if fill_missing:
                    conn.execute(
                        "INSERT INTO schema_migrations "
                        "(version, name, checksum, applied_at, source) "
                        "VALUES (?, ?, ?, ?, 'backfill')",
                        (index, path.name, checksum, _now()))
            elif row["checksum"] != checksum:
                raise RuntimeError(
                    f"迁移文件校验和不匹配：{path.name}（v{index}，"
                    f"登记 {row['checksum'][:8]}… / 当前 {checksum[:8]}…）；"
                    "拒绝继续，不改动 user_version")

    def _guard(self, fn, *args: Any, **kwargs: Any) -> Result | None:
        try:
            fn(*args, **kwargs)
            return None
        except guard.GuardError as exc:
            return Result.failure(exc.code, exc.message)
