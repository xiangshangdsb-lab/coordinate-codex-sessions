"""Synthetic work-unit planning and exact invalidation across a correction."""
import io
from contextlib import redirect_stdout
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "tools")]
import develop as dev
import measure_rework as lab


def tasks(weights):
    return dict(goal="Export", tasks=[
        dict(id=f"x{i}", files=[f"x{i}"], goal="same", acceptance=[f"Check {i}"], read_files=["rules"],
             work_units=weight, depends_on=[]) for i, weight in enumerate(weights)])


class WorkUnits(unittest.TestCase):
    def pairs(self, draft):
        return dev.planning_report(dev.plan_draft(draft))["groups"]

    def test_smallest_partner_skips_incompatible_long_items(self):
        raw = tasks([8, 7, 6, 1, 2, 3, 3])
        self.assertEqual(self.pairs(raw), {"x1": ["x1", "x3"], "x2": ["x2", "x4"]})
        for row in raw["tasks"]:
            row["work_units"] = 1
        self.assertEqual(self.pairs(raw), {})
        for row in raw["tasks"]:
            row.pop("work_units")
        self.assertEqual(len(self.pairs(raw)), 2)

    def test_protected_and_estimate_validation(self):
        for field in ("keep_separate", "risk"):
            raw = tasks([2, 1, 1, 8])
            raw["tasks"][0][field] = True if field == "keep_separate" else "high"
            self.assertEqual(self.pairs(raw), {"x1": ["x1", "x2"]})
        for bad in ({"work_units": True}, {"work_units": 0}, {"work_units": 1.2}, {"risk": []},
                    {"work_units": None}, {"risk": "unknown"}, {"work_units": 100000000}):
            raw = tasks([1, 2, 4])
            raw["tasks"][0].update(bad)
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                dev.plan_draft(raw)
        raw = tasks([1, 2, 4])
        raw["tasks"][0].pop("work_units")
        with self.assertRaises(ValueError):
            dev.plan_draft(raw)

    def test_projection_exposes_units_and_preserves_plan_order(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "rules").write_bytes(b"data")
            raw = tasks([2, 7, 1, 8])
            with patch.object(sys, "stdin", io.StringIO(json.dumps(raw))), redirect_stdout(io.StringIO()) as out:
                status = dev.main(["--workspace", tmp, "--check-plan", "-", "--auto-plan"])
            self.assertEqual(status, 0, out.getvalue())
            report = json.loads(out.getvalue())["planning"]
            self.assertEqual(report["groups"], {"x1": ["x1", "x2"]})
            self.assertEqual(report["work_units"], {"original": 8, "planned": 8})
            self.assertEqual(report["prompt_version"], 8)
            self.assertEqual(report["author_batches"], [["x0", "x1", "x3"]])

    def test_no_critical_path_growth_or_duplicate_work(self):
        fixed = lab.exercise("mixed", "fixed")
        new = lab.exercise("mixed", "planned")
        self.assertEqual(new["groups"], [["t2", "t3"]])
        for key in ("author_path", "review_path"):
            self.assertEqual(fixed[key], new[key])
        self.assertLess(new["wire_bytes"], fixed["wire_bytes"])
        self.assertIsNone(new["tokens"])

    def test_verified_local_repair_reused_only_with_same_ancestors(self):
        partial = lab.exercise("repair", "planned")
        self.assertEqual((partial["rework"], partial["retained"], partial["restarts"]), (1, 1, 1))
        self.assertEqual(partial["reviewed"], 20)
        # Only upstream evidence changes, its file bytes stay identical.
        invalid = lab.exercise("upstream", "planned")
        self.assertEqual((invalid["rework"], invalid["retained"], invalid["restarts"]), (9, 0, 1))
        self.assertEqual(invalid["reviewed"], 20)

    def test_frozen_holdout_coverage_and_repair(self):
        data = lab.fixture("holdout")
        result = lab.exercise("holdout", "planned")
        expected = {frozenset(pair) for pair in data["expected_pairs"]}
        self.assertEqual({frozenset(pair) for pair in result["groups"]}, expected)
        self.assertEqual((result["roots"], result["authored"], result["reviewed"]), (8, 11, 20))
        self.assertEqual((result["retained"], result["rework"], result["restarts"]), (1, 1, 1))
        fixed = lab.exercise("holdout", "fixed")
        for key in ("author_path", "review_path"):
            self.assertLessEqual(result[key], fixed[key])
        self.assertLess(result["wire_bytes"], fixed["wire_bytes"])
