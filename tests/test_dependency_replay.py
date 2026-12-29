"""V1 dependency replay through the production coordinator and a synthetic transport."""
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


class DependencyReplay(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.root, self.folder = base / "work", base / "run"
        self.root.mkdir()
        self.folder.mkdir()
        self.ids = [f"t{i}" for i in range(10)]
        tasks = []
        for i, label in enumerate(self.ids):
            path = label + ".txt"
            (self.root / path).write_bytes(b"old")
            tasks.append(dict(id=label, files=[path], goal="Append " + label,
                              depends_on=self.ids[max(0, i - 1):i]))
        self.plan = base / "input.json"
        develop.write_json(self.plan, dict(goal="Build the sequence", tasks=tasks[::-1]))
        transport = patch.object(develop, "PeerRPC")
        self.client = transport.start()
        self.addCleanup(transport.stop)
        self.rpc = self.client.return_value.__enter__.return_value
        self.rpc.profiles = self.rpc.permissions = {}
        self.rpc.supports_dispatch_events = True
        self.rpc.dispatch_event = None
        self.rpc.start_root.side_effect = self.ids[::-1]
        self.rpc.resume_root.side_effect = lambda root, profile: root
        self.rpc.find_turn.side_effect = AssertionError("verified turns must not be looked up")

    def invoke(self, resume=False):
        result = dict(run_dir=str(self.folder))
        args = SimpleNamespace(plan=self.plan, resume=resume, timeout=60, codex="unused")
        develop.run(args, self.root, self.folder, result)
        return result

    def test_reject_head_recompute_chain_then_replay_verified_turn_once(self):
        authors, reviews, latest = [], [], {}

        def send(prompts, timeout, schema):
            answers = {}
            if schema is develop.PROPOSAL:
                self.assertEqual(list(prompts), [self.ids[len(authors) % 10]])
            else:
                self.assertEqual(set(prompts), set(self.ids))
                reviews.append(len(authors))
            for root, prompt in prompts.items():
                body = json.loads(prompt.splitlines()[-1])
                self.rpc.dispatch_event(root, "sending", None)
                self.rpc.dispatch_event(root, "started", f"turn-{self.rpc.run_turns.call_count}")
                if schema is develop.PROPOSAL:
                    authors.append(root)
                    index = self.ids.index(root)
                    upstream = body.get("upstream", {})
                    if index:
                        prev = self.ids[index - 1]
                        self.assertEqual(upstream, {prev: latest[prev]})
                        prefix = upstream[prev]["edits"][0]["after"]
                    else:
                        self.assertEqual(upstream, {})
                        prefix = "new" if reviews else "draft"
                    edit = dict(path=root + ".txt", before="old", after=prefix + root)
                    reply = latest[root] = dict(outcome="edit", summary="Checked " + root, edits=[edit])
                else:
                    label = body["review_assignment"]["id"]
                    self.assertNotEqual(root, label)
                    self.assertEqual(body["proposal"], latest[label])
                    reply = dict(approved=label != "t0" or len(reviews) == 2, reason="Use new prefix")
                answers[root] = json.dumps(reply)
                self.rpc.dispatch_event(root, "verified", answers[root])
                if len(authors) == 15:
                    raise KeyboardInterrupt
            return answers

        self.rpc.run_turns.side_effect = send
        with self.assertRaises(KeyboardInterrupt):
            self.invoke()
        self.assertTrue(all((self.root / (k + ".txt")).read_bytes() == b"old" for k in self.ids))
        result = self.invoke(resume=True)
        self.assertEqual(authors, self.ids * 2)
        self.assertEqual(reviews, [10, 20])
        self.assertEqual(self.rpc.start_root.call_count, 10)
        self.assertEqual(result["status"], "applied")
        self.assertEqual(set(result["evidence"]), set(self.ids))
        self.assertEqual({r["round"] for r in result["evidence"].values()}, {2})
        for i, label in enumerate(self.ids):
            expected = "new" + "".join(self.ids[:i + 1])
            self.assertEqual((self.root / (label + ".txt")).read_bytes(), expected.encode())

    def test_empty_parent_exhausts_only_its_own_attempts(self):
        self.rpc.run_turns.return_value = {}
        with self.assertRaisesRegex(ValueError, "Unresolved"):
            self.invoke()
        calls = [list(c.args[0]) for c in self.rpc.run_turns.call_args_list]
        self.assertEqual(calls, [["t0"], ["t0"]])
        self.assertFalse((self.folder / "transaction.json").exists())

    def test_blocked_parent_stops_all_descendants_even_on_resume(self):
        self.rpc.run_turns.return_value = {"t0": json.dumps(dict(outcome="blocked", summary="Wait", edits=[]))}
        for resume in (False, True):
            with self.assertRaisesRegex(ValueError, "Wait"):
                self.invoke(resume)
        self.rpc.run_turns.assert_called_once()
        self.assertEqual(list(self.rpc.run_turns.call_args.args[0]), ["t0"])

    def test_downgraded_graph_protocol_fails_before_reconnecting(self):
        self.rpc.run_turns.side_effect = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.invoke()
        path = self.folder / "dispatch.json"
        envelope = develop.load(path)
        envelope["data"]["context"]["prompt_version"] = 6
        envelope["sha256"] = _digest(envelope["data"])
        develop.write_json(path, envelope)
        self.rpc.run_turns.side_effect = AssertionError("unexpected resend")
        with self.assertRaises(ValueError):
            self.invoke(resume=True)
        self.rpc.resume_root.assert_not_called()

    def test_rejected_child_keeps_its_contract_after_parent_revision(self):
        tasks = [dict(id=k, files=[k], goal=k) for k in ("a", "b")]
        tasks[1]["depends_on"] = ["a"]
        plan = develop.parse_plan(dict(goal="exercise revision", tasks=tasks))
        previous = {}
        authors = []
        reviews = []

        def send(prompts, timeout, schema):
            if schema is develop.PROPOSAL:
                key, = prompts
                body = json.loads(prompts[key].splitlines()[-1])
                if key in previous:
                    self.assertEqual(body.get("review_feedback"), "keep " + key)
                authors.append(key)
                previous[key] = len(authors)
                return {key: json.dumps(dict(outcome="satisfied", summary=str(len(authors)), edits=[]))}
            rejected = ["b", "a", "b"][len(reviews)]
            reviews.append(rejected)
            return {slot: json.dumps(dict(approved=k != rejected, reason="keep " + k))
                    for slot, k in (("a", "b"), ("b", "a"))}

        self.rpc.start_root.side_effect = ["a", "b"]
        self.rpc.run_turns.side_effect = send
        result = {}
        with self.assertRaisesRegex(ValueError, "Unresolved"):
            develop.collaborate(self.rpc, plan, {"a": None, "b": None}, self.folder, float("inf"),
                                result, project="offline")
        self.assertEqual(authors, list("abbab"))
        self.assertFalse(result["evidence"]["b"]["approved"])
        self.assertEqual(result["evidence"]["b"]["round"], 3)
