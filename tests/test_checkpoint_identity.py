"""Offline V1 lost-ACK recovery against protocol-shaped, paginated history."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from develop_checkpoint import Checkpoint
from develop_roots import DevelopmentRPC
from peer_rpc import PeerRPCError


ROOT = "00000000-0000-4000-8000-000000000001"
OTHER = "00000000-0000-4000-8000-000000000002"


class CheckpointIdentity(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name).resolve()
        self.rpc = DevelopmentRPC(self.folder, codex=sys.executable, team_members=True)
        self.rpc.roots.update((ROOT, OTHER))
        self.rpc.host_permissions = Mock()
        self.rpc._verify_turn_permissions = Mock()
        self.prompts = {ROOT: "验收 🧪\r\n" + "Keep spaces\n" * 16000 + "private-task  ", OTHER: "sibling"}
        self.rpc.run_turns = Mock(side_effect=self.interrupt)
        with self.assertRaises(KeyboardInterrupt):
            Checkpoint(self.folder, {}).run(self.rpc, self.prompts, 30, {}, stage="review")
        self.rpc.run_turns = Mock(side_effect=AssertionError("unexpected resend"))
        self.path = self.folder / "dispatch.json"
        self.snapshot = self.path.read_bytes()

    def interrupt(self, prompts, timeout, schema):
        self.sent = prompts[ROOT]
        self.rpc.dispatch_event(ROOT, "sending", None)
        self.rpc.dispatch_event(OTHER, "sending", None)
        self.rpc.dispatch_event(OTHER, "started", "other")
        self.rpc.dispatch_event(OTHER, "verified", "kept")
        raise KeyboardInterrupt

    def turn(self, text=None, **changes):
        user = {"type": "userMessage", "content": [{"type": "text", "text": self.sent if text is None else text}]}
        answer = {"type": "agentMessage", "phase": "final_answer", "text": "private-answer"}
        return {"id": "original", "status": "completed", "items": [user, answer], **changes}

    def resume(self, *pages):
        self.rpc._request = Mock(side_effect=[
            {"data": rows, "nextCursor": str(i + 1) if i + 1 < len(pages) else None}
            for i, rows in enumerate(pages)])
        return Checkpoint(self.folder, {}, resume=True).run(self.rpc, self.prompts, 30, {}, stage="review")

    def test_matching_marker_cannot_hide_different_content_or_error(self):
        extra = self.turn()
        extra["items"][0]["content"].append({"type": "text", "text": "private-extra"})
        bad_turns = (self.turn(self.sent.split("\n", 1)[0]), self.turn(self.sent.rstrip()),
                     self.turn(self.sent.replace("private-task", "another-task")),
                     self.turn(self.sent.replace("\r\n", "\n")), self.turn(self.sent + "extra"), extra,
                     self.turn(error={"message": "private-error"}), self.turn(error={}))
        for i, bad in enumerate(bad_turns):
            with self.subTest(index=i):
                self.path.write_bytes(self.snapshot)
                with self.assertRaises(PeerRPCError):
                    self.resume([bad])
                self.assertIsNone(self.rpc._expected_dispatch)
                batch = json.loads(self.path.read_bytes())["data"]["batches"][0]
                self.assertEqual(batch["answers"], {OTHER: "kept"})
                self.assertIn(ROOT, batch["failed"])
                self.assertNotIn("private-", json.dumps(batch))
                with self.assertRaises(PeerRPCError):
                    self.resume([self.turn()])
                self.rpc._request.assert_not_called()
        self.rpc.run_turns.assert_not_called()

    def test_first_confirmed_turn_does_not_authorize_changed_instructions(self):
        with self.assertRaises(PeerRPCError):
            self.resume([self.turn(status="queued")])
        self.assertEqual(json.loads(self.path.read_bytes())["data"]["batches"][0]["sent"][ROOT], "original")
        with self.assertRaises(PeerRPCError):
            self.resume([self.turn(self.sent + " new instruction")])
        self.rpc.run_turns.assert_not_called()

    def test_legacy_transport_must_not_recover_a_completed_turn_with_error(self):
        rpc = Mock(supports_dispatch_events=True, team_members=True)
        rpc.find_turn.return_value = dict(turn_id="original", status="completed",
                                          output="private-answer", error="private-error")
        with self.assertRaises(PeerRPCError):
            Checkpoint(self.folder, {}, resume=True).run(rpc, self.prompts, 30, {}, stage="review")
        batch = json.loads(self.path.read_bytes())["data"]["batches"][0]
        self.assertEqual(batch["answers"], {OTHER: "kept"})
        self.assertIn(ROOT, batch["failed"])
        self.assertNotIn("private-", json.dumps(batch))
        rpc.run_turns.assert_not_called()

    def test_duplicate_history_pages_must_agree_even_with_the_same_turn_and_answer(self):
        for bad in (self.turn(self.sent + " changed"), self.turn(error={"message": "failed"})):
            for reverse in (False, True):
                with self.subTest(reverse=reverse):
                    self.path.write_bytes(self.snapshot)
                    pages = [[self.turn()], [], [bad]]
                    with self.assertRaises(PeerRPCError):
                        self.resume(*(reversed(pages) if reverse else pages))
        self.rpc._verify_turn_permissions.assert_not_called()
        self.rpc.run_turns.assert_not_called()

    def test_exact_original_reuses_permission_check_and_does_not_replay(self):
        original = self.turn(error=None)
        original["items"].insert(1, {"type": "userMessage", "content": [{"type": "text", "text": "steering"}]})
        expected = {ROOT: "private-answer", OTHER: "kept"}
        self.assertEqual(self.resume([], [original], [self.turn()]), expected)
        self.assertEqual(self.rpc._request.call_count, 3)
        self.assertEqual(self.resume(), expected)
        self.rpc._request.assert_not_called()
        self.rpc._verify_turn_permissions.assert_called_once()
        self.rpc.run_turns.assert_not_called()
