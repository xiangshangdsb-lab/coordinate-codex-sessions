"""Malformed JSON profiles report an actionable validation error."""

from copy import deepcopy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import auto
import dsh_work
from worker_models import PRESETS, V1_PRESETS, resolve


class ProfileValidation(unittest.TestCase):
    def test_non_text_difficulty_is_a_validation_error_for_both_editions(self):
        for presets in (PRESETS, V1_PRESETS):
            for difficulty in ([], {}, ["routine"], {"value": "routine"}, None, False, 1):
                for scope in ("group", "worker"):
                    with self.subTest(presets=tuple(presets), difficulty=difficulty, scope=scope):
                        profile = {"difficulty": difficulty}
                        group, worker = (profile, None) if scope == "group" else ({}, profile)
                        with self.assertRaisesRegex(ValueError, "difficulty"):
                            resolve(group, worker, presets=presets)

    def test_plan_validation_identifies_malformed_difficulty(self):
        base = {"goal": "Fix the example", "tasks": [
            {"id": "a", "goal": "First part", "files": ["a.txt"]},
            {"id": "b", "goal": "Second part", "files": ["b.txt"]},
        ]}
        for difficulty in ([], {}):
            for scope in ("plan", "task", "research_peer"):
                with self.subTest(difficulty=difficulty, scope=scope):
                    profile = {"difficulty": difficulty}
                    with self.assertRaisesRegex(ValueError, "difficulty"):
                        if scope == "research_peer":
                            auto.normalize({"goal": "Inspect", "acceptance": "Evidence",
                                            "peers": [{"alias": "a", "profile": profile}, {"alias": "b"}],
                                            "routes": [{"id": "r", "question": "What changed?",
                                                        "deliverable": "Facts", "acceptance": "Sources"}]},
                                           Path.cwd())
                        else:
                            plan = deepcopy(base)
                            target = plan if scope == "plan" else plan["tasks"][0]
                            target["profile"] = profile
                            dsh_work.parse_plan(plan)


if __name__ == "__main__":
    unittest.main()
