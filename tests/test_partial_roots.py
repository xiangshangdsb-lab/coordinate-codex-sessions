"""Keep root registration separate from the durable business dispatch boundary."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import develop
import develop_checkpoint


class PartialRoots(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root, self.run = self.base / "work", self.base / "run"
        self.root.mkdir()
        self.plan = {"goal": "Private instructions", "tasks": [
            dict(id=key, goal="Inspect", files=[key + ".txt"]) for key in "abc"]}
        (self.root / "a.txt").write_text("original", encoding="utf-8")
        transport = patch.object(develop, "PeerRPC")
        self.client = transport.start()
        self.addCleanup(transport.stop)
        # Simulate an accepted transport and its RPC together. Never probe a real host.
        accepted = patch.object(develop.host_probe, "require_transport")
        accepted.start()
        self.addCleanup(accepted.stop)
        self.rpc = self.client.return_value.__enter__.return_value
        self.rpc.profiles = self.rpc.permissions = {}
        self.rpc.supports_dispatch_events = True
        self.rpc.dispatch_event = None
        self.rpc.start_root.side_effect = ["x", "y", "z"]
        self.rpc.resume_root.side_effect = lambda root, profile: root
        self.rpc.run_turns.side_effect = AssertionError("unexpected business dispatch")

    def invoke(self, *flags, code=1):
        with patch.object(sys, "stdin", io.StringIO(json.dumps(self.plan))), \
                redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            status = develop.main(["--workspace", str(self.root), "--run-dir", str(self.run), *flags])
        self.assertEqual(status, code, out.getvalue())
        return json.loads(out.getvalue())

    def test_unconfirmed_start_never_opens_a_replacement_or_dispatches(self):
        for count in range(3):
            with self.subTest(confirmed=count):
                self.run = self.base / str(count)
                self.rpc.start_root.side_effect = [*list("xyz")[:count], develop.PeerRPCError("lost ack")]
                setup = self.invoke("--plan", "-")["root_setup"]
                self.assertEqual(setup, dict(operation="start", phase="starting", confirmed=count, total=3,
                                             unconfirmed_task="abc"[count], dispatch="not_sent"))
                self.assertFalse((self.run / "dispatch.json").exists())
                self.client.reset_mock()
                self.assertEqual(self.invoke("--status", "--compact")["root_setup"], setup)
                self.invoke("--resume")
                self.client.assert_not_called()
                self.assertEqual(len(self.invoke("--status")["workers"]), count)
        self.assertEqual((self.root / "a.txt").read_bytes(), b"original")

    def test_process_exit_during_start_leaves_the_unconfirmed_task_on_disk(self):
        self.rpc.start_root.side_effect = ["x", KeyboardInterrupt()]
        with self.assertRaises(KeyboardInterrupt):
            self.invoke("--plan", "-")
        brief = self.invoke("--status", "--compact", code=0)
        self.assertEqual(brief["tasks"], ["a"])
        self.assertEqual(brief["root_setup"]["unconfirmed_task"], "b")
        self.assertNotIn("Private instructions", json.dumps(brief))
        self.assertNotIn("dispatch", brief)
        self.assertEqual(self.rpc.start_root.call_count, 2)
        self.rpc.run_turns.assert_not_called()

    def test_intent_must_be_durable_before_a_root_can_start(self):
        original = develop.write_json

        def fail(path, record):
            if path.name == "progress.json" and record.get("root_setup", {}).get("unconfirmed_task") == "b":
                raise OSError("full")
            original(path, record)

        with patch.object(develop, "write_json", side_effect=fail):
            result = self.invoke("--plan", "-")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(self.rpc.start_root.call_count, 1)
        self.assertFalse((self.run / "dispatch.json").exists())
        self.rpc.run_turns.assert_not_called()

    def test_registered_roots_without_a_checkpoint_are_not_a_replay_token(self):
        with patch.object(develop, "Checkpoint", side_effect=KeyboardInterrupt()):
            with self.assertRaises(KeyboardInterrupt):
                self.invoke("--plan", "-")
        setup = self.invoke("--status", "--compact", code=0)["root_setup"]
        self.assertEqual((setup["phase"], setup["confirmed"], setup["dispatch"]), ("registered", 3, "not_sent"))
        self.assertNotIn("unconfirmed_task", setup)
        self.invoke("--resume")
        self.assertEqual(self.rpc.start_root.call_count, 3)
        self.rpc.resume_root.assert_not_called()
        self.rpc.run_turns.assert_not_called()

    def test_failed_transition_to_dispatch_keeps_registration_evidence(self):
        original = develop.write_json

        def interrupt(path, record):
            if path.name == "progress.json" and (self.run / "dispatch.json").exists():
                raise OSError("full")
            original(path, record)

        with patch.object(develop, "write_json", side_effect=interrupt):
            result = self.invoke("--plan", "-")
        self.assertEqual(result["root_setup"]["phase"], "registered")
        self.assertEqual(result["root_setup"]["dispatch"], "not_sent")
        self.assertEqual(develop.load(self.run / "dispatch.json")["data"]["batches"], [])
        self.rpc.run_turns.assert_not_called()

    def stop_after_first_intent(self):
        def interrupted(*args):
            self.rpc.dispatch_event("x", "sending", None)
            raise KeyboardInterrupt

        self.rpc.run_turns.side_effect = interrupted
        with self.assertRaises(KeyboardInterrupt):
            self.invoke("--plan", "-")
        self.assertNotIn("root_setup", self.invoke("--status", "--compact", code=0))
        self.saved = develop.load(self.run / "progress.json")["workers"]
        self.dispatch = self.run / "dispatch.json"
        self.original = self.dispatch.read_bytes()
        self.assertEqual(json.loads(self.original)["data"]["batches"][0]["sent"], {"x": None})

    def test_resume_failure_preserves_original_roster_and_dispatch(self):
        self.stop_after_first_intent()
        self.rpc.prepare_wave.side_effect = ValueError("profile changed")
        receipt = self.invoke("--resume")
        self.assertEqual(receipt["workers"], self.saved)
        self.assertEqual(receipt["root_setup"]["phase"], "preflight")
        self.rpc.prepare_wave.side_effect = None
        self.rpc.resume_root.side_effect = ["x", develop.PeerRPCError("not ready")]
        receipt = self.invoke("--resume")
        self.assertEqual(receipt["workers"], self.saved)
        self.assertEqual(receipt["root_setup"], dict(operation="resume", phase="resuming", total=3,
                         confirmed=1, unconfirmed_task="b", dispatch="existing_checkpoint"))
        self.assertEqual(self.invoke("--status", "--compact")["tasks"], ["a", "b", "c"])
        self.assertEqual(develop.load(self.run / "progress.json")["workers"], self.saved)
        self.assertEqual(self.dispatch.read_bytes(), self.original)
        self.assertEqual(self.rpc.start_root.call_count, 3)
        self.assertEqual(self.rpc.run_turns.call_count, 1)

    def test_missing_dispatch_after_first_send_never_becomes_a_fresh_start(self):
        self.stop_after_first_intent()
        self.dispatch.unlink()
        self.invoke("--resume")
        self.assertEqual(self.rpc.start_root.call_count, 3)
        self.rpc.resume_root.assert_not_called()
        self.assertEqual(self.rpc.run_turns.call_count, 1)

    def test_terminal_failure_preserves_receipt_without_reconnecting_ten_roots(self):
        ids = [f"task{i}" for i in range(10)]
        self.plan["tasks"] = [dict(id=k, goal="Inspect", files=[k + ".txt"]) for k in ids]
        self.rpc.start_root.side_effect = ids

        def fail(*args):
            self.rpc.dispatch_event(ids[0], "sending", None)
            self.rpc.dispatch_event(ids[0], "started", "original")
            raise develop.PeerRPCError("failed", failed_turns={ids[0]: "private failure detail"})

        self.rpc.run_turns.side_effect = fail
        self.invoke("--plan", "-")
        files = [self.run / name for name in ("dispatch.json", "progress.json", "result.json")]
        original = [p.read_bytes() for p in files]
        self.assertIn("private failure detail", original[0].decode())
        self.client.reset_mock()
        with patch.object(develop_checkpoint, "_read", wraps=develop_checkpoint._read) as read:
            error = self.invoke("--resume")["error"]
        self.client.assert_not_called()
        read.assert_called_once_with(self.run)
        self.assertIn("--status", error)
        self.assertNotIn("private failure detail", error)
        self.assertNotIn(ids[0], error)
        with self.assertRaisesRegex(ValueError, "--status"):
            develop.run(SimpleNamespace(resume=True), self.root, self.run, {})
        self.client.assert_not_called()
        self.assertEqual([p.read_bytes() for p in files], original)
        self.assertEqual(develop.load_context(self.run)["plan"]["goal"], self.plan["goal"])

    def test_resume_checks_all_batches_after_integrity_and_keeps_ambiguous_sends(self):
        self.stop_after_first_intent()
        data = json.loads(self.original)["data"]

        def persist(digest=None):
            develop.write_json(self.dispatch, dict(data=data, sha256=digest or develop_checkpoint._digest(data)))

        batch = data["batches"][0]
        batch["errors"].append("lost acknowledgement")
        persist()
        self.assertEqual(develop.load_context(self.run, for_resume=True), data["context"])
        data["batches"].append(dict(batch, failed={}))
        batch["failed"] = {"x": "terminal"}
        persist("invalid")
        with self.assertRaisesRegex(ValueError, "SHA256"):
            develop.load_context(self.run, for_resume=True)
        persist()
        with self.assertRaisesRegex(ValueError, "--status"):
            develop.load_context(self.run, for_resume=True)
        batch["failed"] = []
        persist()
        with self.assertRaisesRegex(ValueError, "Invalid dispatch"):
            develop.load_context(self.run, for_resume=True)

    def test_changed_profile_during_resume_does_not_confirm_or_open_later_roots(self):
        self.stop_after_first_intent()
        self.rpc.profiles = {"y": {"model": "unexpected"}}
        receipt = self.invoke("--resume")
        self.assertEqual(receipt["workers"], self.saved)
        self.assertEqual(receipt["root_setup"]["confirmed"], 1)
        self.assertEqual(receipt["root_setup"]["unconfirmed_task"], "b")
        self.assertEqual(self.rpc.resume_root.call_count, 2)
        self.assertEqual(self.rpc.run_turns.call_count, 1)
        self.assertEqual(self.dispatch.read_bytes(), self.original)
