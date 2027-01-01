"""W3 接线验收：DAO 具名写入 → 工具注册 → hunting.run → 报告 → CLI。

全离线：不依赖网络、不调模型、不写工程内的运行态数据库。
重点验证「评分列与 scored 事件同事务」「不反写 qualified/evidence」「stage 不回退」
「报告按分排序」「降级封顶」「评分失败显式上报」「v_contactable 口径不变」。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from src import scoring
from src.adapters.fake import FakeReadAdapter
from src.dao import DAO, LEAD_EVENT_COLUMNS, SCORE_COLUMNS
from src.llm_judge import FallbackJudge
from src.main import build, build_stack
from src.registry import build_registry
from src.workflows import lead_hunting as hunting

ROOT = Path(__file__).resolve().parent.parent
POST_URL = "https://fake.example.com/p/7001"
AT = "2026-12-28 23:40:00"
EVIDENCE = ("我们想找品牌设计团队，需要报价，预算充足，本周尽快，"
            "找团队，有没有推荐，中小企业获客投放独立站")
TERMS = ("品牌", "设计", "中小企业", "获客", "投放", "独立站")


def full_input(**overrides):
    base = dict(
        platform="rss", strategy="B", evidence=EVIDENCE,
        homepage_url="https://example.com/u/10001", nickname="某品牌主",
        source_url="https://example.com/post/1", source_id="entry-10001",
        reason="匹配依据：品牌、设计", gap="", topic="围绕「品牌」的合作边界",
        qualified=True, match_terms=TERMS, exclude_terms=(), degraded=False,
    )
    base.update(overrides)
    return scoring.ScoreInput(**base)


def payload_for(result: scoring.ScoreResult, lead_id: int, *, at: str = AT,
                operator: str | None = "w3-test"):
    return {"lead_id": lead_id,
            "columns": result.to_columns(at),
            "event": scoring.score_event(result, lead_id=lead_id,
                                         scored_at=at, operator=operator)}


class W3Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.dao = DAO(self.root / "w3.db")
        self.dao.init_db()

    def tearDown(self):
        self.tmp.cleanup()

    def _insert(self, creator_id: str = "u-1", *, qualified: int = 1,
                evidence: str = EVIDENCE, stage: str = "new") -> int:
        r = self.dao.record_creator(
            platform="rss", creator_id=creator_id,
            homepage_url=f"https://example.com/u/{creator_id}", strategy="A",
            qualified=qualified, evidence=evidence,
            source_url="https://example.com/post/1", source_id=f"e-{creator_id}")
        self.assertTrue(r.ok, r.to_json())
        if stage != "new":
            with self.dao.connect() as conn:
                conn.execute("UPDATE lead_creators SET stage = ? WHERE id = ?",
                             (stage, r.data["id"]))
        return r.data["id"]

    def _run(self, *, scope=None, judge=None, dao=None, reg=None):
        dao = dao or self.dao
        reg = reg or build_registry(dao, FakeReadAdapter(), report_root=self.root / "reports")
        result = hunting.run(scope or hunting.Scope(strategy="A", max_explore=10),
                             dao, reg, judge=judge, report_root=self.root / "reports")
        self.assertTrue(result.ok, result.to_json())
        payload = json.loads(Path(result.data["json_path"]).read_text(encoding="utf-8"))
        md = Path(result.data["md_path"]).read_text(encoding="utf-8")
        return result, payload, md


class TestDaoScoringContract(W3Case):
    def test_column_constants_match_scoring_contract(self):
        result = scoring.score_lead(full_input())
        self.assertEqual(set(SCORE_COLUMNS), set(result.to_columns(AT)))
        self.assertEqual(set(LEAD_EVENT_COLUMNS),
                         set(scoring.score_event(result, lead_id=1, scored_at=AT)))

    def test_atomic_write_updates_columns_and_event(self):
        lead_id = self._insert()
        result = scoring.score_lead(full_input())
        saved = self.dao.score_lead(**payload_for(result, lead_id))
        self.assertTrue(saved.ok, saved.to_json())
        self.assertEqual(saved.data["action"], "scored")
        self.assertEqual(saved.data["score"], result.score)
        self.assertEqual(saved.data["grade"], result.grade)
        row = self.dao.get_lead(lead_id)
        for key, value in result.to_columns(AT).items():
            self.assertEqual(row[key], value, key)
        events = self.dao.list_lead_events()
        self.assertEqual(len(events), 1)
        ev = events[0]
        self.assertEqual((ev["lead_id"], ev["event_type"], ev["to_value"]),
                         (lead_id, "scored", result.grade))
        self.assertEqual(ev["score_version"], scoring.SCORE_VERSION)
        self.assertEqual(json.loads(ev["detail"])["score"], result.score)
        self.assertNotIn(EVIDENCE, ev["detail"])

    def test_write_does_not_touch_qualified_or_evidence(self):
        lead_id = self._insert()
        before = self.dao.get_lead(lead_id)
        result = scoring.score_lead(full_input())
        self.assertTrue(self.dao.score_lead(**payload_for(result, lead_id)).ok)
        after = self.dao.get_lead(lead_id)
        self.assertEqual(before["qualified"], after["qualified"])
        self.assertEqual(before["evidence"], after["evidence"])
        self.assertEqual(before["source_url"], after["source_url"])
        self.assertIsNone(after["owner"])

    def test_invalid_column_contract_rejected(self):
        lead_id = self._insert()
        result = scoring.score_lead(full_input())
        p = payload_for(result, lead_id)
        bad = dict(p["columns"]); bad["stage"] = "won"
        r = self.dao.score_lead(lead_id=lead_id, columns=bad, event=p["event"])
        self.assertFalse(r.ok)
        self.assertEqual(r.error["code"], "INVALID_PARAMS")
        p2 = dict(p["columns"]); p2.pop("score_reason")
        self.assertFalse(self.dao.score_lead(lead_id=lead_id, columns=p2,
                                             event=p["event"]).ok)
        p3 = dict(p["columns"]); p3["evil"] = 1
        self.assertFalse(self.dao.score_lead(lead_id=lead_id, columns=p3,
                                             event=p["event"]).ok)
        self.assertEqual(self.dao.list_lead_events(), [])

    def test_event_contract_rejected(self):
        lead_id = self._insert()
        result = scoring.score_lead(full_input())
        p = payload_for(result, lead_id)
        self.assertFalse(self.dao.score_lead(
            lead_id=lead_id + 1, columns=p["columns"], event=p["event"]).ok)
        ev = dict(p["event"]); ev["event_type"] = "restage"
        self.assertFalse(self.dao.score_lead(lead_id=lead_id, columns=p["columns"],
                                             event=ev).ok)
        ev = dict(p["event"]); ev["score_version"] = "score-v9"
        self.assertFalse(self.dao.score_lead(lead_id=lead_id, columns=p["columns"],
                                             event=ev).ok)
        self.assertEqual(self.dao.list_lead_events(), [])

    def test_same_version_is_idempotent(self):
        lead_id = self._insert()
        result = scoring.score_lead(full_input())
        p = payload_for(result, lead_id)
        first = self.dao.score_lead(**p)
        second = self.dao.score_lead(**p)
        self.assertEqual(first.data["action"], "scored")
        self.assertEqual(second.data["action"], "existing")
        self.assertEqual(len(self.dao.list_lead_events()), 1)
        self.assertEqual(self.dao.get_lead(lead_id)["score"], result.score)

    def test_new_version_rescores_and_appends_event(self):
        lead_id = self._insert()
        p = payload_for(scoring.score_lead(full_input()), lead_id)
        self.assertTrue(self.dao.score_lead(**p).ok)
        p2 = payload_for(scoring.score_lead(full_input(degraded=True)), lead_id,
                         at="2026-12-29 09:00:00")
        p2["columns"]["score_version"] = "score-v2"
        p2["event"]["score_version"] = "score-v2"
        r = self.dao.score_lead(**p2)
        self.assertEqual(r.data["action"], "rescored")
        self.assertEqual(len(self.dao.list_lead_events()), 2)
        self.assertEqual(self.dao.get_lead(lead_id)["score_version"], "score-v2")
        self.assertEqual([e["score_version"] for e in self.dao.list_lead_events()],
                         ["score-v1", "score-v2"])

    def test_unqualified_and_missing_lead_rejected(self):
        bad = self._insert("unqualified", qualified=0)
        p = payload_for(scoring.score_lead(full_input()), bad)
        r = self.dao.score_lead(**p)
        self.assertFalse(r.ok)
        self.assertIn("不合格", r.error["message"])
        p2 = payload_for(scoring.score_lead(full_input()), bad + 99)
        self.assertFalse(self.dao.score_lead(**p2).ok)
        self.assertEqual(self.dao.list_lead_events(), [])

    def test_stage_is_not_rolled_back(self):
        lead_id = self._insert("contacted", stage="contacted")
        p = payload_for(scoring.score_lead(full_input()), lead_id)
        r = self.dao.score_lead(**p)
        self.assertTrue(r.ok, r.to_json())
        self.assertEqual(r.data["stage"], "contacted")
        self.assertEqual(self.dao.get_lead(lead_id)["stage"], "contacted")
        self.assertEqual([e["event_type"] for e in self.dao.list_lead_events()], ["scored"])

    def test_read_methods_filter_and_sort(self):
        high = self._insert("high")
        mid = self._insert("mid")
        self.assertTrue(self.dao.score_lead(
            **payload_for(scoring.score_lead(full_input()), high)).ok)
        mid_result = scoring.score_lead(full_input(match_terms=("品牌",)))
        self.assertTrue(self.dao.score_lead(**payload_for(mid_result, mid)).ok)
        rows = self.dao.lead_priority()
        self.assertEqual([r["creator_id"] for r in rows], ["high", "mid"])
        self.assertEqual(rows[0]["suggested_action"], scoring.ACTIONS[rows[0]["grade"]])
        self.assertEqual(len(self.dao.lead_priority(grade="A")),
                         sum(1 for r in rows if r["grade"] == "A"))
        self.assertEqual(len(self.dao.lead_priority(limit=1)), 1)
        self.assertEqual(len(self.dao.list_lead_events(lead_id=high)), 1)
        self.assertEqual(len(self.dao.list_lead_events(event_type="scored")), 2)
        self.assertEqual(self.dao.list_lead_events(event_type="restage"), [])


class TestRegistryWiring(W3Case):
    def test_three_tools_registered(self):
        reg = build_registry(self.dao, FakeReadAdapter())
        self.assertEqual(len(reg.names), 41)
        for name in ("lead.score", "lead.priority", "lead.events"):
            spec = reg.spec(name)
            self.assertIsNotNone(spec)
            self.assertIsNotNone(spec.handler)
        self.assertTrue(reg.spec("lead.score").write)
        self.assertFalse(reg.spec("lead.priority").write)
        self.assertFalse(reg.spec("lead.events").write)

    def test_lead_score_tool_writes_atomically(self):
        lead_id = self._insert()
        reg = build_registry(self.dao, FakeReadAdapter())
        result = scoring.score_lead(full_input())
        r = reg.call("lead.score", payload_for(result, lead_id))
        self.assertTrue(r.ok, r.to_json())
        self.assertEqual(self.dao.get_lead(lead_id)["score"], result.score)
        self.assertEqual(len(self.dao.list_lead_events()), 1)

    def test_tool_validation_rejects_bad_params(self):
        reg = build_registry(self.dao, FakeReadAdapter())
        self.assertFalse(reg.call("lead.score", {"lead_id": 1,
                                                 "columns": {}, "event": {}}).ok)
        self.assertFalse(reg.call("lead.score", {"lead_id": "1",
                                                 "columns": {}, "event": {}}).ok)
        self.assertFalse(reg.call("lead.priority", {"limit": 999}).ok)
        self.assertFalse(reg.call("lead.events", {"unexpected": 1}).ok)

    def test_read_tools_return_items_and_count(self):
        lead_id = self._insert()
        reg = build_registry(self.dao, FakeReadAdapter())
        reg.call("lead.score", payload_for(scoring.score_lead(full_input()), lead_id))
        priority = reg.call("lead.priority", {})
        events = reg.call("lead.events", {"lead_id": lead_id})
        self.assertTrue(priority.ok and priority.data["count"] == 1)
        self.assertEqual(priority.data["items"][0]["creator_id"], "u-1")
        self.assertTrue(events.ok and events.data["count"] == 1)
        self.assertEqual(events.data["items"][0]["to_value"], "A")


class _DegradedJudge:
    """模拟一次判定来自规则降级；只实现 Judge 协议 + last_degraded()。"""

    def __init__(self, degraded: bool = True):
        self.degraded = degraded
        self.label = "stub:degraded"

    def judge(self, candidate, scope):
        return hunting.Verdict(True, "规则降级判定：命中匹配词",
                               gap="预算区间未核实", topic="合作边界")

    def last_degraded(self):
        return self.degraded


class TestHuntingWiring(W3Case):
    def test_run_scores_leads_sorts_report_and_writes_events(self):
        result, p, md = self._run()
        scores = [lead["score"] for lead in p["leads"]]
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertTrue(all(lead["scored"] for lead in p["leads"]))
        self.assertEqual(p["scoring"]["scored"], len(p["leads"]))
        self.assertEqual(p["scoring"]["unscored"], 0)
        self.assertEqual(p["scoring"]["failed"], 0)
        self.assertEqual(p["scoring"]["score_version"], scoring.SCORE_VERSION)
        self.assertEqual(sum(p["scoring"]["by_grade"].values()), len(p["leads"]))
        self.assertEqual(result.data["scoring"], p["scoring"])
        self.assertIn("评分与优先级", md)
        self.assertIn("评分 / 档位 / 建议动作", md)
        self.assertTrue(any("score-v1" in n for n in p["notes"]))
        rows = self.dao.lead_priority()
        self.assertEqual({r["creator_id"]: r["score"] for r in rows},
                         {l["creator_id"]: l["score"] for l in p["leads"]})
        self.assertTrue(all(r["stage"] == scoring.STAGE_AFTER_SCORE for r in rows))
        events = self.dao.list_lead_events(event_type="scored")
        self.assertEqual(len(events), len(p["leads"]))
        self.assertTrue(all(e["operator"] == "hunting.run" for e in events))
        # 报告里的可解释字段必须能追到库内 score_reason
        for lead in p["leads"]:
            row = next(r for r in rows if r["creator_id"] == lead["creator_id"])
            full = self.dao.get_lead(row["id"])
            self.assertEqual(json.loads(full["score_reason"])["total"], lead["score"])
            self.assertEqual(lead["score_reason"], json.loads(full["score_reason"]))

    def test_four_counts_unchanged_by_scoring(self):
        _, p, _ = self._run()
        self.assertEqual(set(p["counts"]),
                         {"explored", "matched", "skipped", "unverifiable"})
        self.assertEqual(sum(p["counts"][k] for k in ("matched", "skipped", "unverifiable")),
                         p["counts"]["explored"])
        self.assertEqual(p["counts"]["matched"], len(p["leads"]))

    def test_strategy_b_leads_scored_from_comment_facts(self):
        _, p, _ = self._run(scope=hunting.Scope(strategy="B", post_url=POST_URL))
        leads = {l["creator_id"]: l for l in p["leads"]}
        self.assertIn("20001", leads)
        lead = leads["20001"]
        self.assertTrue(lead["scored"])
        self.assertIn("strategy_b", lead["tags"])
        self.assertIn("has_budget", lead["tags"])
        self.assertIn("想找能做品牌视觉的团队", lead["evidence"])
        self.assertNotIn("中小企业品牌方", lead["evidence"])  # 不混入简介

    def test_report_write_roundtrip_preserves_scoring(self):
        _, p, _ = self._run()
        reg = build_registry(self.dao, FakeReadAdapter(), report_root=self.root / "reports")
        written = reg.call("report.write", {"report": p})
        self.assertTrue(written.ok, written.to_json())
        again = json.loads(Path(written.data["json_path"]).read_text(encoding="utf-8"))
        self.assertEqual(again["scoring"], p["scoring"])
        self.assertEqual([l["score"] for l in again["leads"]],
                         [l["score"] for l in p["leads"]])

    def test_scoring_failure_is_reported_not_silent(self):
        reg = build_registry(self.dao, FakeReadAdapter(), report_root=self.root / "reports")
        # 模拟具名工具未启用：线索仍入库，但评分必须显式标未评分
        reg._tools.pop("lead.score")
        result = hunting.run(hunting.Scope(strategy="A", max_explore=10),
                             self.dao, reg, report_root=self.root / "reports")
        self.assertTrue(result.ok)
        p = json.loads(Path(result.data["json_path"]).read_text(encoding="utf-8"))
        self.assertGreater(len(p["leads"]), 0)
        self.assertTrue(all(not l["scored"] for l in p["leads"]))
        self.assertEqual(p["scoring"]["scored"], 0)
        self.assertEqual(p["scoring"]["failed"], len(p["leads"]))
        self.assertTrue(any("评分未落库" in n for n in p["notes"]))
        self.assertEqual(self.dao.list_lead_events(), [])

    def test_degraded_judgement_caps_grade_and_tags(self):
        _, p, _ = self._run(judge=_DegradedJudge(True))
        self.assertEqual(p["scoring"]["degraded"], len(p["leads"]))
        for lead in p["leads"]:
            self.assertIn(lead["grade"], ("C", "D"))
            self.assertIn("degraded", lead["tags"])
            self.assertEqual(lead["suggested_action"], scoring.DEGRADED_ACTION)
            row = self.dao.get_lead(
                next(r["id"] for r in self.dao.lead_priority()
                     if r["creator_id"] == lead["creator_id"]))
            self.assertEqual(row["grade"], lead["grade"])

    def test_contactable_view_unchanged(self):
        self._run()
        contactable = self.dao.contactable()
        self.assertEqual({r["creator_id"] for r in contactable},
                         {l["creator_id"] for l in self.dao.lead_priority()})
        self.assertIn("score", contactable[0])
        self.assertIn("stage", contactable[0])

    def test_scheduler_run_records_scoring(self):
        dao, reg, sched = build_stack(self.root / "sched.db",
                                      report_root=self.root / "reports",
                                      log_root=self.root / "logs")
        reg_result = sched.register({"task_type": "discover", "scope": {"strategy": "A"},
                                     "cron_expr": "0 9 * * *", "user_confirmed": True})
        self.assertTrue(reg_result.ok, reg_result.to_json())
        run = sched.run(reg_result.data["schedule_id"])
        self.assertTrue(run.ok)
        self.assertEqual(run.data["status"], "ok")
        self.assertIn("scoring", run.data["detail"])
        self.assertEqual(run.data["detail"]["scoring"]["score_version"],
                         scoring.SCORE_VERSION)
        self.assertGreater(run.data["detail"]["scoring"]["scored"], 0)
        self.assertTrue(dao.list_lead_events(event_type="scored"))


class TestFallbackDegradedSignal(unittest.TestCase):
    def test_last_degraded_tracks_each_call(self):
        class Boom:
            label = "boom"
            prompt_version = "judge-v1"
            client = None

            def judge(self, candidate, scope):
                raise RuntimeError("model down")

        candidate = hunting.Candidate(strategy="A", creator_id="x")
        scope = hunting.Scope()
        judge = FallbackJudge(Boom())
        self.assertFalse(judge.last_degraded())
        judge.judge(candidate, scope)
        self.assertTrue(judge.last_degraded())
        self.assertEqual(judge.stats()["fallbacks"], 1)
        # stats 结构不因新增信号而改变
        self.assertIn("circuit_skips", judge.stats())
        self.assertNotIn("last_degraded", judge.stats())


class TestCliWiring(W3Case):
    @staticmethod
    def _cli(*args, timeout=120):
        env = dict(os.environ)
        for key in ("LEAD_JUDGE", "READ_ADAPTER", "RSS_FILE", "LEAD_DB_PATH"):
            env.pop(key, None)
        env["PYTHONIOENCODING"] = "utf-8"
        return subprocess.run(
            [sys.executable, "-m", "src.main", *args], cwd=ROOT,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, env=env)

    def test_discover_cli_writes_scores_and_reports_summary(self):
        db = self.root / "cli.db"
        cp = self._cli("--db", str(db), "discover", "--judge", "rule",
                       "--report-dir", str(self.root / "cli-reports"))
        self.assertEqual(cp.returncode, 0, cp.stdout + cp.stderr)
        out = json.loads(cp.stdout)
        self.assertTrue(out["ok"])
        self.assertIn("scoring", out["data"])
        self.assertEqual(out["data"]["scoring"]["score_version"], scoring.SCORE_VERSION)
        dao = DAO(db)
        self.assertEqual(len(dao.list_lead_events(event_type="scored")),
                         out["data"]["scoring"]["scored"])
        self.assertTrue(all(r["scored_at"] for r in dao.lead_priority()))

    def test_lead_priority_tool_via_cli(self):
        lead_id = self._insert()
        db = self.root / "w3.db"
        self.assertTrue(self.dao.score_lead(
            **payload_for(scoring.score_lead(full_input()), lead_id)).ok)
        cp = self._cli("--db", str(db), "call", "lead.priority",
                       "--params", '{"limit": 5}')
        self.assertEqual(cp.returncode, 0, cp.stdout + cp.stderr)
        out = json.loads(cp.stdout)
        self.assertTrue(out["ok"])
        self.assertEqual(out["data"]["count"], 1)
        self.assertEqual(out["data"]["items"][0]["creator_id"], "u-1")


if __name__ == "__main__":
    unittest.main()
