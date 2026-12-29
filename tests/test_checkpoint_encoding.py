"""Check the V1 dispatch format and durability across a checkpoint rewrite."""
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import develop_checkpoint as checkpoint


def canonical(data):
    return json.dumps(data, sort_keys=True, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("ascii")


class CheckpointEncoding(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.prompts = {"z": "last key", "m": "middle key", "a": "first key"}
        self.workers = [dict(thread_id=root, task="task-" + root) for root in self.prompts]
        self.context = dict(workspace="demo", workers=self.workers, goal='原文 🌐\n"data":{}\udc80')
        self.cp = checkpoint.Checkpoint(self.directory, self.context)

    def test_one_serialization_per_save_and_the_same_v1_checksum(self):
        with patch.object(json, "dumps", wraps=json.dumps) as dumps:
            self.cp._save()
        self.assertEqual(dumps.call_count, 1)
        raw = self.cp.path.read_bytes()
        self.assertTrue(raw.isascii())
        payload = canonical(self.cp.data)
        self.assertIn(payload, raw)
        self.assertEqual(json.loads(raw), {"data": self.cp.data, "sha256": hashlib.sha256(payload).hexdigest()})
        self.cp.path.write_bytes(raw.replace(b"demo", b"other"))
        with self.assertRaisesRegex(ValueError, "SHA256"):
            checkpoint.load_context(self.directory)

    def test_legacy_partial_batch_and_compact_replay_follow_assignment_order(self):
        rpc = Mock(supports_dispatch_events=True)

        def interrupt(prompts, timeout, schema):
            rpc.dispatch_event("m", "verified", self.context["goal"])
            raise KeyboardInterrupt

        rpc.run_turns.side_effect = interrupt
        with self.assertRaises(KeyboardInterrupt):
            self.cp.run(rpc, self.prompts, 30, {}, stage="author")
        compact = checkpoint.dispatch_status(self.directory, "demo", self.workers)
        # Older writers kept the insertion order and indented the full envelope.
        data = self.cp.data
        envelope = {"sha256": hashlib.sha256(canonical(data)).hexdigest(), "data": data}
        self.cp.path.write_text(json.dumps(envelope, indent=2) + "\n", encoding="utf-8")
        status = checkpoint.dispatch_status(self.directory, "demo", self.workers)
        self.assertEqual(status, compact)
        self.assertEqual(status["waiting_for"], ["task-z", "task-a"])
        rpc.run_turns.side_effect = None
        rpc.run_turns.return_value = {"a": "first", "z": "last"}
        expected = [("z", "last"), ("m", self.context["goal"]), ("a", "first")]
        for _ in range(2):
            cp = checkpoint.Checkpoint(self.directory, self.context, resume=True)
            replies = cp.run(rpc, self.prompts, 30, {}, stage="author")
            self.assertEqual(list(replies.items()), expected)
        self.assertEqual(rpc.run_turns.call_count, 2)
        self.assertEqual(list(rpc.run_turns.call_args.args[0]), ["z", "a"])
        rpc.find_turn.assert_not_called()

    def test_failed_save_keeps_the_complete_previous_checkpoint(self):
        before = self.cp.path.read_bytes()
        self.cp.data["context"]["goal"] = "changed"
        for operation in ("fsync", "replace"):
            with self.subTest(operation=operation), patch.object(os, operation, side_effect=OSError(operation)):
                with self.assertRaisesRegex(OSError, operation):
                    self.cp._save()
                self.assertEqual(list(self.directory.iterdir()), [self.cp.path])
                self.assertEqual(self.cp.path.read_bytes(), before)
        self.cp.data["context"]["invalid"] = float("nan")
        with self.assertRaises(ValueError):
            self.cp._save()
        self.assertEqual(checkpoint.load_context(self.directory), self.context)


if __name__ == "__main__":
    unittest.main()
