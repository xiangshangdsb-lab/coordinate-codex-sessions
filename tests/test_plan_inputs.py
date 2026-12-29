"""V1 must preserve frozen identities and digests without pinning all input bodies."""
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import develop as dev


class PlanInputs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.root, self.run = base / "work", base / "wave"
        self.root.mkdir()
        self.run.mkdir()
        (self.root / "shared").write_bytes(b"\xffbinary")
        (self.root / "base").write_bytes(b"original")
        self.plan = dev.parse_plan(dict(goal="Build", tasks=[
            dict(id="report", goal="Combine", files=["out"], depends_on=["builder"],
                 read_files=["base", "shared", "absent"]),
            dict(id="builder", goal="Produce", files=["base"], read_files=["shared"])]))
        self.args = SimpleNamespace(plan=base / "plan.json", resume=False, timeout=60, codex="unused")
        dev.write_json(self.args.plan, self.plan)

    def test_only_writers_reach_collaboration_and_every_input_is_bound(self):
        full = dev.freeze(self.root, self.run, self.plan)
        self.assertEqual(full, dict(out=None, base=b"original", shared=b"\xffbinary", absent=None))
        with patch.object(dev, "snapshot", wraps=dev.snapshot) as read, patch.object(dev, "PeerRPC"), \
                patch.object(dev, "collaborate", side_effect=InterruptedError) as collaborate:
            with self.assertRaises(InterruptedError):
                dev.run(self.args, self.root, self.run, {})
        before = collaborate.call_args.args[2]
        context = collaborate.call_args.kwargs["context"]
        self.assertEqual([row.args[1] for row in read.call_args_list], list(full))
        self.assertEqual(context["baseline"], {k: dev.sha(v) for k, v in full.items()})
        self.assertEqual(set(context["bindings"]), set(full))
        self.assertEqual(before, dict(base=b"original", out=None))

    def test_readonly_change_after_review_blocks_all_publication(self):
        def send(prompts, timeout, schema):
            if schema is dev.REVIEW:
                (self.root / "shared").write_bytes(b"\xffedited")
                return dict.fromkeys(prompts, json.dumps(dict(approved=True, reason="verified")))
            answers = {}
            for name, text in prompts.items():
                body = json.loads(text.splitlines()[-1])
                self.assertEqual(body["baseline_sha256"]["shared"], dev.sha(b"\xffbinary"))
                edit = dict(path="base", before="original") if name == "builder" else dict(path="out", before="")
                answers[name] = json.dumps(dict(outcome="edit", summary="done", edits=[dict(edit, after="new")]))
            return answers

        with patch.object(dev, "PeerRPC") as client:
            rpc = client.return_value.__enter__.return_value
            rpc.profiles = rpc.permissions = {}
            rpc.supports_dispatch_events = False
            rpc.start_root.side_effect = ["report", "builder"]
            rpc.run_turns.side_effect = send
            with self.assertRaisesRegex(ValueError, "shared"):
                dev.run(self.args, self.root, self.run, {})
        journal = dev.load(self.run / "transaction.json")
        self.assertEqual(journal["baseline"]["shared"], dev.sha(b"\xffbinary"))
        self.assertIsNone(journal["baseline"]["absent"])
        self.assertEqual((self.root / "base").read_bytes(), b"original")
        self.assertFalse((self.root / "out").exists())

    def test_old_dispatches_replay_read_only_hashes_before_and_after_v4(self):
        import develop_checkpoint as cp

        self.plan["tasks"][0].pop("depends_on")
        dev.write_json(self.args.plan, self.plan)
        originals = dev.freeze(self.root, self.run, self.plan)
        with patch.object(dev, "PeerRPC") as client:
            rpc = client.return_value.__enter__.return_value
            rpc.profiles = rpc.permissions = {}
            rpc.start_root.side_effect = ["report", "builder"]
            rpc.resume_root.side_effect = lambda key, **kwargs: key
            with patch.object(dev.Checkpoint, "run", side_effect=InterruptedError):
                with self.assertRaises(InterruptedError):
                    dev.run(self.args, self.root, self.run, dict(run_dir=str(self.run)))
            self.args.resume = True
            path = self.run / "dispatch.json"
            data = dev.load(path)["data"]
            for version in range(1, 7):
                if version == 1:
                    data["context"].pop("prompt_version")
                else:
                    data["context"]["prompt_version"] = version
                dev.write_json(path, dict(data=data, sha256=cp._digest(data)))
                with self.subTest(version=version), patch.object(dev.Checkpoint, "run", side_effect=InterruptedError) as send:
                    with self.assertRaises(InterruptedError):
                        dev.run(self.args, self.root, self.run, dict(run_dir=str(self.run)))
                    task = self.plan["tasks"][0]
                    expected = dev.author_prompt(self.plan, task, originals, "", self.run / "drafts" / "report",
                                                 version=version)
                    self.assertTrue(send.call_args.args[1]["report"].endswith(expected))
