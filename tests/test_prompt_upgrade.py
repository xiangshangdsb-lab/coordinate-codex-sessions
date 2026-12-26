"""Freeze dispatch signatures from Codex Team v1.6.0, v1.6.4, v1.6.6 and v1.6.7."""
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import develop


class PromptUpgrade(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name).resolve()
        self.plan = dict(goal="Upgrade", tasks=[
            dict(id="a", goal="Edit", files=["a.txt"]),
            dict(id="b", goal="Check", role="check", files=[], read_files=["a.txt"]),
        ])
        self.context = dict(workers=[
            dict(task="a", role="edit", thread_id="A", title="Demo · Edit [a]", reviewer_thread_id="B"),
            dict(task="b", role="check", thread_id="B", title="Demo · Check [b]", reviewer_thread_id="A"),
        ])
        self.rpc = Mock(profiles={}, permissions={})
        self.rpc.resume_root.side_effect = lambda root, profile: root

    def resume(self):
        develop.Checkpoint(self.directory, self.context)
        develop.collaborate(self.rpc, self.plan, {"a.txt": b"old"}, self.directory,
                            time.monotonic() + 10, {}, project="Demo", context=self.context, resume=True)

    def signatures(self):
        self.rpc.run_turns.side_effect = [
            {"A": json.dumps(dict(outcome="edit", summary="Updated", edits=[
                dict(path="a.txt", before="old", after="new")])),
             "B": json.dumps(dict(outcome="satisfied", summary="Checked", edits=[]))},
            dict.fromkeys("AB", json.dumps(dict(approved=True, reason="Verified"))),
        ]
        # Replace only JSON-escaped scratch paths before the real checkpoint hashes the batch.
        paths = {json.dumps(str(self.directory / "drafts" / key), ensure_ascii=False):
                 json.dumps("drafts/" + key) for key in "ab"}

        class StableCheckpoint(develop.Checkpoint):
            def run(self, rpc, prompts, timeout, schema, **kwargs):
                for path, fixed in paths.items():
                    prompts = {k: v.replace(path, fixed) for k, v in prompts.items()}
                return super().run(rpc, prompts, timeout, schema, **kwargs)

        with patch.object(develop, "Checkpoint", StableCheckpoint):
            self.resume()
        batches = json.loads((self.directory / "dispatch.json").read_bytes())["data"]["batches"]
        return [batch["signature"] for batch in batches]

    def test_v4_dispatch_matches_v167(self):
        self.context["prompt_version"] = 4
        self.assertEqual(self.signatures(), [
            "cce63c7cc6b449d3c4a3e0e6d77e84be004689ea0655ccf37a83fcb31178c6af",
            "d1ea4cd60089173a15d1eadb1683c11f8f6b6c3defaf6338292e1023ef75ad61",
        ])

    def test_v3_dispatch_matches_v166(self):
        self.context["prompt_version"] = 3
        self.assertEqual(self.signatures(), [
            "e1440a2922c300c599ccdc33166abcb2f979aa15071fc910debc60fd151f0da2",
            "cbeec9d72d7f5e9d5cae761676ad24bcaba47580c7d014cc32f75ac6ceec767f",
        ])

    def test_v2_dispatch_matches_v164(self):
        self.context["prompt_version"] = 2
        self.assertEqual(self.signatures(), [
            "b73ffbfeb74263acc82b3d38d9ee71df40316ac0b35ed1bf7d152f80a2a63819",
            "4908aeed81a287a928e6cf03d50396c3d7312cb8310a1a88d54b6b8e70bab0ab",
        ])

    def test_unmarked_dispatch_matches_v160(self):
        self.assertEqual(self.signatures(), [
            "f1435872fdab7111b93ed45dfb90d281f93c311163c4a9b23dfd89be08550002",
            "ce3a5f11b9d363f9f713b353a987a0ed2ad267fc2805d96e8621c5a11b35c87d",
        ])

    def test_unknown_version_stops_before_dispatch(self):
        self.context["prompt_version"] = 999
        with self.assertRaisesRegex(ValueError, "prompt_version"):
            self.resume()
        self.rpc.resume_root.assert_not_called()
        self.rpc.run_turns.assert_not_called()
