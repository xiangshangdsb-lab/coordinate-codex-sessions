"""Recovered live turns use the invocation budget without duplicate dispatches."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_research_reliability import Host, review, route, work
import auto
import auto_run


class LiveResume(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)
        self.plan = auto.normalize({"goal": "Verify", "acceptance": "Independent evidence",
                                    "routes": [route("only")]}, self.path)

        def answer(data):
            context = data["context"]
            return review(context) if "submission" in context else work(context, findings="Original evidence")

        self.answer = answer

        class InterruptedHost(Host):
            def run_turns(self, prompts, **options):
                super().run_turns(prompts, **options)
                raise KeyboardInterrupt

        prior = InterruptedHost(answer)
        with self.assertRaises(KeyboardInterrupt):
            auto_run.run(self.plan, self.path, prior, timeout_seconds=60)
        self.saved_turns = prior.turns
        self.now = 100.0

    def resume(self, state, *, timeout=60):
        observed = []
        case = self

        class RecoveringHost(Host):
            def find_turn(self, root, marker, **options):
                if (root, marker) in case.saved_turns:
                    observed.append((case.now, options["timeout"]))
                    current = state(case.now - 100)
                    if current is not None:
                        return current
                return super().find_turn(root, marker, **options)

        host = RecoveringHost(self.answer)
        host.turns.update(self.saved_turns)

        def advance(seconds):
            self.now += seconds

        with patch.object(auto_run.time, "monotonic", side_effect=lambda: self.now), \
                patch.object(auto_run.time, "sleep", side_effect=advance):
            result = auto_run.run(self.plan, self.path, host, timeout_seconds=timeout)
        return result, host.prompts, observed

    def test_live_turn_completes_after_unknown_grace_without_repeating_work(self):
        result, prompts, observed = self.resume(
            lambda elapsed: {"status": "inProgress", "live": True} if elapsed < 25 else None)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["routes"][0]["result"], "Original evidence")
        self.assertEqual(len(prompts), 1)
        self.assertIn("submission", prompts[0]["context"])
        self.assertEqual(len(result["discussion"]), 1)
        self.assertEqual(observed[-1][0], 125)

    def test_confirmed_live_turn_cannot_run_past_the_invocation_deadline(self):
        result, prompts, observed = self.resume(
            lambda elapsed: {"status": "inProgress", "live": True}, timeout=30)
        self.assertEqual(result["status"], "timeout")
        self.assertEqual(prompts, [])
        self.assertEqual(self.now, 130)
        self.assertTrue(all(timeout <= 130 - now for now, timeout in observed))
        self.assertEqual(result["routes"][0]["state"], "active")
        self.assertEqual(result["discussion"], [])

    def test_lost_liveness_after_a_live_turn_keeps_the_unknown_state_guard(self):
        result, prompts, observed = self.resume(
            lambda elapsed: {"status": "inProgress", **({"live": True} if elapsed < 10 else {})})
        self.assertEqual(result["status"], "transport_error")
        self.assertIn("still marked running", result["message"])
        self.assertEqual(prompts, [])
        self.assertEqual(self.now, 130)
        self.assertEqual(observed[-1][0], 129)

    def test_confirmed_inactive_turn_uses_one_correction_without_waiting(self):
        result, prompts, observed = self.resume(
            lambda elapsed: {"status": "inProgress", "live": False})
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(prompts), 2)
        self.assertNotIn("submission", prompts[0]["context"])
        self.assertIn("previous host stopped", prompts[0]["context"]["previous_error"])
        self.assertIn("submission", prompts[1]["context"])
        self.assertEqual(len(result["discussion"]), 1)
        self.assertEqual([now for now, _ in observed], [100])
        self.assertEqual(self.now, 100)


if __name__ == "__main__":
    unittest.main()
