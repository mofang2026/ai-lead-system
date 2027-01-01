"""W3 验收：评分规则 score-v1 与迁移 005。

全离线：不依赖网络、不调模型、不写线索库以外的任何东西。
覆盖规则常量与 SQL CHECK 一致性、确定性、分档/动作护栏、可解释性、
DAO 具名写入的事件契约、迁移幂等与「从 user_version=4 升级」。
"""
from __future__ import annotations

import json
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path

from src import guard, scoring
from src.dao import DAO
from src.workflows.lead_hunting import Candidate, RuleBasedJudge, Scope, Verdict

ROOT = Path(__file__).resolve().parent.parent
SQL005 = ROOT / "sql" / "005_lead_scoring.sql"
MIGRATIONS = ("001_init.sql", "002_scheduler.sql",
              "003_verification.sql", "004_platform_write.sql")
NEW_COLUMNS = ("score", "grade", "tags", "stage", "owner", "attribution",
               "scored_at", "score_version", "score_reason")

FULL_EVIDENCE = ("我们想找品牌设计团队，需要报价，预算充足，本周尽快，"
                 "找团队，有没有推荐，中小企业获客投放独立站")
FULL_TERMS = ("品牌", "设计", "中小企业", "获客", "投放", "独立站")


def full_input(**overrides):
    base = dict(
        platform="rss", strategy="B", evidence=FULL_EVIDENCE,
        homepage_url="https://example.com/u/10001", nickname="某品牌主",
        source_url="https://example.com/post/1", source_id="entry-10001",
        reason="匹配依据：品牌、设计", gap="", topic="围绕「品牌」的合作边界",
        qualified=True, match_terms=FULL_TERMS, exclude_terms=(), degraded=False,
    )
    base.update(overrides)
    return scoring.ScoreInput(**base)


class TestScoreRule(unittest.TestCase):
    def test_weights_sum_to_max_score(self):
        self.assertEqual(sum(scoring.WEIGHTS.values()), scoring.MAX_SCORE)
        self.assertEqual(tuple(scoring.WEIGHTS), scoring.DIMENSIONS)

    def test_rule_constants_match_sql_check_constraints(self):
        """Python 常量与 SQL 边界必须一致，避免两套标准。"""
        sql = SQL005.read_text(encoding="utf-8")

        def enum_of(pattern: str) -> tuple[str, ...]:
            m = re.search(pattern, sql)
            self.assertIsNotNone(m, pattern)
            return tuple(re.findall(r"'([^']+)'", m.group(1)))

        self.assertEqual(enum_of(r"CHECK\(grade IN \(([^)]*)\)\)"), scoring.GRADES)
        self.assertEqual(enum_of(r"CHECK\(stage IN \(([^)]*)\)\)"), scoring.STAGES)
        self.assertEqual(enum_of(r"CHECK\(event_type IN \(([^)]*)\)\)"), scoring.EVENT_TYPES)
        self.assertIn("CHECK(score BETWEEN 0 AND 100)", sql)
        self.assertIn(f"DEFAULT '{scoring.SCORE_VERSION}'", sql)
        for column in NEW_COLUMNS:
            self.assertIn(f"ADD COLUMN {column}", sql)
        self.assertIn("CREATE VIEW IF NOT EXISTS v_lead_priority", sql)
        self.assertIn("CREATE TABLE IF NOT EXISTS lead_events", sql)

    def test_grade_bands_are_contiguous(self):
        self.assertEqual([scoring.GRADE_MIN[g] for g in scoring.GRADES], [80, 60, 40, 0])
        self.assertEqual(set(scoring.ACTIONS), set(scoring.GRADES))
        for score in range(0, 101):
            grade = scoring.grade_of(score)
            self.assertIn(grade, scoring.GRADES)
            self.assertGreaterEqual(score, scoring.GRADE_MIN[grade])
        self.assertEqual(scoring.grade_of(-5), "D")
        self.assertEqual(scoring.grade_of(200), "A")

    def test_grade_boundaries(self):
        self.assertEqual([scoring.grade_of(x) for x in (0, 39, 40, 59, 60, 79, 80, 100)],
                         ["D", "D", "C", "C", "B", "B", "A", "A"])

    def test_deterministic_and_sum_of_dimensions(self):
        inp = full_input()
        a = scoring.score_lead(inp)
        b = scoring.score_lead(inp)
        self.assertEqual(a, b)
        self.assertEqual(tuple(a.dimensions), scoring.DIMENSIONS)
        for name, value in a.dimensions.items():
            self.assertLessEqual(value, scoring.WEIGHTS[name])
            self.assertGreaterEqual(value, 0)
        self.assertEqual(a.score, sum(a.dimensions.values()))
        self.assertLessEqual(a.score, scoring.MAX_SCORE)
        self.assertFalse(a.blocked)

    def test_full_facts_reach_max_score(self):
        result = scoring.score_lead(full_input())
        self.assertEqual(result.score, 100)
        self.assertEqual(result.grade, "A")
        self.assertEqual(result.dimensions,
                         {"demand": 30, "match": 25, "evidence": 20,
                          "identity": 15, "completeness": 10})

    def test_empty_facts_score_zero(self):
        result = scoring.score_lead(scoring.ScoreInput(platform="rss", strategy="A"))
        self.assertEqual(result.score, 0)
        self.assertEqual(result.grade, "D")
        self.assertFalse(result.blocked)  # 合格但无证据，不是被护栏拦截

    def test_monotonic_with_more_facts(self):
        """可复核事实只会加分，不会因多给证据而倒扣。"""
        base = scoring.ScoreInput(platform="rss", strategy="A", evidence=FULL_EVIDENCE,
                                  match_terms=FULL_TERMS)
        richer = scoring.ScoreInput(
            platform="rss", strategy="A", evidence=FULL_EVIDENCE,
            match_terms=FULL_TERMS, homepage_url="https://example.com/u/1",
            nickname="某品牌主", source_url="https://example.com/post/1",
            source_id="e-1", topic="话题")
        self.assertLess(scoring.score_lead(base).score, scoring.score_lead(richer).score)

    def test_url_judgement_matches_guard(self):
        good = full_input(homepage_url="https://example.com/u/1")
        bad = full_input(homepage_url="/relative/path")
        self.assertEqual(scoring.score_lead(good).dimensions["identity"], 15)
        # bad 少了真实主页的 +10，但 nickname 的 +5 仍应保留
        self.assertEqual(scoring.score_lead(bad).dimensions["identity"], 5)
        self.assertEqual(guard.is_http_url("https://example.com/u/1"), True)
        self.assertEqual(guard.is_http_url("/relative/path"), False)


class TestGuardrails(unittest.TestCase):
    def test_actions_never_auto_send(self):
        for grade in scoring.GRADES:
            action = scoring.suggested_action(grade)
            self.assertNotIn("发送", action)
            self.assertNotIn("自动联络", action)
            self.assertTrue(("人工审核" in action) or ("不联络" in action))

    def test_exclude_terms_block_scoring(self):
        result = scoring.score_lead(full_input(exclude_terms=("同行",),
                                               evidence=FULL_EVIDENCE + " 我们是同行"))
        self.assertEqual(result.score, 0)
        self.assertEqual(result.grade, "D")
        self.assertTrue(result.blocked)
        self.assertIn("排除标准", result.reasons[0])

    def test_unqualified_does_not_score(self):
        result = scoring.score_lead(full_input(qualified=False))
        self.assertEqual(result.score, 0)
        self.assertEqual(result.grade, "D")
        self.assertTrue(result.blocked)
        self.assertEqual(result.tags, ())

    def test_degraded_caps_grade_and_changes_action(self):
        result = scoring.score_lead(full_input(degraded=True))
        self.assertEqual(result.score, 100)   # 分数仍由事实决定，不篡改
        self.assertEqual(result.grade, "C")   # 但档位封顶
        self.assertEqual(result.action, scoring.DEGRADED_ACTION)
        self.assertIn("degraded", result.tags)
        self.assertTrue(any("封顶 C" in r for r in result.reasons))
        self.assertIn("复核", result.action)

    def test_degraded_c_medium_grade_unchanged(self):
        low = scoring.ScoreInput(platform="rss", strategy="A", degraded=True)
        self.assertEqual(scoring.score_lead(low).grade, "D")

    def test_tags_are_whitelisted_and_sorted(self):
        result = scoring.score_lead(full_input(degraded=True))
        self.assertEqual(result.tags, tuple(sorted(result.tags)))
        self.assertTrue(set(result.tags) <= set(scoring.TAG_WHITELIST))
        self.assertEqual(len(result.tags), len(set(result.tags)))
        self.assertIn("has_budget", result.tags)
        self.assertIn("strategy_b", result.tags)


class TestExplainability(unittest.TestCase):
    def setUp(self):
        self.result = scoring.score_lead(full_input())

    def test_score_reason_is_complete_json(self):
        payload = json.loads(self.result.score_reason)
        self.assertEqual(payload["score_version"], scoring.SCORE_VERSION)
        self.assertEqual(payload["total"], self.result.score)
        self.assertEqual(payload["grade"], self.result.grade)
        self.assertEqual(payload["dimensions"], self.result.dimensions)
        self.assertEqual(payload["weights"], scoring.WEIGHTS)
        self.assertEqual(len(payload["reasons"]), len(scoring.DIMENSIONS))
        self.assertFalse(payload["blocked"])
        self.assertIn("action", payload)

    def test_score_reason_carries_no_evidence_text(self):
        payload = json.loads(self.result.score_reason)
        # 只放结构化维度与理由，不把原文正文复制进审计字段
        self.assertNotIn(FULL_EVIDENCE, json.dumps(payload, ensure_ascii=False))

    def test_attribution_format(self):
        self.assertEqual(self.result.attribution, "rss:B:entry-10001")
        sanitized = scoring.score_lead(full_input(source_id="a:b:c"))
        self.assertEqual(sanitized.attribution, "rss:B:a_b_c")

    def test_to_columns_contract(self):
        cols = self.result.to_columns("2026-12-28 23:30:00")
        self.assertEqual(set(cols), set(NEW_COLUMNS))
        self.assertEqual(cols["score"], self.result.score)
        self.assertEqual(cols["grade"], self.result.grade)
        self.assertEqual(cols["stage"], scoring.STAGE_AFTER_SCORE)
        self.assertIsNone(cols["owner"])
        self.assertEqual(cols["score_version"], scoring.SCORE_VERSION)
        self.assertEqual(cols["scored_at"], "2026-12-28 23:30:00")
        self.assertEqual(json.loads(cols["tags"]), list(self.result.tags))
        self.assertEqual(json.loads(cols["score_reason"])["total"], self.result.score)

    def test_score_event_contract(self):
        event = scoring.score_event(self.result, lead_id=7,
                                   scored_at="2026-12-28 23:30:00", operator="reviewer")
        self.assertIn(event["event_type"], scoring.EVENT_TYPES)
        self.assertEqual(event["event_type"], "scored")
        self.assertEqual(event["lead_id"], 7)
        self.assertEqual(event["to_value"], self.result.grade)
        self.assertEqual(event["score_version"], scoring.SCORE_VERSION)
        self.assertEqual(event["operator"], "reviewer")
        self.assertEqual(event["created_at"], "2026-12-28 23:30:00")
        detail = json.loads(event["detail"])
        self.assertEqual(detail["score"], self.result.score)
        self.assertNotIn(FULL_EVIDENCE, event["detail"])

    def test_from_hunting_uses_only_existing_fields(self):
        candidate = Candidate(strategy="A", creator_id="10001",
                              evidence=FULL_EVIDENCE, context="作品摘要",
                              homepage_url="https://example.com/u/10001",
                              nickname="某品牌主", source_url="https://example.com/p/1",
                              source_id="e-1")
        verdict = Verdict(True, "匹配依据：品牌", gap="预算区间未核实", topic="合作边界")
        scope = Scope(platform="rss", match_terms=FULL_TERMS, exclude_terms=("同行",))
        inp = scoring.from_hunting(candidate, verdict, scope, degraded=True)
        self.assertIsInstance(inp, scoring.ScoreInput)
        self.assertEqual(inp.platform, "rss")
        self.assertEqual(inp.text, FULL_EVIDENCE + " 作品摘要")
        self.assertEqual(inp.gap, "预算区间未核实")
        self.assertEqual(inp.topic, "合作边界")
        self.assertEqual(inp.match_terms, FULL_TERMS)
        self.assertEqual(inp.exclude_terms, ("同行",))
        self.assertTrue(inp.degraded)
        self.assertTrue(inp.qualified)
        self.assertGreater(scoring.score_lead(inp).score, 0)

    def test_from_hunting_matches_rule_judge(self):
        candidate = Candidate(strategy="A", creator_id="10001", evidence=FULL_EVIDENCE)
        verdict = RuleBasedJudge().judge(candidate, Scope(match_terms=FULL_TERMS))
        inp = scoring.from_hunting(candidate, verdict, Scope(match_terms=FULL_TERMS))
        self.assertEqual(inp.qualified, verdict.qualified)
        self.assertEqual(inp.reason, verdict.reason)
        self.assertFalse(scoring.score_lead(inp).blocked)


class TestMigration005(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dao = DAO(Path(self.tmp.name) / "w3.db")
        self.dao.init_db()

    def tearDown(self):
        self.tmp.cleanup()

    def _insert_lead(self, conn, creator_id: str, *, qualified: int = 1,
                     score: int = 0, grade: str = "D", stage: str = "new"):
        conn.execute(
            "INSERT INTO lead_creators (platform, creator_id, homepage_url, strategy, "
            " qualified, score, grade, stage) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("rss", creator_id, f"https://example.com/u/{creator_id}", "A",
             qualified, score, grade, stage),
        )

    def test_user_version_is_6(self):
        with self.dao.connect() as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 10)

    def test_new_columns_and_defaults(self):
        with self.dao.connect() as conn:
            cols = {r["name"]: r for r in conn.execute("PRAGMA table_info(lead_creators)")}
            self.assertTrue(set(NEW_COLUMNS) <= set(cols))
            self._insert_lead(conn, "legacy")
            row = conn.execute("SELECT * FROM lead_creators WHERE creator_id='legacy'").fetchone()
        self.assertEqual(row["score"], 0)
        self.assertEqual(row["grade"], "D")
        self.assertEqual(row["stage"], "new")
        self.assertEqual(row["score_version"], scoring.SCORE_VERSION)
        self.assertIsNone(row["scored_at"])
        self.assertIsNone(row["owner"])

    def test_check_constraints_are_enforced(self):
        with self.dao.connect() as conn:
            self._insert_lead(conn, "c1")
            lead_id = conn.execute(
                "SELECT id FROM lead_creators WHERE creator_id='c1'").fetchone()["id"]
            for column, value in (("score", 101), ("score", -1),
                                  ("grade", "X"), ("stage", "mystery")):
                with self.subTest(column=column, value=value):
                    with self.assertRaises(sqlite3.IntegrityError):
                        conn.execute(f"UPDATE lead_creators SET {column} = ?", (value,))
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO lead_events (lead_id, event_type) VALUES (?, 'bogus')",
                             (lead_id,))
            conn.execute("INSERT INTO lead_events (lead_id, event_type, to_value) "
                         "VALUES (?, 'scored', 'A')", (lead_id,))
            self.assertEqual(
                conn.execute("SELECT COUNT(*) AS n FROM lead_events").fetchone()["n"], 1)

    def test_views_indexes_and_event_table(self):
        with self.dao.connect() as conn:
            objects = {r["name"]: r["type"] for r in conn.execute(
                "SELECT name, type FROM sqlite_master")}
        self.assertEqual(objects.get("lead_events"), "table")
        self.assertEqual(objects.get("v_lead_priority"), "view")
        self.assertEqual(objects.get("v_contactable"), "view")
        self.assertEqual(objects.get("idx_leads_score"), "index")
        self.assertEqual(objects.get("idx_lead_events_lead"), "index")

    def test_priority_view_sorted_and_action_mapped(self):
        with self.dao.connect() as conn:
            self._insert_lead(conn, "low", score=40, grade="C")
            self._insert_lead(conn, "high", score=80, grade="A")
            self._insert_lead(conn, "mid", score=60, grade="B")
            self._insert_lead(conn, "unqualified", qualified=0, score=99, grade="A")
            rows = [dict(r) for r in conn.execute("SELECT * FROM v_lead_priority")]
        self.assertEqual([r["creator_id"] for r in rows], ["high", "mid", "low"])
        self.assertEqual([r["suggested_action"] for r in rows],
                         [scoring.ACTIONS["A"], scoring.ACTIONS["B"], scoring.ACTIONS["C"]])

    def test_priority_view_reuses_contactable_exclusion(self):
        with self.dao.connect() as conn:
            self._insert_lead(conn, "busy", score=90, grade="A")
            self._insert_lead(conn, "free", score=70, grade="B")
            conn.execute(
                "INSERT INTO contact_requests (request_id, platform, account_id, "
                " target_id, target_type, channel, content_hash, content, state) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("req-1", "rss", "acct", "busy", "creator", "email",
                 "hash", "hello", "platform_ack"),
            )
            priority = [r["creator_id"] for r in conn.execute(
                "SELECT creator_id FROM v_lead_priority")]
            contactable = [r["creator_id"] for r in conn.execute(
                "SELECT creator_id FROM v_contactable")]
        self.assertEqual(priority, ["free"])
        self.assertEqual(contactable, ["free"])

    def test_v_contactable_still_only_qualified_and_sees_new_columns(self):
        with self.dao.connect() as conn:
            cols = [d[0] for d in conn.execute("SELECT * FROM v_contactable").description]
        self.assertIn("score", cols)   # SELECT l.* 在 ADD COLUMN 后自然展开
        self.assertIn("stage", cols)

    def test_migration_idempotent(self):
        self.dao.init_db()
        self.dao.init_db()
        with self.dao.connect() as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 10)
            cols = [r["name"] for r in conn.execute("PRAGMA table_info(lead_creators)")]
            self.assertEqual(len(cols), len(set(cols)))
            self.assertEqual(sum(1 for c in cols if c in NEW_COLUMNS), len(NEW_COLUMNS))

    def test_upgrade_from_user_version_4(self):
        """模拟已有 v4 库：老行不能被回填或覆盖，新列/事件/视图都要出现。"""
        old = DAO(Path(self.tmp.name) / "old.db")
        with old.connect() as conn:
            for name in MIGRATIONS:
                conn.executescript((ROOT / "sql" / name).read_text(encoding="utf-8"))
            conn.execute("PRAGMA user_version = 4")
            conn.execute(
                "INSERT INTO lead_creators (platform, creator_id, homepage_url, "
                " strategy, qualified, evidence) VALUES (?, ?, ?, ?, ?, ?)",
                ("rss", "old-1", "https://example.com/u/old-1", "A", 1, "历史原文"))
        old.init_db()
        with old.connect() as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 10)
            row = conn.execute("SELECT * FROM lead_creators WHERE creator_id='old-1'").fetchone()
            objects = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master")}
        self.assertEqual(row["evidence"], "历史原文")   # 不创作/不改写 evidence
        self.assertEqual(row["qualified"], 1)
        self.assertEqual(row["score"], 0)
        self.assertEqual(row["grade"], "D")
        self.assertEqual(row["stage"], "new")
        self.assertIsNone(row["scored_at"])
        self.assertTrue({"lead_events", "v_lead_priority"} <= objects)


if __name__ == "__main__":
    unittest.main()
