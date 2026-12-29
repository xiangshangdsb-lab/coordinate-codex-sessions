"""Offline grouped assignments must survive a restart without losing either contract."""
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import develop
from develop_checkpoint import _digest


class PlannedReplay(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        self.root, self.folder, self.input = base / "work", base / "run", base / "plan.json"
        self.root.mkdir()
        self.folder.mkdir()
        (self.root / "rules").write_bytes(b"keep order")
        tasks = [dict(id=k, files=[k], goal="shared" if k in "ab" else k, acceptance=["keep " + k],
                      read_files=["rules"], depends_on=[]) for k in "abcd"]
        self.parts = [{field: t[field] for field in ("id", "files", "acceptance")} for t in tasks[:2]]
        develop.write_json(self.input, dict(goal="Generate four outputs", tasks=tasks))
        transport = patch.object(develop, "PeerRPC")
        self.client = transport.start()
        self.addCleanup(transport.stop)
        self.rpc = self.client.return_value.__enter__.return_value
        self.rpc.profiles = self.rpc.permissions = {}
        self.rpc.supports_dispatch_events = True
        self.rpc.dispatch_event = None
        self.rpc.start_root.side_effect = list("acdb")
        self.rpc.resume_root.side_effect = lambda root, profile: root
        self.rpc.find_turn.side_effect = AssertionError("verified reply looked up")
        self.rpc.run_turns.side_effect = self.send
        self.writes, self.reviews = [], []

    def send(self, prompts, timeout, schema):
        reviewing = schema is develop.REVIEW
        replies = {}
        for root, prompt in prompts.items():
            data = json.loads(prompt.splitlines()[-1])
            task = data["review_assignment" if reviewing else "your_assignment"]
            key = task["id"]
            self.assertEqual(key != root, reviewing)
            if key == "a":
                self.assertEqual(task.get("parts"), self.parts)
                self.assertEqual(task["read_files"], ["rules"])
                self.assertEqual(task["goal"], "shared")
            evidence = "[a] checked a\n[b] checked b" if key == "a" else "checked " + key
            if reviewing:
                self.reviews.append(key)
                self.assertEqual(data["proposal"]["summary"], evidence)
                reply = dict(approved=True, reason=evidence)
            else:
                self.writes.append(key)
                edits = [dict(path=k, before="", after="done " + k) for k in task["files"]]
                reply = dict(outcome="edit", summary=evidence, edits=edits)
            self.rpc.dispatch_event(root, "sending", None)
            self.rpc.dispatch_event(root, "started", "review" if reviewing else "author")
            replies[root] = json.dumps(reply)
            self.rpc.dispatch_event(root, "verified", replies[root])
            if reviewing and len(self.reviews) == 1:
                raise KeyboardInterrupt
        return replies

    def invoke(self, resume):
        result = dict(run_dir=str(self.folder))
        args = SimpleNamespace(plan=self.input, resume=resume, auto_plan=not resume, timeout=60, codex="unused")
        develop.run(args, self.root, self.folder, result)
        return result

    def pause(self):
        # Capture the signed v1.6.34 format. Resume on the current, unpatched reader.
        with patch.object(develop, "wave_version", return_value=7), self.assertRaises(KeyboardInterrupt):
            self.invoke(False)
        self.assertEqual(develop.load_context(self.folder)["prompt_version"], 7)
        self.input.unlink()
        self.assertEqual(self.writes, list("acd"))
        self.assertEqual(self.reviews, ["a"])
        self.assertEqual(self.rpc.start_root.call_count, 3)
        self.assertEqual({p.name for p in self.root.iterdir()}, {"rules"})

    def test_resume_uses_saved_group_and_sends_only_outstanding_reviews(self):
        self.pause()
        result = self.invoke(True)
        self.assertEqual(result["status"], "applied")
        self.assertEqual(self.rpc.start_root.call_count, 3)
        self.assertEqual([call.args[0] for call in self.rpc.resume_root.call_args_list], list("acd"))
        self.assertEqual(self.writes, list("acd"))
        self.assertCountEqual(self.reviews, list("acd"))
        evidence = result["evidence"]["a"]
        self.assertEqual(evidence["parts"], ["a", "b"])
        for field in ("summary", "review"):
            self.assertEqual(evidence[field], "[a] checked a\n[b] checked b")
        self.assertEqual((self.root / "rules").read_bytes(), b"keep order")
        for key in "abcd":
            self.assertEqual((self.root / key).read_bytes(), ("done " + key).encode())

    def test_rewritten_part_cannot_reuse_verified_prompt_even_with_updated_envelope(self):
        self.pause()
        plan = develop.load(self.folder / "plan.json")
        plan["tasks"][0]["parts"][1]["acceptance"] = ["changed"]
        develop.write_json(self.folder / "plan.json", plan)
        with self.assertRaises(ValueError):
            self.invoke(True)
        self.rpc.resume_root.assert_not_called()
        envelope = develop.load(self.folder / "dispatch.json")
        envelope["data"]["context"]["plan"] = plan
        envelope["sha256"] = _digest(envelope["data"])
        develop.write_json(self.folder / "dispatch.json", envelope)
        with self.assertRaises(ValueError):
            self.invoke(True)
        self.assertEqual(self.rpc.run_turns.call_count, 2)
        self.assertFalse((self.folder / "transaction.json").exists())
        self.assertEqual({p.name for p in self.root.iterdir()}, {"rules"})

    def test_changed_shared_input_stops_before_reconnecting(self):
        self.pause()
        (self.root / "rules").write_bytes(b"new rules")
        with self.assertRaises(ValueError):
            self.invoke(True)
        self.rpc.resume_root.assert_not_called()
        self.assertFalse((self.folder / "transaction.json").exists())
        self.assertEqual({p.name for p in self.root.iterdir()}, {"rules"})
