"""W2 前半验收：最小标注评测集 + 判定器基线称量。

全离线：不依赖网络、不初始化线索库、不发起任何写动作。
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

from src import evaluation
from src.result import Result
from src.workflows.lead_hunting import RuleBasedJudge, Scope, Verdict

ROOT = Path(__file__).resolve().parent.parent
SET = ROOT / "evals" / "lead_judge_v1.json"
FIXTURE = ROOT / "tests" / "fixtures" / "ruanyifeng-atom.xml"

BASE_METRICS = {"total": 19, "tp": 6, "fp": 5, "fn": 1, "tn": 7,
                "accuracy": 0.6842, "precision": 0.5455,
                "recall": 0.8571, "f1": 0.6667}
MISMATCH_IDS = {"A04", "N01", "N02", "N03", "N04", "N09"}


def baseline():
    meta, cases = evaluation.load_set(SET)
    return evaluation.evaluate(RuleBasedJudge(), cases, Scope(), meta=meta)


class AlwaysFalseJudge:
    def judge(self, candidate, scope):
        return Verdict(False, "always false")


class BoomJudge:
    def judge(self, candidate, scope):
        raise RuntimeError("model timeout")


class MutatingJudge:
    def judge(self, candidate, scope):
        object.__setattr__(candidate, "evidence", "编造的证据")
        return Verdict(True, "mutated")


class BadShapeJudge:
    def judge(self, candidate, scope):
        return "qualified"


class W2EvalSet(unittest.TestCase):
    def test_set_schema_and_balance(self):
        meta, cases = evaluation.load_set(SET)
        self.assertEqual(meta["set_id"], "lead_judge_v1")
        self.assertEqual(len(cases), 19)
        self.assertEqual(len({c.id for c in cases}), 19)
        self.assertEqual(sum(1 for c in cases if c.expected_qualified), 7)
        self.assertEqual(sum(1 for c in cases if c.origin == "real_snapshot"), 3)
        self.assertEqual(sum(1 for c in cases if c.strategy == "B"), 5)
        for c in cases:
            self.assertIn(c.strategy, ("A", "B"))
            self.assertIn(c.origin, evaluation.ORIGINS)
            self.assertTrue(c.tags and c.evidence.strip() and c.rationale.strip())
            self.assertTrue(c.source)
        # 真实摘录必须能在 fixture 原文里复核，不得创作
        raw = FIXTURE.read_text(encoding="utf-8")
        for c in cases:
            if c.origin == "real_snapshot":
                self.assertTrue(c.source.startswith("tests/fixtures/ruanyifeng-atom.xml#"))
                self.assertIn(c.evidence, raw)
                self.assertIn(c.context, raw)

    def test_fixture_is_real_atom(self):
        root = ET.fromstring(FIXTURE.read_bytes())
        entries = root.findall("{http://www.w3.org/2005/Atom}entry")
        self.assertGreaterEqual(len(entries), 3)

    def test_load_set_rejects_invalid_cases(self):
        base = json.loads(SET.read_text(encoding="utf-8"))
        bad_variants = [
            lambda d: d["cases"][0].update(id=d["cases"][1]["id"]),
            lambda d: d["cases"][0].update(strategy="C"),
            lambda d: d["cases"][0].update(origin="unknown"),
            lambda d: d["cases"][0].update(expected_qualified="yes"),
            lambda d: d["cases"][0].update(evidence=""),
            lambda d: d["cases"][0].update(tags=[]),
            lambda d: d["cases"][0].update(rationale=""),
            lambda d: d.update(cases=[]),
        ]
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "bad.json"
            for mutate in bad_variants:
                d = json.loads(json.dumps(base))
                mutate(d)
                p.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
                with self.subTest(mutate=mutate):
                    with self.assertRaises(evaluation.EvalSetError):
                        evaluation.load_set(p)

    def test_rule_baseline_is_reproducible(self):
        p = baseline()
        self.assertEqual(p["metrics"], BASE_METRICS)
        self.assertTrue(p["evidence_integrity"]["passed"])
        self.assertEqual(p["evidence_integrity"]["errors"], [])
        self.assertEqual(len(p["mismatches"]), 6)
        self.assertEqual({r["id"] for r in p["mismatches"]}, MISMATCH_IDS)
        self.assertEqual(p["by_tag"]["negation"], {"total": 2, "correct": 0, "accuracy": 0.0})
        self.assertEqual(p["by_tag"]["semantic_match"], {"total": 1, "correct": 0, "accuracy": 0.0})
        self.assertEqual(p["by_tag"]["exclude"], {"total": 3, "correct": 3, "accuracy": 1.0})
        self.assertEqual(p["by_strategy"]["B"], {"total": 5, "correct": 5, "accuracy": 1.0})
        self.assertEqual(p["by_origin"]["real_snapshot"],
                         {"total": 3, "correct": 3, "accuracy": 1.0})
        self.assertEqual(p["scope"]["match_terms"], list(Scope().match_terms))

    def test_all_false_positives_are_strategy_a(self):
        p = baseline()
        fps = [r for r in p["cases"] if not r["expected"] and r["predicted"]]
        self.assertEqual({r["strategy"] for r in fps}, {"A"})
        self.assertEqual(len(fps), 5)
        fns = [r for r in p["cases"] if r["expected"] and not r["predicted"]]
        self.assertEqual({r["id"] for r in fns}, {"A04"})

    def test_judge_is_pluggable(self):
        _, cases = evaluation.load_set(SET)
        p = evaluation.evaluate(AlwaysFalseJudge(), cases, Scope(), judge_name="always_false")
        self.assertEqual(p["judge"], "always_false")
        self.assertEqual((p["metrics"]["tp"], p["metrics"]["fp"],
                          p["metrics"]["fn"], p["metrics"]["tn"]), (0, 0, 7, 12))
        self.assertTrue(p["evidence_integrity"]["passed"])

    def test_judge_exception_is_not_silent(self):
        _, cases = evaluation.load_set(SET)
        p = evaluation.evaluate(BoomJudge(), cases, Scope())
        self.assertFalse(p["evidence_integrity"]["passed"])
        self.assertEqual(len(p["evidence_integrity"]["errors"]), 19)
        self.assertTrue(all("JUDGE_EXCEPTION" in r["judge_reason"] for r in p["cases"]))

    def test_integrity_guard_catches_evidence_creation_and_bad_shape(self):
        _, cases = evaluation.load_set(SET)
        p = evaluation.evaluate(MutatingJudge(), cases, Scope())
        self.assertFalse(p["evidence_integrity"]["passed"])
        self.assertTrue(any("修改了 Candidate" in e for e in p["evidence_integrity"]["errors"]))
        p2 = evaluation.evaluate(BadShapeJudge(), cases, Scope())
        self.assertFalse(p2["evidence_integrity"]["passed"])
        self.assertTrue(all(r["judge_reason"] == "INVALID_VERDICT" for r in p2["cases"]))

    def test_scope_override_changes_metrics(self):
        _, cases = evaluation.load_set(SET)
        scope = Scope(match_terms=("周刊", "科技"))
        p = evaluation.evaluate(RuleBasedJudge(), cases, scope)
        self.assertEqual(p["metrics"]["accuracy"], 0.5789)
        self.assertEqual(p["metrics"]["precision"], 0.4286)
        self.assertEqual(p["scope"]["match_terms"], ["周刊", "科技"])

    def test_markdown_report_and_json_are_complete(self):
        p = baseline()
        md = evaluation.to_markdown(p)
        for section in ("## 一、总体指标", "## 二、混淆矩阵", "## 三、分组表现",
                        "## 四、evidence 完整性", "## 五、误判明细", "## 六、结论口径"):
            self.assertIn(section, md)
        self.assertIn("| N01 |", md)
        self.assertIn("不作为系统 evidence 落盘", md)
        self.assertIn("68.4%", md)
        with tempfile.TemporaryDirectory() as td:
            r = evaluation.write_eval_report(p, root=td)
            self.assertIsInstance(r, Result)
            self.assertTrue(r.ok)
            md_path = Path(r.data["md_path"])
            json_path = Path(r.data["json_path"])
            self.assertEqual(md_path.read_text(encoding="utf-8"), md)
            self.assertEqual(json.loads(json_path.read_text(encoding="utf-8"))["metrics"],
                             BASE_METRICS)

    def test_cli_eval_and_invalid_set(self):
        with tempfile.TemporaryDirectory() as td:
            env_root = Path(td)
            db = env_root / "should-not-exist.db"
            proc = subprocess.run(
                [sys.executable, "-m", "src.main", "--db", str(db), "eval",
                 "--report-dir", str(env_root / "reports")],
                cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=120)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = json.loads(proc.stdout)
            self.assertTrue(out["ok"])
            self.assertEqual(out["data"]["metrics"], BASE_METRICS)
            self.assertEqual(out["data"]["mismatches"], 6)
            self.assertTrue(Path(out["data"]["md_path"]).exists())
            self.assertFalse(db.exists(), "eval 不应初始化或写入线索库")

            bad = env_root / "bad.json"
            bad.write_text('{"set_id":"x","cases":[{"id":"X1"}]}', encoding="utf-8")
            proc2 = subprocess.run(
                [sys.executable, "-m", "src.main", "eval", "--set", str(bad)],
                cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=120)
            self.assertEqual(proc2.returncode, 1)
            self.assertEqual(json.loads(proc2.stdout)["error"]["code"], "EVAL_SET_INVALID")


if __name__ == "__main__":
    unittest.main()
