"""Offline checks for DSH dispatch costs and worker prompts."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import dsh_bridge
import dsh_work as work


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.plan = work.parse_plan({"goal": "Validate orders at checkout", "tasks": [
            {"id": "cart", "goal": "Replace the cart validator", "files": ["cart.py"],
             "profile": {"difficulty": "routine"}, "read_files": ["rules.md"]},
            {"id": "ui", "goal": "Explain errors to users", "files": ["ui.py"]},
            {"id": "check", "goal": "Verify order boundaries", "files": [], "role": "check"},
        ]})
        self.before = {"cart.py": b"old", "ui.py": b"ok", "rules.md": b"limits"}
        self.tasks = {task["id"]: task for task in self.plan["tasks"]}

    def dispatch(self, turns):
        roots = iter(self.tasks)
        rpc = SimpleNamespace(start_root=lambda **kwargs: next(roots), run_turns=turns)
        with tempfile.TemporaryDirectory() as tmp:
            return work.collaborate(rpc, self.plan, self.before, Path(tmp), time.monotonic() + 10, {})

    def test_each_assignment_appears_once_without_losing_other_goals_or_evidence(self):
        seen = []
        expected = json.loads(json.dumps(self.plan))
        proposal = {"outcome": "edit", "summary": "Updated cart",
                    "edits": [{"path": "cart.py", "before": "old", "after": "new"}]}

        def turns(prompts, timeout, schema):
            replies = {}
            for root, prompt in prompts.items():
                data = json.loads(prompt.split("\n", 1)[1])
                reviewing = schema == work.REVIEW
                key = "review_assignment" if reviewing else ("assignment" if root == "check" else "your_assignment")
                task = data[key]
                label = task["id"]
                seen.append((label, reviewing))
                self.assertEqual(task, self.tasks[label])
                self.assertEqual(data["team_plan"], dict(
                    expected, tasks=[row for row in expected["tasks"] if row["id"] != label]))
                if reviewing:
                    self.assertNotIn("review_read", prompt)
                    self.assertNotEqual(root, label)
                    self.assertEqual(set(data["other_proposals"]), self.tasks.keys() - {label})
                    self.assertEqual(data["proposal"] if label == "cart" else data["other_proposals"]["cart"],
                                     proposal)
                    self.assertEqual(data["baseline_sha256"]["rules.md"], work.sha(b"limits"))
                    answer = {"approved": True, "reason": "Reviewed the entire wave"}
                else:
                    self.assertEqual(root, label)
                    answer = proposal if root == "cart" else {"outcome": "satisfied", "summary": "OK", "edits": []}
                replies[root] = json.dumps(answer)
            return replies

        self.assertEqual(self.dispatch(turns), {"cart.py": b"new"})
        self.assertCountEqual(seen, [(label, reviewing) for label in self.tasks for reviewing in (False, True)])
        self.assertEqual(self.plan, expected)

    def test_empty_feedback_is_omitted_and_corrections_reach_both_roles(self):
        for label, field in (("cart", "review_feedback"), ("check", "feedback")):
            for reason in ("", "Check zero items"):
                prompt = work.author_prompt(self.plan, self.tasks[label], self.before, reason)
                data = json.loads(prompt.split("\n", 1)[1])
                if reason:
                    self.assertEqual(data[field], reason)
                else:
                    self.assertNotIn(field, data)

    def test_review_guidance_tracks_the_proposal_and_role(self):
        for label, outcome in (("cart", "edit"), ("ui", "satisfied"), ("check", "satisfied")):
            candidate = {"proposal": {"outcome": outcome}, "other_proposals": {}}
            prompt = work.review_prompt(self.plan, self.tasks[label], candidate)
            instruction = prompt.split("\n", 1)[0]
            self.assertEqual("test oracle" in instruction, label == "check")
            self.assertEqual("project evidence" in instruction, outcome == "satisfied")
            self.assertEqual("replacement" in instruction, outcome == "edit")
            self.assertIn('read_files: ["relative/path"]', instruction)
            self.assertIn("approved=false", instruction)

    def test_each_phase_hashes_the_common_baseline_once_but_checks_every_verdict(self):
        def turns(prompts, timeout, schema):
            answer = ({"outcome": "satisfied", "summary": "Verified", "edits": []}
                      if schema == work.PROPOSAL else {"approved": True, "reason": "Checked"})
            return dict.fromkeys(prompts, json.dumps(answer))

        roots = iter(self.tasks)
        rpc = SimpleNamespace(start_root=lambda **kwargs: next(roots), run_turns=turns)
        result = {}
        baseline = {path: work.sha(data) for path, data in self.before.items()}
        with tempfile.TemporaryDirectory() as tmp, patch.object(work, "fingerprint", wraps=work.fingerprint) as digest:
            directory = Path(tmp)
            work.collaborate(rpc, self.plan, self.before, directory, time.monotonic() + 10, result)
            journal = {"baseline": baseline, "changes": [], "approvals": result["evidence"],
                       "review_workers": {row["task"]: row for row in result["workers"]},
                       "review_read_files": result["review_read_files"], "review_receipts": True}
            work.check_approvals(directory, journal)
            self.assertEqual(sum(call.args[0] == baseline for call in digest.call_args_list), 2)
            journal["approvals"]["check"]["baseline_sha256"] = "different"
            with self.assertRaisesRegex(ValueError, "baseline"):
                work.check_approvals(directory, journal)

    def test_misplaced_budget_settings_are_not_silently_ignored(self):
        for scope in ("plan", "task"):
            for key, value in (("model", "custom"), ("effort", "low"), ("difficulty", "routine"),
                               ("reasoning_effort", "low"), ("model_reasoning_effort", "low")):
                with self.subTest(scope=scope, key=key), self.assertRaisesRegex(ValueError, "profile"):
                    data = json.loads(json.dumps(self.plan))
                    target = data if scope == "plan" else data["tasks"][0]
                    target[key] = value
                    work.parse_plan(data)

    def test_bridge_checks_budget_before_starting_edit_or_research(self):
        with tempfile.TemporaryDirectory() as tmp, patch("auto.main") as research, patch("dsh_work.main") as edit:
            for mode in ("edit", "research"):
                with self.subTest(mode=mode), self.assertRaisesRegex(ValueError, "profile.effort"):
                    dsh_bridge.start(Path(tmp), Path(tmp), dict(self.plan, mode=mode, effort="low"))
            edit.assert_not_called()
            research.assert_not_called()

    def test_empty_cli_overrides_fail_before_starting_codex(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = root / "plan.json"
            plan.write_text(json.dumps(self.plan), encoding="utf-8")
            for key in ("model", "effort"):
                with self.subTest(key=key), patch.object(work, "PeerRPC", side_effect=AssertionError), \
                        redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()):
                    code = work.main(["--workspace", str(root), "--run-dir", str(root / key),
                                      "--plan", str(plan), "--" + key, ""])
                    self.assertNotEqual(code, 0)
                    self.assertIn(key, json.loads(output.getvalue())["error"])

    def test_only_affected_workers_retry_with_an_actionable_reason(self):
        calls = []

        def turns(prompts, timeout, schema):
            calls.append(set(prompts))
            if schema == work.PROPOSAL:
                replies = dict.fromkeys(prompts, '{"outcome":"satisfied","summary":"Confirmed","edits":[]}')
                if len(calls) == 1:
                    del replies["cart"]
                    raise work.MissingPeerAnswers("no final response", replies)
                data = json.loads(prompts["cart"].split("\n", 1)[1])
                self.assertIn("final response", data["review_feedback"])
                return replies
            verdicts = dict.fromkeys(prompts, '{"approved":true,"reason":"Verified"}')
            if len(calls) == 3:
                verdicts["ui"] = '{"approved":true}'
            else:
                data = json.loads(prompts["ui"].split("\n", 1)[1])
                self.assertIn("Invalid review decision", data["review_feedback"])
                self.assertEqual(data["review_assignment"]["id"], "cart")
            return verdicts

        self.assertEqual(self.dispatch(turns), {})
        self.assertEqual(calls, [set(self.tasks), {"cart"}, set(self.tasks), {"ui"}])


if __name__ == "__main__":
    unittest.main()
