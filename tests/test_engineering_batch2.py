"""工程化清单第 2 批验收：迁移台账（010）与 DAO 拆 repositories（门面不变）。

全离线：临时库 + 临时 sql/ 副本；不启动面板、不查外部平台、不改动真实 sql 文件。
"""
from __future__ import annotations

import hashlib
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src import dao as dao_module
from src import privacy
from src.dao import DAO
from src.repositories import (
    drafts, inbound_replies, leads, operations, outreach, platform,
)
from src.repositories import _common

ROOT = Path(__file__).resolve().parent.parent
SQL_DIR = ROOT / "sql"
MIXINS = (leads.LeadRepository, outreach.OutreachRepository,
          drafts.DraftRepository, inbound_replies.ReplyConversionRepository,
          operations.OperationsRepository, platform.PlatformRepository)
MIGRATION_FILES = sorted(SQL_DIR.glob("[0-9][0-9][0-9]_*.sql"))


def _checksum(path: Path) -> str:
    return hashlib.sha256(path.read_text(encoding="utf-8").encode("utf-8")).hexdigest()


def _copy_sql(dest: Path, upto: int = 999) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    for p in MIGRATION_FILES:
        if int(p.name[:3]) <= upto:
            shutil.copy(p, dest / p.name)


class MigrationLedgerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = self.root / "ledger.db"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _rows(self) -> list[dict]:
        with DAO(self.db).connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM schema_migrations ORDER BY version")]

    def _version(self) -> int:
        with DAO(self.db).connect() as conn:
            return conn.execute("PRAGMA user_version").fetchone()[0]

    def test_fresh_db_has_ten_rows_matching_files(self):
        DAO(self.db).init_db()
        rows = self._rows()
        self.assertEqual(self._version(), 10)
        self.assertEqual(len(rows), 10)
        self.assertEqual([r["version"] for r in rows], list(range(1, 11)))
        for i, row in enumerate(rows, 1):
            f = SQL_DIR / row["name"]
            self.assertTrue(f.name.startswith(f"{i:03d}_"))
            self.assertEqual(row["checksum"], _checksum(f))
            self.assertTrue(row["applied_at"])
            self.assertEqual(row["source"], "migration" if i == 10 else "backfill")

    def test_second_init_is_idempotent(self):
        DAO(self.db).init_db()
        before = self._rows()
        DAO(self.db).init_db()
        self.assertEqual(self._rows(), before)
        self.assertEqual(self._version(), 10)

    def test_schema_is_22_tables_and_4_views(self):
        DAO(self.db).init_db()
        with DAO(self.db).connect() as conn:
            tables = conn.execute(
                "SELECT COUNT(*) AS n FROM sqlite_master "
                "WHERE type = 'table' AND name NOT LIKE 'sqlite_%'").fetchone()["n"]
            views = conn.execute(
                "SELECT COUNT(*) AS n FROM sqlite_master WHERE type = 'view'").fetchone()["n"]
        self.assertEqual(tables, 22)
        self.assertEqual(views, 4)

    def test_upgrade_from_v9_backfills_history(self):
        sql9 = self.root / "sql9"
        _copy_sql(sql9, upto=9)
        with mock.patch("src.dao.SCHEMA_DIR", sql9):
            DAO(self.db).init_db()
        self.assertEqual(self._version(), 9)
        with DAO(self.db).connect() as conn:
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name = 'schema_migrations'").fetchone())

        DAO(self.db).init_db()
        self.assertEqual(self._version(), 10)
        rows = self._rows()
        self.assertEqual(len(rows), 10)
        self.assertEqual([r["source"] for r in rows], ["backfill"] * 9 + ["migration"])
        self.assertEqual(rows[0]["checksum"], _checksum(SQL_DIR / "001_init.sql"))
        DAO(self.db).init_db()
        self.assertEqual(len(self._rows()), 10)

    def test_checksum_mismatch_blocks_ddl_and_preserves_version(self):
        DAO(self.db).init_db()
        before = self._rows()
        sql_bad = self.root / "sql_bad"
        _copy_sql(sql_bad)
        p = next(sql_bad.glob("005_*.sql"))
        p.write_text(p.read_text(encoding="utf-8") + "\n-- tampered\n", encoding="utf-8")
        # 追加一份新迁移：若校验发生在 DDL 之后，这张表就会被错误地建出来
        (sql_bad / "011_should_not_apply.sql").write_text(
            "CREATE TABLE IF NOT EXISTS should_not_exist (id INTEGER);\n", encoding="utf-8")
        with mock.patch("src.dao.SCHEMA_DIR", sql_bad):
            with self.assertRaises(RuntimeError) as ctx:
                DAO(self.db).init_db()
        self.assertIn("校验和不匹配", str(ctx.exception))
        self.assertIn("005_", str(ctx.exception))
        self.assertEqual(self._version(), 10)
        self.assertEqual(self._rows(), before)
        with DAO(self.db).connect() as conn:
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name = 'should_not_exist'").fetchone())

    def test_ledger_has_no_unregistered_pii_columns(self):
        DAO(self.db).init_db()
        with DAO(self.db).connect() as conn:
            cols = [r["name"] for r in conn.execute("PRAGMA table_info(schema_migrations)")]
        self.assertEqual(cols, ["version", "name", "checksum", "applied_at", "source"])
        for col in cols:
            self.assertIsNone(privacy.SUSPICIOUS_COLUMN_RE.search(col), col)
            self.assertNotIn(f"schema_migrations.{col}", privacy.COLUMN_RULES)

    def test_failed_migration_still_rolls_back_without_ledger(self):
        """裁剪过的 SCHEMA_DIR（无 010）不触发台账逻辑，回滚语义保持原样。"""
        sql1 = self.root / "sql1"
        sql1.mkdir()
        (sql1 / "001_broken.sql").write_text(
            "CREATE TABLE boom (id INTEGER);\nTHIS IS NOT SQL;\n", encoding="utf-8")
        with mock.patch("src.dao.SCHEMA_DIR", sql1):
            with self.assertRaises(Exception):
                DAO(self.db).init_db()
        self.assertEqual(self._version(), 0)
        with DAO(self.db).connect() as conn:
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name = 'boom'").fetchone())


class RepositorySplitTest(unittest.TestCase):
    def test_dao_mro_is_six_repository_mixins(self):
        for cls in MIXINS:
            self.assertIn(cls, DAO.__mro__)
        self.assertEqual(DAO.__bases__, MIXINS)

    def test_domain_methods_live_in_repositories_not_in_facade(self):
        owned = {
            leads.LeadRepository: ("record_creator", "score_lead", "list_lead_events"),
            outreach.OutreachRepository: ("record_post", "create_preview", "set_state"),
            drafts.DraftRepository: ("create_draft", "review_draft"),
            inbound_replies.ReplyConversionRepository: ("record_reply", "record_conversion"),
            operations.OperationsRepository: ("create_schedule", "weekly_snapshot"),
            platform.PlatformRepository: ("upsert_platform_session", "upsert_verification"),
        }
        for cls, names in owned.items():
            for name in names:
                self.assertIn(name, vars(cls))
                self.assertNotIn(name, vars(DAO))
                self.assertTrue(callable(getattr(DAO, name)))

    def test_no_duplicate_method_names_across_mixins(self):
        seen: dict[str, str] = {}
        for cls in MIXINS:
            for name, value in vars(cls).items():
                if not callable(value):
                    continue
                self.assertNotIn(name, seen, f"{name} 同时出现在 {seen.get(name)} 与 {cls.__name__}")
                seen[name] = cls.__name__
        self.assertGreater(len(seen), 60)

    def test_contracts_and_helpers_reexported_by_facade(self):
        for name in ("SCORE_COLUMNS", "LEAD_EVENT_COLUMNS", "DRAFT_COLUMNS",
                     "REPLY_COLUMNS", "CONVERSION_COLUMNS",
                     "_CONVERSION_SNAPSHOT_COLUMNS"):
            self.assertIs(getattr(dao_module, name), getattr(_common, name))
        self.assertIs(dao_module._now, _common._now)
        self.assertIs(dao_module._sha256_text, _common._sha256_text)
        self.assertEqual(dao_module.LEDGER_VERSION, 10)

    def test_domain_smoke_across_all_mixins(self):
        """门面 connect / _guard 由各 mixin 通过 self 调用，行为不因拆分改变。"""
        with tempfile.TemporaryDirectory() as td:
            d = DAO(Path(td) / "smoke.db")
            d.init_db()
            r = d.record_creator(platform="rss", creator_id="u-1",
                                 homepage_url="https://example.com/u/1",
                                 strategy="A", qualified=1, evidence="需要品牌设计")
            self.assertTrue(r.ok, r.to_json())
            self.assertEqual(d.count_leads(), 1)
            self.assertEqual(len(d.list_leads()), 1)
            self.assertTrue(d.record_run(platform="rss", strategy="A",
                                         returned_count=1).ok)
            self.assertTrue(d.create_schedule(task_type="discover", scope="rss",
                                              cron_expr="0 9 * * *",
                                              user_confirmed=True).ok)
            self.assertGreaterEqual(d.record_platform_event("preflight"), 1)
            self.assertGreaterEqual(d.record_verification_event("quote"), 1)
            self.assertIn("leads", d.daily_snapshot("2027-01-01"))
            self.assertIn("range", d.weekly_snapshot("2026-12-28", "2027-01-03"))


if __name__ == "__main__":
    unittest.main()
