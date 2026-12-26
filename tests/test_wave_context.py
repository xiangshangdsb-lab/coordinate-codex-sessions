"""A rejected last attempt cannot be rescued by another task's review."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import develop
import dsh_work


class ReviewBudget(unittest.TestCase):
    def exercise(self, driver, *, missing, final_rejection):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve()
            root, wave = folder / "source", folder / "run"
            root.mkdir()
            tasks = [dict(id=key, files=[key], goal="Inspect " + key) for key in "abc"]
            for key in "abc":
                (root / key).write_bytes(b"old")
            goal = "Keep the input intact 约束\n" * 500 + "Check the final rule"
            revision = "Preserve the following test evidence " * 40 + "last boundary"
            plan = folder / "plan.json"
            driver.write_json(plan, dict(goal=goal, tasks=tasks))
            calls = []
            approve = '{"approved":true,"reason":"Verified independently"}'

            def turns(prompts, timeout, schema):
                calls.append(set(prompts))
                for text in prompts.values():
                    data = json.loads(text[text.index('{"team_plan":'):])
                    self.assertEqual(data["team_plan"]["goal"], goal)
                if schema == driver.PROPOSAL:
                    if len(calls) > 1:
                        self.assertEqual(data["review_feedback"], revision)
                    return {key: json.dumps(dict(outcome="edit", summary="Edited " + key, edits=[
                        dict(path=key, before="old", after="revised" if len(calls) > 1 else "new")]))
                            for key in prompts}
                answers = dict.fromkeys(prompts, approve)
                if len(calls) == 2:
                    answers["b"] = json.dumps(dict(approved=False, reason=revision))
                if len(calls) == 4:
                    if final_rejection:
                        answers["b"] = '{"approved":false,"reason":"Final rejection"}'
                    if missing:
                        del answers["a"]
                        raise driver.MissingPeerAnswers("No final", answers)
                    answers["a"] = '{"approved":1,"reason":"Not a boolean"}'
                return answers

            args = ["--workspace", str(root), "--run-dir", str(wave)]
            with patch.object(driver, "PeerRPC") as host, redirect_stderr(StringIO()), redirect_stdout(StringIO()):
                rpc = host.return_value.__enter__.return_value
                rpc.profiles, rpc.permissions = {}, {}
                rpc.supports_dispatch_events = False
                rpc.start_root.side_effect = list("abc")
                rpc.resume_root.side_effect = lambda thread, **kwargs: thread
                rpc.run_turns.side_effect = turns
                code = driver.main([*args, "--plan", str(plan)])
                result = driver.load(wave / "result.json")
                expected = [set("abc"), set("abc"), {"a"}, set("abc")]
                if not final_rejection:
                    self.assertEqual(calls, [*expected, {"a"}])
                    self.assertEqual(code, 0, result)
                    self.assertEqual(set(result["evidence"]), set("abc"))
                    self.assertTrue(all(row["approved"] is True for row in result["evidence"].values()))
                    self.assertEqual((root / "a").read_bytes(), b"revised")
                    return
                self.assertEqual(code, 1, result)
                self.assertIn("Final rejection", result["error"])
                self.assertEqual(calls, expected)
                self.assertEqual(set(result["evidence"]), {"a", "b"})
                self.assertFalse(result["evidence"]["a"]["approved"])
                self.assertTrue(result["evidence"]["b"]["approved"])
                self.assertEqual(driver.load(wave / "reviews-2.json"), result["evidence"])
                if driver is develop:
                    checkpoint = (wave / "dispatch.json").read_bytes()
                    self.assertEqual(driver.main([*args, "--resume"]), 1)
                    self.assertEqual(calls, expected)
                    self.assertEqual((wave / "dispatch.json").read_bytes(), checkpoint)
                    self.assertEqual(driver.load(wave / "result.json")["evidence"], result["evidence"])
                self.assertFalse((wave / "transaction.json").exists())
                self.assertEqual([(root / key).read_bytes() for key in "abc"], [b"old"] * 3)

    def test_no_missing_review_retry_after_final_rejection(self):
        for driver in (develop, dsh_work):
            with self.subTest(driver=driver.__name__):
                self.exercise(driver, missing=True, final_rejection=True)

    def test_no_malformed_review_retry_after_final_rejection(self):
        for driver in (develop, dsh_work):
            with self.subTest(driver=driver.__name__):
                self.exercise(driver, missing=False, final_rejection=True)

    def test_last_author_attempt_still_needs_all_reviews_when_viable(self):
        for driver in (develop, dsh_work):
            with self.subTest(driver=driver.__name__):
                self.exercise(driver, missing=True, final_rejection=False)
