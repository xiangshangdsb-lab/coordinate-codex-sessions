"""Development stdin plans report decode failures without starting workers."""

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from nested_inputs import invalid_arrays

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import develop


class DevelopmentInputJSON(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name).resolve()
        self.root = self.directory / "project"
        self.root.mkdir()
        (self.root / "a.txt").write_bytes(b"original")
        self.plan = {"goal": "Check the current implementation", "tasks": [
            {"id": "a", "goal": "Check a", "files": ["a.txt"]},
            {"id": "b", "goal": "Check b", "files": ["b.txt"]},
        ]}

    def invoke(self, run, stream, expected):
        with patch.object(develop.host_probe, "require_transport"), patch.object(sys, "stdin", stream), \
                redirect_stdout(io.StringIO()) as output:
            code = develop.main(["--workspace", str(self.root), "--run-dir", str(run), "--plan", "-"])
        self.assertEqual(code, expected, output.getvalue())
        receipt = json.loads(output.getvalue())
        self.assertEqual(json.loads((run / "result.json").read_text(encoding="utf-8")), receipt)
        return receipt

    def test_deep_stdin_plan_records_failure_for_text_and_bom_bytes(self):
        for deep, expected in invalid_arrays("Expected a plan JSON object"):
            streams = {"text": io.StringIO(deep),
                       "bytes": SimpleNamespace(buffer=io.BytesIO(("\ufeff" + deep).encode("utf-8")))}
            for channel, stream in streams.items():
                with self.subTest(channel=channel, size=len(deep)), patch.object(develop, "PeerRPC") as transport:
                    run = self.directory / f"{channel}-{len(deep)}"
                    receipt = self.invoke(run, stream, 1)
                    self.assertEqual(receipt["status"], "failed")
                    self.assertIn(expected, receipt["error"])
                    self.assertEqual(receipt["workspace"], str(self.root))
                    self.assertEqual(receipt["run_dir"], str(run))
                    transport.assert_not_called()
                    self.assertFalse((run / "transaction.json").exists())
                    self.assertEqual((self.root / "a.txt").read_bytes(), b"original")
                    self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["a.txt"])

    def test_large_shallow_bom_plan_keeps_complete_constraints_and_review(self):
        self.plan["goal"] = "Preserve all evidence 证据\n" * 3000
        self.plan["acceptance"] = ["Keep the current file", "retain\n" * 3000]
        raw = ("\ufeff" + json.dumps(self.plan, ensure_ascii=False)).encode("utf-8")
        run = self.directory / "valid"
        with patch.object(develop, "PeerRPC") as transport:
            rpc = transport.return_value.__enter__.return_value
            rpc.profiles = {}
            rpc.permissions = {}
            rpc.supports_dispatch_events = False
            rpc.start_root.side_effect = ["author-a", "author-b"]
            rpc.run_turns.side_effect = lambda prompts, timeout, schema: dict.fromkeys(
                prompts, json.dumps({"outcome": "satisfied", "summary": "Checked existing evidence", "edits": []}
                                    if schema == develop.PROPOSAL
                                    else {"approved": True, "reason": "Independent review complete"}))
            receipt = self.invoke(run, SimpleNamespace(buffer=io.BytesIO(raw)), 0)
        stored = json.loads((run / "plan.json").read_text(encoding="utf-8"))
        self.assertEqual(stored["goal"], self.plan["goal"].strip())
        self.assertEqual(stored["acceptance"], [text.strip() for text in self.plan["acceptance"]])
        self.assertEqual(receipt["status"], "applied")
        self.assertEqual(set(receipt["evidence"]), {"a", "b"})
        self.assertTrue(all(record["approved"] is True for record in receipt["evidence"].values()))
        self.assertEqual(rpc.start_root.call_count, 2)
        self.assertEqual(rpc.run_turns.call_count, 2)
        self.assertEqual((self.root / "a.txt").read_bytes(), b"original")
        self.assertFalse((self.root / "b.txt").exists())

    def test_stdin_reader_recursion_is_not_mislabeled_as_json_decode_failure(self):
        class BrokenInput:
            def read(self):
                raise RecursionError("Input reader failed before parsing")

        with patch.object(develop, "PeerRPC") as transport:
            with self.assertRaisesRegex(RecursionError, "Input reader failed before parsing"):
                self.invoke(self.directory / "reader", SimpleNamespace(buffer=BrokenInput()), 1)
            transport.assert_not_called()


if __name__ == "__main__":
    unittest.main()
