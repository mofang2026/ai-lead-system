"""P1 验收：策略 A/B 编排、四项计数、采样纪律与报告落盘。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from src import errors
from src.adapters.fake import FakeReadAdapter
from src.dao import DAO
from src.registry import build_registry
from src.workflows import lead_hunting as hunting

POST_URL = "https://fake.example.com/p/7001"


class P1LeadHunting(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.report_root = self.root / "reports"
        self.dao = DAO(self.root / "lead.db")
        self.dao.init_db()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _fresh_dao(self, name: str) -> DAO:
        dao = DAO(self.root / name)
        dao.init_db()
        return dao

    def _run(self, scope: hunting.Scope, *, fail_with: str | None = None, dao: DAO | None = None):
        dao = dao or self.dao
        reg = build_registry(dao, FakeReadAdapter(fail_with=fail_with), report_root=self.report_root)
        result = hunting.run(scope, dao, reg, report_root=self.report_root)
        self.assertTrue(result.ok, result.to_json())
        payload = json.loads(Path(result.data["json_path"]).read_text(encoding="utf-8"))
        md = Path(result.data["md_path"]).read_text(encoding="utf-8")
        return result, payload, md

    def test_strategy_a_four_counts(self) -> None:
        _, p, md = self._run(hunting.Scope(strategy="A", max_explore=10))
        self.assertEqual(set(p["counts"]), {"explored", "matched", "skipped", "unverifiable"})
        self.assertEqual(p["counts"]["explored"], 3)
        self.assertEqual(p["counts"]["matched"], 2)
        self.assertEqual(p["counts"]["skipped"], 1)  # 同行命中排除标准
        self.assertEqual(
            p["counts"]["matched"] + p["counts"]["skipped"] + p["counts"]["unverifiable"],
            p["counts"]["explored"],
        )
        for label in ("四项计数", "按策略分样本", "采集状态", "线索", "待核实"):
            self.assertIn(label, md)

    def test_strategy_a_only_top_10_works(self) -> None:
        _, p, _ = self._run(hunting.Scope(strategy="A", max_explore=10))
        sample = p["by_strategy"]["A"]
        self.assertLessEqual(sample["works_analyzed"], 10 * sample["explored"])
        self.assertEqual(sample["works_analyzed"] % 10, 0)

    def test_excluded_peer_not_written(self) -> None:
        self._run(hunting.Scope(strategy="A"))
        self.assertEqual(self.dao.count_leads(), 2)
        with self.dao.connect() as conn:
            row = conn.execute("SELECT 1 FROM lead_creators WHERE creator_id = '10003'").fetchone()
        self.assertIsNone(row)

    def test_strategy_b_demand_evidence_and_pending_verification(self) -> None:
        dao = self._fresh_dao("b.db")
        _, p, md = self._run(hunting.Scope(strategy="B", post_url=POST_URL), dao=dao)
        leads = {item["creator_id"]: item for item in p["leads"]}
        self.assertIn("20001", leads)
        # evidence 保持评论需求原文，不混入简介
        self.assertIn("想找能做品牌视觉的团队", leads["20001"]["evidence"])
        self.assertNotIn("中小企业品牌方", leads["20001"]["evidence"])
        # 无稳定 ID 的评论落在待核实，不写库
        self.assertTrue(any(x["creator_id"] is None for x in p["pending_verification"]))
        self.assertIn("待核实", md)
        with dao.connect() as conn:
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM lead_creators WHERE creator_id = ''").fetchone())
        # 无明确需求证据的评论被跳过
        self.assertGreaterEqual(p["counts"]["skipped"], 1)

    def test_rate_limit_is_separate_status(self) -> None:
        dao = self._fresh_dao("limited.db")
        _, p, md = self._run(hunting.Scope(strategy="A"), fail_with=errors.RATE_LIMITED, dao=dao)
        self.assertTrue(any(s["status"] == "rate_limited" for s in p["collection_status"]))
        self.assertNotIn("无潜客", md)
        self.assertEqual(p["counts"]["explored"], 0)
        with dao.connect() as conn:
            row = conn.execute("SELECT status, error_code FROM collection_runs").fetchone()
        self.assertEqual(row["status"], "rate_limited")
        self.assertEqual(row["error_code"], errors.RATE_LIMITED)

    def test_ab_counts_by_strategy(self) -> None:
        dao = self._fresh_dao("ab.db")
        _, p, _ = self._run(hunting.Scope(strategy="AB", post_url=POST_URL), dao=dao)
        self.assertEqual(set(p["by_strategy"]), {"A", "B"})
        for key in ("explored", "matched", "skipped", "unverifiable"):
            self.assertEqual(p["counts"][key],
                             sum(s[key] for s in p["by_strategy"].values()))
        self.assertTrue(any("分别统计" in n for n in p["notes"]))

    def test_report_write_tool_and_dual_files(self) -> None:
        result, p, _ = self._run(hunting.Scope(strategy="A"))
        self.assertTrue(Path(result.data["md_path"]).exists())
        self.assertTrue(Path(result.data["json_path"]).exists())
        reg = build_registry(self.dao, FakeReadAdapter(), report_root=self.report_root)
        written = reg.call("report.write", {"report": p})
        self.assertTrue(written.ok, written.to_json())
        self.assertTrue(Path(written.data["md_path"]).exists())


if __name__ == "__main__":
    unittest.main()
