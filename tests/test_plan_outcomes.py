import sys
import unittest
from copy import deepcopy
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import develop


class PlanOutcomes(unittest.TestCase):
    def setUp(self):
        self.plan = {
            "goal": "Ship", "profile": {"difficulty": "routine"},
            "tasks": [
                {"id": "owner", "goal": "Build", "files": ["a.py"],
                 "profile": {"effort": "low"}},
                {"id": "audit", "goal": "Verify", "role": "check", "files": []},
            ],
        }

    def test_legacy_shape_and_profiles(self):
        self.assertEqual(develop.parse_plan(deepcopy(self.plan)), self.plan)

    def test_trim_and_preserve_all_items(self):
        raw = deepcopy(self.plan)
        for i, row in enumerate([raw] + raw["tasks"]):
            for key in ("deliverables", "acceptance"):
                row[key] = [f"  {key} {i}\t", "\nsecond item "]
        expected = deepcopy(raw)
        for row in [expected] + expected["tasks"]:
            for key in ("deliverables", "acceptance"):
                row[key] = [item.strip() for item in row[key]]
        self.assertEqual(develop.parse_plan(raw), expected)

    def test_reject_invalid_outcomes_before_dispatch(self):
        for scope in (None, 0, 1):
            for key in ("deliverables", "acceptance"):
                for value in (None, "text", {"a": "b"}, [], ["ok", " \t"], ["ok", 1]):
                    with self.subTest(scope=scope, key=key, value=value):
                        raw = deepcopy(self.plan)
                        row = raw if scope is None else raw["tasks"][scope]
                        row[key] = value
                        with self.assertRaises(ValueError):
                            develop.parse_plan(raw)

    def test_acceptance_change_invalidates_review_digest(self):
        for scope in (None, 0, 1):
            with self.subTest(scope=scope):
                raw = deepcopy(self.plan)
                row = raw if scope is None else raw["tasks"][scope]
                row["acceptance"] = ["first"]
                old = develop.review_digest(develop.parse_plan(deepcopy(raw)), {}, [], [])
                row["acceptance"] = ["second"]
                new = develop.review_digest(develop.parse_plan(raw), {}, [], [])
                self.assertNotEqual(old, new)
