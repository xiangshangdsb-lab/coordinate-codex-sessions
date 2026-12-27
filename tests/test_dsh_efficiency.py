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

    def test_explicit_blocker_is_not_asked_again_without_new_information(self):
        calls = []
        def turns(prompts, timeout, schema):
            self.assertEqual(schema, work.PROPOSAL)
            calls.append(set(prompts))
            return {name: json.dumps({"outcome": "blocked" if name == "cart" else "satisfied",
                                      "summary": "Missing order contract", "edits": []}) for name in prompts}
        with self.assertRaisesRegex(ValueError, "Missing order contract"):
            self.dispatch(turns)
        self.assertEqual(calls, [set(self.tasks)])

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
                    expected_inputs = {
                        "cart": {"cart.py": work.sha(b"old"), "rules.md": work.sha(b"limits")},
                        "ui": {"ui.py": work.sha(b"ok")},
                        "check": {path: work.sha(value) for path, value in self.before.items()},
                    }
                    self.assertEqual(data["baseline_sha256"], expected_inputs[label])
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
            candidate = {"proposal": {"outcome": outcome}, "other_proposals": {},
                         "baseline_sha256": {path: work.sha(value) for path, value in self.before.items()}}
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

    def test_reordered_rejected_proposal_avoids_another_full_review(self):
        calls = []

        def turns(prompts, timeout, schema):
            calls.append(set(prompts))
            if schema == work.PROPOSAL:
                answer = {"summary": "Existing behavior verified", "edits": [], "outcome": "satisfied"}
                return dict.fromkeys(prompts, json.dumps(answer, sort_keys=len(calls) > 1))
            replies = dict.fromkeys(prompts, '{"approved":true,"reason":"Verified"}')
            replies["ui"] = '{"approved":false,"reason":"Missing boundary evidence"}'
            return replies

        with self.assertRaisesRegex(ValueError, "Missing boundary evidence"):
            self.dispatch(turns)
        self.assertEqual(calls, [set(self.tasks), set(self.tasks), {"cart"}])

    def test_changed_evidence_without_new_edits_reopens_full_review(self):
        calls = []

        def turns(prompts, timeout, schema):
            calls.append(set(prompts))
            if schema == work.PROPOSAL:
                summary = "Validated zero and negative quantities" if len(calls) > 1 else "Checked cart"
                return dict.fromkeys(prompts, json.dumps(dict(outcome="satisfied", summary=summary, edits=[])))
            replies = dict.fromkeys(prompts, '{"approved":true,"reason":"Verified"}')
            if len(calls) == 2:
                replies["ui"] = '{"approved":false,"reason":"Check boundary quantities"}'
            return replies

        self.assertEqual(self.dispatch(turns), {})
        self.assertEqual(calls, [set(self.tasks), set(self.tasks), {"cart"}, set(self.tasks)])

    def test_shared_inputs_are_hashed_once_and_new_dependencies_join_the_next_review(self):
        for task in self.plan["tasks"]:
            task["read_files"] = ["rules.md"]
        shared = self.before["rules.md"]
        extra = b"additional policy"
        calls, reviews = [], []

        def turns(prompts, timeout, schema):
            calls.append(set(prompts))
            payloads = {key: json.loads(value.split("\n", 1)[1]) for key, value in prompts.items()}
            if schema == work.PROPOSAL:
                for body in payloads.values():
                    self.assertEqual(body["baseline_sha256"]["rules.md"], expected["rules.md"])
                # Revised evidence with unchanged edits must still be independently reviewed.
                text = "Boundaries checked" if reviews else "Existing behavior verified"
                return dict.fromkeys(prompts, json.dumps(dict(outcome="satisfied", summary=text, edits=[])))
            reviews.append(payloads)
            replies = dict.fromkeys(prompts, '{"approved":true,"reason":"Verified"}')
            if len(reviews) == 1:
                replies["ui"] = '{"approved":false,"reason":"Missing boundary evidence"}'
                replies["check"] = json.dumps(dict(approved=False, reason='read_files: ["extra.md"]'))
            return replies

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            directory = root / "wave"
            plan = root / "plan.json"
            work.write_json(plan, self.plan)
            for path, data in self.before.items():
                (root / path).write_bytes(data)
            (root / "extra.md").write_bytes(extra)
            expected = {path: work.sha(data) for path, data in self.before.items()}
            with patch.object(work, "PeerRPC") as transport, patch.object(work, "sha", wraps=work.sha) as digest, \
                    redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()):
                rpc = transport.return_value.__enter__.return_value
                rpc.profiles = {}
                rpc.start_root.side_effect = list(self.tasks)
                rpc.run_turns.side_effect = turns
                code = work.main(["--workspace", str(root), "--run-dir", str(directory), "--plan", str(plan)])
                self.assertEqual(code, 0, output.getvalue())
            self.assertEqual(calls, [set(self.tasks), set(self.tasks), {"cart"}, set(self.tasks)])
            self.assertEqual(reviews[0]["ui"]["baseline_sha256"],
                             {path: expected[path] for path in ("cart.py", "rules.md")})
            expected["extra.md"] = work.sha(extra)
            self.assertEqual(work.load(directory / "transaction.json")["baseline"], expected)
            self.assertEqual(reviews[1]["ui"]["baseline_sha256"],
                             {path: expected[path] for path in ("cart.py", "rules.md")})
            self.assertEqual(reviews[1]["check"]["baseline_sha256"],
                             {path: expected[path] for path in ("ui.py", "rules.md", "extra.md")})
            self.assertEqual(reviews[1]["cart"]["baseline_sha256"], expected)
            self.assertNotEqual(reviews[0]["ui"]["combination_sha256"], reviews[1]["ui"]["combination_sha256"])
            self.assertEqual([sum(call.args[0] == data for call in digest.call_args_list)
                              for data in (shared, extra)], [1, 1])

    def test_misplaced_budget_settings_are_not_silently_ignored(self):
        for scope in ("plan", "task"):
            for key, value in (("model", "custom"), ("effort", "low"), ("difficulty", "routine"),
                               ("reasoning_effort", "low"), ("model_reasoning_effort", "low")):
                with self.subTest(scope=scope, key=key), self.assertRaisesRegex(ValueError, "profile"):
                    data = json.loads(json.dumps(self.plan))
                    target = data if scope == "plan" else data["tasks"][0]
                    target[key] = value
                    work.parse_plan(data)

    def test_scoped_reviews_still_reject_drift_in_another_assignments_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            directory = root / "wave"
            plan_path = root / "plan.json"
            work.write_json(plan_path, self.plan)
            for path, data in self.before.items():
                (root / path).write_bytes(data)

            def turns(prompts, timeout, schema):
                if schema == work.PROPOSAL:
                    replies = dict.fromkeys(prompts, json.dumps(
                        dict(outcome="satisfied", summary="Checked existing behavior", edits=[])))
                    replies["cart"] = json.dumps(dict(outcome="edit", summary="Updated cart", edits=[
                        dict(path="cart.py", before="old", after="new")]))
                    return replies
                ui_review = json.loads(prompts["check"].split("\n", 1)[1])
                self.assertEqual(ui_review["review_assignment"]["id"], "ui")
                self.assertEqual(ui_review["baseline_sha256"], {"ui.py": work.sha(b"ok")})
                # The cart's dependency is omitted from this review's prompt,
                # but its change must invalidate the complete wave before writing.
                (root / "rules.md").write_bytes(b"new user policy")
                return dict.fromkeys(prompts, '{"approved":true,"reason":"Verified"}')

            with patch.object(work, "PeerRPC") as transport, \
                    redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()):
                rpc = transport.return_value.__enter__.return_value
                rpc.profiles = {}
                rpc.start_root.side_effect = list(self.tasks)
                rpc.run_turns.side_effect = turns
                code = work.main(["--workspace", str(root), "--run-dir", str(directory),
                                  "--plan", str(plan_path)])
            self.assertEqual(code, 1, output.getvalue())
            self.assertIn("rules.md", json.loads(output.getvalue())["error"])
            self.assertEqual((root / "cart.py").read_bytes(), b"old")
            self.assertEqual((root / "ui.py").read_bytes(), b"ok")
            self.assertEqual((root / "rules.md").read_bytes(), b"new user policy")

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
