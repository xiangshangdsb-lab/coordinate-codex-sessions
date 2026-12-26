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
        self.assertEqual(develop.load(self.run / "dispatch.json")["data"]["context"]["prompt_version"], 3)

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
