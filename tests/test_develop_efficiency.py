"""Exercise the V1 prompts, review decisions and read-only status at the CLI boundary."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import develop


class DevelopmentEfficiency(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / "project"
        self.root.mkdir()
        self.run = self.base / "wave"
        self.args = ["--workspace", str(self.root), "--run-dir", str(self.run)]
        self.tasks = [
            {"id": key, "goal": "Update " + key, "files": [key + ".txt"]}
            for key in "abc"
        ]
        self.tasks[0]["read_files"] = ["b.txt", "policy.txt"]
        self.proposals = {}
        for key in "abc":
            path = key + ".txt"
            (self.root / path).write_text("old-" + key, encoding="utf-8")
            self.proposals[key] = json.dumps({"outcome": "edit", "summary": "Updated " + key,
                "edits": [{"path": path, "before": "old-" + key, "after": "new-" + key}]})
        self.verdicts = dict.fromkeys("abc", json.dumps({"approved": True, "reason": "Checked"}))
        gate = patch.object(develop.host_probe, "require_transport")
        gate.start()
        self.addCleanup(gate.stop)
        transport = patch.object(develop, "PeerRPC")
        self.rpc = transport.start().return_value.__enter__.return_value
        self.addCleanup(transport.stop)
        self.rpc.profiles = {}
        self.rpc.start_root.side_effect = list("abc")
        self.rpc.resume_root.side_effect = lambda root, profile: root

    def invoke(self, *action, expected=0):
        plan = {"goal": "Update the rules", "tasks": self.tasks}
        with patch.object(sys, "stdin", io.StringIO(json.dumps(plan))), redirect_stdout(io.StringIO()) as output:
            code = develop.main([*self.args, *action])
        self.assertEqual(code, expected, output.getvalue())
        return json.loads(output.getvalue())

    def test_review_hashes_cover_assigned_paths_and_inputs_but_approval_still_binds_the_wave(self):
        self.rpc.run_turns.side_effect = [self.proposals, self.verdicts]
        result = self.invoke("--plan", "-")
        prompts = self.rpc.run_turns.call_args_list[1].args[0]
        review = json.loads(prompts["b"][prompts["b"].index('{"team_plan":'):])
        self.assertEqual(review["review_assignment"]["id"], "a")
        hashes = review["snapshot"]
        self.assertEqual(set(hashes["baseline_sha256"]), {"a.txt", "b.txt", "policy.txt"})
        self.assertIsNone(hashes["baseline_sha256"]["policy.txt"])
        self.assertEqual(set(hashes["changed_sha256"]), {"a.txt", "b.txt"})
        self.assertEqual(review["neighbors"]["c"], json.loads(self.proposals["c"]))
        journal = develop.load(self.run / "transaction.json")
        self.assertEqual(set(journal["baseline"]), {"a.txt", "b.txt", "c.txt", "policy.txt"})
        self.assertEqual(journal["candidate_sha256"], hashes["candidate_sha256"])
        self.assertEqual({row["candidate_sha256"] for row in result["evidence"].values()},
                         {journal["candidate_sha256"]})
        self.assertEqual(develop.load(self.run / "dispatch.json")["data"]["context"]["prompt_version"], 5)

    def test_unchanged_rejection_cannot_be_approved_by_replaying_the_same_wave(self):
        # b reviews a. The revised proposal only changes JSON key order.
        rejected = dict(self.verdicts, b=json.dumps({"approved": False, "reason": "Missing boundary test"}))
        retry = json.dumps(json.loads(self.proposals["a"]), sort_keys=True)
        self.rpc.run_turns.side_effect = [self.proposals, rejected, {"a": retry}, self.verdicts]
        result = self.invoke("--plan", "-", expected=1)
        self.assertIn("Missing boundary test", result["error"])
        self.assertEqual(self.rpc.run_turns.call_count, 3)
        self.assertFalse((self.run / "transaction.json").exists())
        self.assertEqual((self.root / "a.txt").read_bytes(), b"old-a")
        # Recovery cannot turn the exact same rejection into a new request.
        self.invoke("--resume", expected=1)
        self.assertEqual(self.rpc.run_turns.call_count, 3)

    def test_compact_status_is_read_only_and_preserves_pending_decisions(self):
        from peer_interaction import publish_request
        self.rpc.run_turns.side_effect = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.invoke("--plan", "-")
        publish_request(self.run / "interactions", {"method": "item/tool/requestUserInput",
                        "params": {"questions": [{"id": "pick", "question": "Which branch?"}]}})
        develop.write_json(self.run / "native-agents.json", {"agents": {
            "p": {"status": "pending"}, "f": {"status": "failed"}, "c": {"status": "completed"}}})
        originals = {p: p.read_bytes() for p in self.run.rglob("*") if p.is_file()}
        full = self.invoke("--status")
        compact = self.invoke("--status", "--compact")
        self.assertEqual(compact["status"], "working")
        self.assertEqual(compact["tasks"], ["a", "b", "c"])
        self.assertNotIn("workers", compact)
        self.assertEqual(compact["pending_agents"], ["p"])
        self.assertEqual(compact["agent_counts"], {"pending": 1, "failed": 1, "completed": 1})
        self.assertTrue(full["requests"])
        self.assertEqual(compact["requests"], full["requests"])
        self.assertEqual(self.rpc.run_turns.call_count, 1)
        self.assertEqual(originals, {p: p.read_bytes() for p in self.run.rglob("*") if p.is_file()})

    def test_compact_status_preserves_failures_and_full_receipt_is_still_available(self):
        self.rpc.run_turns.side_effect = [self.proposals, self.verdicts]
        result = self.invoke("--plan", "-")
        compact = self.invoke("--status", "--compact")
        self.assertEqual(compact["status"], "applied")
        self.assertEqual(compact["changed_count"], 3)
        self.assertEqual(compact["approved_count"], 3)
        self.assertEqual(compact["verification"], result["verification"])
        self.assertLess(len(json.dumps(compact)), len(json.dumps(result)) / 3)
        self.assertEqual(result, self.invoke("--status"))
        # Even an invalid receipt must produce a machine-readable failure.
        develop.write_json(self.run / "result.json", [])
        for flags in ([], ["--compact"]):
            self.assertEqual(self.invoke("--status", *flags, expected=1)["status"], "failed")

    def test_live_batch_names_the_task_under_review_without_exposing_replies(self):
        self.rpc.supports_dispatch_events = True
        def reply(prompts, timeout, schema):
            review = schema is develop.REVIEW
            replies = self.verdicts if review else self.proposals
            self.rpc.dispatch_event("b", "verified", replies["b"])
            brief = self.invoke("--status", "--compact")
            self.assertEqual(brief["dispatch"], {
                "stage": "review" if review else "author", "received": 1, "total": 3,
                "waiting_for": ["b", "c"] if review else ["a", "c"]})
            self.assertNotIn("approved_count", brief)
            self.assertNotIn("Checked", json.dumps(brief))
            return replies
        self.rpc.run_turns.side_effect = reply
        self.invoke("--plan", "-")
        self.assertNotIn("dispatch", self.invoke("--status", "--compact"))

    def test_wait_returns_on_input_without_starting_or_responding_to_a_turn(self):
        from peer_interaction import publish_request
        self.rpc.run_turns.side_effect = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.invoke("--plan", "-")
        def ask(seconds):
            publish_request(self.run / "interactions", {"method": "item/tool/requestUserInput",
                            "params": {"questions": [{"id": "pick", "question": "Which branch?"}]}})
        with patch.object(develop.time, "sleep", side_effect=ask) as pause:
            brief = self.invoke("--status", "--compact", "--wait", "30")
            self.assertEqual(brief["requests"], self.invoke("--status", "--wait", "30")["requests"])
            pause.assert_called_once()
        self.assertEqual(len(brief["requests"]), 1)
        self.assertEqual(self.rpc.run_turns.call_count, 1)

    def test_wait_stops_at_deadline_or_when_final_receipt_appears(self):
        self.rpc.run_turns.side_effect = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.invoke("--plan", "-")
        with patch.object(develop.time, "monotonic", side_effect=[0, 0, 1]), \
                patch.object(develop.time, "sleep") as pause:
            self.assertEqual(self.invoke("--status", "--wait", "1")["status"], "working")
            pause.assert_called_once()
        final = dict(status="failed", workspace=str(self.root), error="interrupted")
        def finish(seconds):
            develop.write_json(self.run / "result.json", final)
        with patch.object(develop.time, "sleep", side_effect=finish) as pause:
            self.assertEqual(self.invoke("--status", "--wait", "30", expected=1), final)
            self.assertEqual(self.invoke("--status", "--wait", "30", expected=1), final)
            pause.assert_called_once()

    def test_invalid_wait_never_starts_a_wave_or_waits_across_workspaces(self):
        for args in (["--plan", "-", "--wait", "1"], ["--status", "--wait", "301"],
                     ["--status", "--wait", "-1"]):
            self.assertIn("--wait", self.invoke(*args, expected=1)["error"])
        self.assertFalse(self.run.exists())
        self.run.mkdir()
        develop.write_json(self.run / "progress.json", {"status": "working", "workspace": "elsewhere"})
        with patch.object(develop.time, "sleep") as pause:
            self.assertIn("workspace", self.invoke("--status", "--wait", "30", expected=1)["error"])
            pause.assert_not_called()

    def test_verified_answers_do_not_rewrite_unchanged_checkpoint_at_batch_end(self):
        import develop_checkpoint
        checkpoint = develop_checkpoint.Checkpoint(self.base, {})
        self.rpc.supports_dispatch_events = True
        def verified(prompts, timeout, schema):
            for key in prompts:
                self.rpc.dispatch_event(key, "verified", self.proposals[key])
            return self.proposals
        self.rpc.run_turns.side_effect = verified
        with patch.object(checkpoint, "_save", wraps=checkpoint._save) as save:
            self.assertEqual(checkpoint.run(self.rpc, dict.fromkeys("abc", "task"), 30,
                                           develop.PROPOSAL), self.proposals)
            self.assertEqual(save.call_count, 4)  # Register batch, then persist each verified reply.
        data = develop.load(self.base / "dispatch.json")["data"]
        self.assertEqual(data["batches"][0]["answers"], self.proposals)

    def test_wait_can_start_before_the_first_progress_receipt(self):
        self.run.mkdir()
        receipt = dict(status="working", workspace=str(self.root))
        def started(seconds):
            develop.write_json(self.run / "progress.json", receipt)
        with patch.object(develop.time, "monotonic", side_effect=[0, 0, 1]), \
                patch.object(develop.time, "sleep", side_effect=started) as pause:
            self.assertEqual(self.invoke("--status", "--wait", "1")["status"], "working")
            pause.assert_called_once()

    def test_optional_progress_never_hides_pending_input_or_guesses_legacy_roles(self):
        import develop_checkpoint
        from peer_interaction import publish_request
        self.rpc.run_turns.side_effect = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.invoke("--plan", "-")
        publish_request(self.run / "interactions", {"method": "item/tool/requestUserInput",
                        "params": {"questions": [{"id": "pick", "question": "Which branch?"}]}})
        path = self.run / "dispatch.json"
        record = develop.load(path)
        record["data"]["batches"][0].pop("stage")
        develop.write_json(path, record)
        status = self.invoke("--status", "--compact")
        self.assertIn("dispatch_error", status)
        self.assertEqual(len(status["requests"]), 1)
        record["sha256"] = develop_checkpoint._digest(record["data"])
        develop.write_json(path, record)
        legacy = self.invoke("--status", "--compact")
        self.assertNotIn("dispatch", legacy)
        self.assertNotIn("dispatch_error", legacy)
        self.assertEqual(status["requests"], legacy["requests"])

    def test_explicit_blocker_preserves_siblings_and_does_not_redispatch(self):
        answer = json.dumps({"outcome": "blocked", "summary": "Need a signed rule", "edits": []})
        first = dict(self.proposals, a=answer)
        self.rpc.run_turns.side_effect = [first, {"a": answer}]
        for action in (("--plan", "-"), ("--resume",)):
            result = self.invoke(*action, expected=1)
            self.assertIn("Need a signed rule", result["error"])
            self.assertEqual(self.rpc.run_turns.call_count, 1)
            self.assertEqual(set(develop.load(self.run / "proposals-1.json")), {"b", "c"})
            self.assertFalse((self.run / "transaction.json").exists())
            self.assertEqual((self.root / "b.txt").read_bytes(), b"old-b")

    def test_preexisting_correction_after_blocked_answer_still_replays(self):
        answer = json.dumps({"outcome": "blocked", "summary": "Missing test case", "edits": []})
        first = dict(self.proposals, a=answer)
        self.rpc.run_turns.side_effect = [first, {"a": self.proposals["a"]}, KeyboardInterrupt()]
        # Generate the old, already signed correction, then run genuine resume.
        with patch.object(develop.Checkpoint, "has_recorded_batch", property(lambda _: True)):
            with self.assertRaises(KeyboardInterrupt):
                self.invoke("--plan", "-")
        self.rpc.run_turns.side_effect = AssertionError("Already sent")
        self.rpc.find_turn.side_effect = lambda root, *a, **kw: {
            "turn_id": "review-" + root, "status": "completed", "output": self.verdicts[root]}
        self.assertEqual(self.invoke("--resume")["status"], "applied")
        self.assertEqual(self.rpc.run_turns.call_count, 3)
        self.assertEqual(self.rpc.find_turn.call_count, 3)
        self.assertEqual((self.root / "a.txt").read_bytes(), b"new-a")

    def test_first_turn_skips_empty_feedback_and_revisions_preserve_it(self):
        rejected = dict(self.verdicts, b=json.dumps({"approved": False, "reason": "Cover empty input"}))
        revision = json.loads(self.proposals["a"])
        revision["summary"] = "Covered empty input"
        self.rpc.run_turns.side_effect = [self.proposals, rejected, {"a": json.dumps(revision)}, self.verdicts]
        self.invoke("--plan", "-")
        initial, _, retry, _ = self.rpc.run_turns.call_args_list
        def brief(call):
            prompt = call.args[0]["a"]
            return json.loads(prompt[prompt.index('{"team_plan":'):])
        first = brief(initial)
        self.assertNotIn("review_feedback", first)
        self.assertNotIn("profile", first["team_plan"])
        self.assertEqual(brief(retry), dict(first, review_feedback="Cover empty input"))
        self.assertEqual(set(retry.args[0]), {"a"})

    def test_malformed_review_gets_targeted_guidance_without_changing_candidate(self):
        malformed = dict(self.verdicts, b='{"approved": "yes", "reason": "Checked"}')
        self.rpc.run_turns.side_effect = [self.proposals, malformed, {"b": self.verdicts["b"]}]
        self.invoke("--plan", "-")
        _, first, correction = self.rpc.run_turns.call_args_list
        self.assertEqual(set(correction.args[0]), {"b"})
        before = first.args[0]["b"]
        after = correction.args[0]["b"]
        self.assertIn("JSON boolean", after)
        self.assertNotIn("JSON boolean", before)
        self.assertEqual(after[after.index('{"team_plan":'):], before[before.index('{"team_plan":'):])

    def test_shared_file_hash_is_computed_once_per_frozen_baseline(self):
        for task in self.tasks:
            task["read_files"] = ["policy.txt"]
        policy = b"policy shared by all three tasks"
        (self.root / "policy.txt").write_bytes(policy)
        self.rpc.run_turns.side_effect = [self.proposals, self.verdicts]
        with patch.object(develop, "sha", wraps=develop.sha) as digest:
            self.invoke("--plan", "-")
        self.assertEqual(sum(args.args[0] == policy for args in digest.call_args_list), 1)
        self.assertEqual(develop.load(self.run / "transaction.json")["baseline"]["policy.txt"],
                         develop.sha(policy))
        for prompt in self.rpc.run_turns.call_args_list[1].args[0].values():
            self.assertIn(develop.sha(policy), prompt)
