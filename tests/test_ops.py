"""A 档线上地基：WAL/超时、迁移原子性、写锁、备份恢复。

这些是「多进程同时写同一份库」时的可靠性底线，全部离线可复现。
"""

import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest import mock

from src import backup, errors, lockfile
from src.dao import DAO
from src.main import main
from src.registry import Registry, ToolSpec
from src.result import Result

ROOT = Path(__file__).resolve().parent.parent


def _insert_lead(dao: DAO, nickname: str) -> None:
    with dao.connect() as conn:
        conn.execute(
            "INSERT INTO lead_creators (platform, creator_id, nickname, homepage_url,"
            " strategy, qualified, evidence, stage) VALUES"
            " ('fake', ?, ?, 'https://fake.example.com/u/1', 'A', 0, '证据', 'new')",
            (f"c-{nickname}", nickname))


class PragmaTest(unittest.TestCase):
    def test_wal_and_busy_timeout(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        dao = DAO(Path(tmp.name) / "w.db")
        dao.init_db()
        with dao.connect() as conn:
            self.assertEqual(
                conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
            self.assertEqual(conn.execute("PRAGMA busy_timeout").fetchone()[0], 5000)
            self.assertEqual(
                conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)


class MigrationAtomicTest(unittest.TestCase):
    def test_failed_migration_rolls_back(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        schema = Path(tmp.name) / "sql"
        schema.mkdir()
        (schema / "001_ok.sql").write_text("CREATE TABLE alpha (x INTEGER);", encoding="utf-8")
        (schema / "002_bad.sql").write_text(
            "CREATE TABLE beta (y INTEGER);\nINSERT INTO missing_table VALUES (1);",
            encoding="utf-8")
        db = Path(tmp.name) / "m.db"
        with mock.patch("src.dao.SCHEMA_DIR", schema):
            with self.assertRaises(sqlite3.OperationalError):
                DAO(db).init_db()
        with DAO(db).connect() as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 1)
            tables = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'")}
        self.assertIn("alpha", tables)
        self.assertNotIn("beta", tables, "失败迁移必须整体回滚，不留半成品 DDL")


class LockTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_reentrant_and_released(self):
        with lockfile.write_lock(self.root, name="w", timeout=0.1):
            with lockfile.write_lock(self.root, name="w", timeout=0.1):
                pass
        with lockfile.write_lock(self.root, name="w", timeout=0.1):
            pass

    def test_other_process_times_out(self):
        code = (
            "import sys\n"
            f"sys.path.insert(0, {str(ROOT)!r})\n"
            "from src import lockfile\n"
            "try:\n"
            f"    with lockfile.write_lock({str(self.root)!r}, name='w', timeout=0.2):\n"
            "        print('ACQUIRED')\n"
            "except lockfile.LockTimeout:\n"
            "    print('LOCKED')\n"
        )
        with lockfile.write_lock(self.root, name="w", timeout=1.0):
            child = subprocess.run([sys.executable, "-c", code], capture_output=True,
                                   text=True, timeout=30, cwd=str(ROOT))
        self.assertIn("LOCKED", child.stdout, child.stderr)

    def test_registry_write_tool_returns_locked(self):
        reg = Registry()
        reg.lock_dir = self.root
        reg.lock_name = "w"
        reg.register(ToolSpec(name="demo.write", description="", capability="write",
                              write=True, risk="low", params={},
                              handler=lambda p: Result.success({"done": True})))
        reg.register(ToolSpec(name="demo.read", description="", capability="read",
                              write=False, risk="low", params={},
                              handler=lambda p: Result.success({"done": True})))
        with mock.patch("src.registry.lockfile.write_lock",
                        side_effect=lockfile.LockTimeout("held")):
            blocked = reg.call("demo.write")
            readable = reg.call("demo.read")
        self.assertFalse(blocked.ok)
        self.assertEqual(blocked.error["code"], errors.LOCKED)
        self.assertTrue(readable.ok, "读工具不受写锁影响")

    def test_registry_write_tool_creates_lock_file(self):
        reg = Registry()
        reg.lock_dir = self.root
        reg.lock_name = "db.write"
        reg.register(ToolSpec(name="demo.write", description="", capability="write",
                              write=True, risk="low", params={},
                              handler=lambda p: Result.success({})))
        self.assertTrue(reg.call("demo.write").ok)
        self.assertTrue(lockfile.lock_path(self.root, "db.write").exists())


class BackupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.db = self.dir / "lead.db"
        self.dao = DAO(self.db)
        self.dao.init_db()
        _insert_lead(self.dao, "备份前")
        self.out = self.dir / "backups"

    def count(self) -> int:
        with self.dao.connect() as conn:
            return conn.execute("SELECT COUNT(*) FROM lead_creators").fetchone()[0]

    def test_backup_manifest_and_restore(self):
        info = backup.create_backup(self.db, self.out, keep=5)
        self.assertEqual(info["user_version"], 10)
        self.assertEqual(len(info["sha256"]), 64)
        self.assertEqual(info["integrity"], "ok")
        manifest = json.loads((Path(info["path"]) / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["sha256"], info["sha256"])

        with self.dao.connect() as conn:
            conn.execute("DELETE FROM lead_creators")
        self.assertEqual(self.count(), 0)

        restored = backup.restore(info["path"], self.db, force=True)
        self.assertEqual(restored["integrity"], "ok")
        self.assertEqual(self.count(), 1)

    def test_restore_requires_force(self):
        info = backup.create_backup(self.db, self.out)
        with self.assertRaises(backup.BackupError):
            backup.restore(info["path"], self.db)

    def test_tampered_backup_is_rejected(self):
        info = backup.create_backup(self.db, self.out)
        db_file = Path(info["path"]) / "lead.db"
        with db_file.open("ab") as fh:
            fh.write(b"tamper")
        with self.assertRaises(backup.BackupError):
            backup.verify(info["path"])

    def test_retention_keeps_latest(self):
        times = [datetime(2026, 1, 1, 9, 0, i) for i in range(3)]
        for at in times:
            backup.create_backup(self.db, self.out, keep=2, at=at)
        kept = sorted(p.name for p in self.out.iterdir() if p.is_dir())
        self.assertEqual(kept, ["20260101-090001", "20260101-090002"])

    def test_cli_backup_and_restore(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = main(["--db", str(self.db), "backup", "--out", str(self.out), "--json"])
        self.assertEqual(code, 0, buf.getvalue())
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["ok"])

        with redirect_stdout(io.StringIO()):
            code = main(["--db", str(self.db), "restore", "--from", payload["path"], "--json"])
        self.assertEqual(code, 2, "目标存在且未加 --force 必须拒绝")

        with redirect_stdout(io.StringIO()):
            code = main(["--db", str(self.db), "restore", "--from", payload["path"],
                         "--force", "--json"])
        self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
