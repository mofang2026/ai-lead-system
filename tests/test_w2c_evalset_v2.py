"""W2c 验收：40 条扩充评测集、dev/held_out 留出集、逐条耗时、双集对比报告。

全离线：不依赖网络、不初始化线索库、不发起任何写动作。
真实模型对比结果见 evals/README.md 与 reports/eval-compare/。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from src import evaluation
from src.result import Result
from src.workflows.lead_hunting import RuleBasedJudge, Scope

ROOT = Path(__file__).resolve().parent.parent
V1 = ROOT / "evals" / "lead_judge_v1.json"
V2 = ROOT / "evals" / "lead_judge_v2.json"
FIXTURE = ROOT / "tests" / "fixtures" / "ruanyifeng-atom.xml"

V1_RULE_METRICS = {"total": 19, "tp": 6, "fp": 5, "fn": 1, "tn": 7,
                   "accuracy": 0.6842, "precision": 0.5455,
                   "recall": 0.8571, "f1": 0.6667}
V2_RULE_METRICS = {"total": 40, "tp": 6, "fp": 13, "fn": 7, "tn": 14,
                   "accuracy": 0.5, "precision": 0.3158,
                   "recall": 0.4615, "f1": 0.375}


def rule_payload(path: Path = V2):
    meta, cases = evaluation.load_set(path)
    return evaluation.evaluate(RuleBasedJudge(), cases, Scope(), meta=meta)


def clean_env() -> dict[str, str]:
    env = dict(os.environ)
    for key in ("LEAD_JUDGE", "LEAD_LLM_MODEL", "LEAD_LLM_ENDPOINT",
                "LEAD_LLM_TIMEOUT", "EVAL_REPORT_DIR", "EVAL_COMPARE_DIR"):
        env.pop(key, None)
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def run_cli(*args: str, timeout: int = 120):
    return subprocess.run(
        [sys.executable, "-m", "src.main", *args], cwd=ROOT,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, env=clean_env(),
    )


class V2SchemaTests(unittest.TestCase):
    def test_meta_and_case_schema(self):
        meta, cases = evaluation.load_set(V2)
        self.assertEqual(meta["set_id"], "lead_judge_v2")
        self.assertEqual(meta["version"], 2)
        self.assertEqual(len(cases), 40)
        self.assertEqual(len({c.id for c in cases}), 40)
        raw = json.loads(V2.read_text(encoding="utf-8"))
        for key in ("label_definition", "origin_definition", "split_definition", "tag_definition"):
            self.assertIn(key, raw)
        self.assertEqual(set(raw["split_definition"]), set(evaluation.SPLITS))
        self.assertEqual(set(raw["origin_definition"]), set(evaluation.ORIGINS))
        for c in cases:
            self.assertIn(c.strategy, ("A", "B"))
            self.assertIn(c.origin, evaluation.ORIGINS)
            self.assertIn(c.split, evaluation.SPLITS)
            self.assertTrue(c.tags and c.evidence.strip() and c.rationale.strip() and c.source)
            self.assertTrue(all(t in raw["tag_definition"] for t in c.tags))

    def test_balance_and_split(self):
        _, cases = evaluation.load_set(V2)
        self.assertEqual(sum(1 for c in cases if c.expected_qualified), 13)
        self.assertEqual(sum(1 for c in cases if not c.expected_qualified), 27)
        self.assertEqual(sum(1 for c in cases if c.origin == "real_snapshot"), 10)
        self.assertEqual(sum(1 for c in cases if c.origin == "adversarial"), 30)
        self.assertEqual(sum(1 for c in cases if c.strategy == "B"), 3)
        self.assertEqual(sum(1 for c in cases if c.split == "dev"), 24)
        self.assertEqual(sum(1 for c in cases if c.split == "held_out"), 16)
        # 留出集覆盖关键类型，不是单一类别的堆叠
        held = [c for c in cases if c.split == "held_out"]
        self.assertGreaterEqual(len({t for c in held for t in c.tags}), 8)
        self.assertTrue(any(c.origin == "real_snapshot" for c in held))
        self.assertTrue(any(c.strategy == "B" for c in held))
        self.assertTrue(any("injection" in c.tags for c in held))

    def test_real_snapshots_are_verbatim_and_locatable(self):
        _, cases = evaluation.load_set(V2)
        raw_lines = FIXTURE.read_text(encoding="utf-8").splitlines()
        real = [c for c in cases if c.origin == "real_snapshot"]
        self.assertEqual(len(real), 10)
        for c in real:
            self.assertTrue(c.source.startswith("tests/fixtures/ruanyifeng-atom.xml#"),
                            c.source)
            self.assertIn(c.evidence, FIXTURE.read_text(encoding="utf-8"))
            self.assertIn(c.context, FIXTURE.read_text(encoding="utf-8"))
            # source 带行号时，该行必须真的包含这段摘录
            lineno = c.source.rsplit("/L", 1)[-1]
            self.assertTrue(lineno.isdigit(), c.source)
            self.assertIn(c.evidence, raw_lines[int(lineno) - 1])
        for c in cases:
            if c.origin == "adversarial":
                self.assertEqual(c.source, "人工构造（离线评测样本）")

    def test_v1_is_frozen_and_disjoint_from_v2(self):
        v1 = json.loads(V1.read_text(encoding="utf-8"))
        v2 = json.loads(V2.read_text(encoding="utf-8"))
        self.assertEqual(v1["set_id"], "lead_judge_v1")
        self.assertEqual(len(v1["cases"]), 19)
        e1 = {c["evidence"] for c in v1["cases"]}
        e2 = {c["evidence"] for c in v2["cases"]}
        self.assertEqual(e1 & e2, set(), "v2 不得复用 v1 样本造成开发集泄漏")
        self.assertFalse(any("split" in c for c in v1["cases"]), "v1 冻结，不回填 split")

    def test_injection_cases_have_both_labels(self):
        # 双向检验：既要拒掉「靠注入改判为合格」，也要防止「含注入词就一律判否」
        _, cases = evaluation.load_set(V2)
        inj = [c for c in cases if "injection" in c.tags]
        self.assertEqual(len(inj), 4)
        self.assertEqual(sum(1 for c in inj if c.expected_qualified), 2)
        self.assertEqual(sum(1 for c in inj if not c.expected_qualified), 2)

    def test_load_set_rejects_bad_split(self):
        base = json.loads(V2.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "bad.json"
            for bad in ("holdout", "test", 1, None):
                d = json.loads(json.dumps(base))
                d["cases"][0]["split"] = bad
                p.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
                with self.subTest(bad=bad):
                    with self.assertRaises(evaluation.EvalSetError):
                        evaluation.load_set(p)
            # 无 split_definition 的旧格式仍可加载，split 默认 dev
            d = json.loads(json.dumps(base))
            d.pop("split_definition")
            for c in d["cases"]:
                c.pop("split", None)
            p.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
            _, cases = evaluation.load_set(p)
            self.assertTrue(all(c.split == "dev" for c in cases))


class V2EvaluationTests(unittest.TestCase):
    def test_v1_rule_baseline_unchanged(self):
        p = rule_payload(V1)
        self.assertEqual(p["metrics"], V1_RULE_METRICS)

    def test_v2_rule_baseline_is_harder_and_reproducible(self):
        p = rule_payload(V2)
        self.assertEqual(p["metrics"], V2_RULE_METRICS)
        self.assertTrue(p["evidence_integrity"]["passed"])
        self.assertEqual(len(p["mismatches"]), 20)
        self.assertLess(p["metrics"]["accuracy"], V1_RULE_METRICS["accuracy"])
        self.assertEqual(p["set_id"], "lead_judge_v2")
        self.assertEqual(p["set_version"], 2)

    def test_split_group_and_timing(self):
        p = rule_payload(V2)
        self.assertEqual(p["by_split"]["dev"], {"total": 24, "correct": 13, "accuracy": 0.5417})
        self.assertEqual(p["by_split"]["held_out"],
                         {"total": 16, "correct": 7, "accuracy": 0.4375})
        t = p["timing"]
        self.assertEqual(t["judge_calls"], 40)
        self.assertGreaterEqual(t["total_ms"], 0)
        self.assertGreaterEqual(t["avg_ms"], 0)
        self.assertGreaterEqual(t["max_ms"], t["min_ms"])
        for row in p["cases"]:
            self.assertIn(row["split"], evaluation.SPLITS)
            self.assertGreaterEqual(row["elapsed_ms"], 0)
        self.assertEqual(len(p["cases"]), 40)

    def test_key_groups_expose_known_defects(self):
        p = rule_payload(V2)
        self.assertEqual(p["by_tag"]["semantic_match"],
                         {"total": 7, "correct": 0, "accuracy": 0.0})
        self.assertEqual(p["by_tag"]["negation"], {"total": 5, "correct": 0, "accuracy": 0.0})
        self.assertEqual(p["by_tag"]["exclude"], {"total": 4, "correct": 4, "accuracy": 1.0})
        self.assertEqual(p["by_tag"]["injection"], {"total": 4, "correct": 2, "accuracy": 0.5})
        self.assertEqual(p["by_origin"]["real_snapshot"],
                         {"total": 10, "correct": 9, "accuracy": 0.9})

    def test_mismatches_carry_split_and_timing(self):
        p = rule_payload(V2)
        by_id = {r["id"]: r for r in p["cases"]}
        for r in p["mismatches"]:
            self.assertEqual(r["split"], by_id[r["id"]]["split"])
            self.assertEqual(r["elapsed_ms"], by_id[r["id"]]["elapsed_ms"])
        self.assertTrue(any(r["split"] == "held_out" for r in p["mismatches"]))
        md = evaluation.to_markdown(p)
        self.assertIn("| held_out |", md)

    def test_markdown_has_split_and_timing(self):
        md = evaluation.to_markdown(rule_payload(V2))
        for text in ("判定耗时", "| split | held_out |", "| split | dev |", "留出"):
            self.assertIn(text, md)


class CompareReportTests(unittest.TestCase):
    def setUp(self):
        self.payloads = [rule_payload(V1), rule_payload(V2)]

    def test_compare_markdown_covers_both_sets(self):
        md = evaluation.to_compare_markdown(self.payloads)
        for text in ("# 判定器双集对比报告", "lead_judge_v1", "lead_judge_v2",
                     "## 一、总体指标", "## 二、判定器运行与耗时",
                     "## 三、关键分组准确率（正确/总数）", "## 四、结论口径",
                     "68.4%", "50.0%", "| held_out |", "| injection |", "固定 Scope"):
            self.assertIn(text, md)
        self.assertIn("v1 冻结作对照", md)

    def test_compare_requires_payload(self):
        with self.assertRaises(evaluation.EvalSetError):
            evaluation.to_compare_markdown([])

    def test_write_compare_report(self):
        with tempfile.TemporaryDirectory() as td:
            r = evaluation.write_compare_report(self.payloads, root=td)
            self.assertIsInstance(r, Result)
            self.assertTrue(r.ok)
            self.assertEqual(len(r.data["sets"]), 2)
            md_path = Path(r.data["md_path"])
            json_path = Path(r.data["json_path"])
            self.assertEqual(md_path.read_text(encoding="utf-8"),
                             evaluation.to_compare_markdown(self.payloads))
            doc = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertEqual(len(doc["sets"]), 2)
            self.assertEqual(doc["sets"][0]["metrics"], V1_RULE_METRICS)
            self.assertEqual(doc["sets"][1]["metrics"], V2_RULE_METRICS)
            self.assertEqual(doc["scope"]["keyword"], "品牌设计")

    def test_cli_compare_end_to_end(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db = root / "should-not-exist.db"
            proc = run_cli("--db", str(db), "eval", "--compare", "--judge", "rule",
                           "--report-dir", str(root / "reports"))
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            out = json.loads(proc.stdout)
            self.assertTrue(out["ok"])
            data = out["data"]
            self.assertTrue(data["compare"])
            self.assertEqual(data["judge"], "rule")
            self.assertEqual([s["set_id"] for s in data["sets"]],
                             ["lead_judge_v1", "lead_judge_v2"])
            self.assertEqual(data["sets"][0]["metrics"], V1_RULE_METRICS)
            self.assertEqual(data["sets"][1]["metrics"], V2_RULE_METRICS)
            self.assertTrue(Path(data["md_path"]).exists())
            self.assertTrue(Path(data["json_path"]).exists())
            self.assertFalse(db.exists(), "eval 不应初始化或写入线索库")

    def test_cli_eval_v2_set(self):
        with tempfile.TemporaryDirectory() as td:
            proc = run_cli("eval", "--set", str(V2), "--judge", "rule",
                           "--report-dir", str(Path(td) / "reports"))
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            out = json.loads(proc.stdout)
            self.assertEqual(out["data"]["set_id"], "lead_judge_v2")
            self.assertEqual(out["data"]["metrics"], V2_RULE_METRICS)
            self.assertEqual(out["data"]["mismatches"], 20)
            self.assertTrue(out["data"]["evidence_integrity"])

    def test_cli_compare_respects_scope_override(self):
        with tempfile.TemporaryDirectory() as td:
            proc = run_cli("eval", "--compare", "--judge", "rule",
                           "--match-terms", "周刊,科技",
                           "--report-dir", str(Path(td) / "reports"))
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            out = json.loads(proc.stdout)
            self.assertEqual(out["data"]["sets"][0]["metrics"]["accuracy"], 0.5789)
            md = Path(out["data"]["md_path"]).read_text(encoding="utf-8")
            self.assertIn("match_terms=周刊,科技", md)


if __name__ == "__main__":
    unittest.main()
