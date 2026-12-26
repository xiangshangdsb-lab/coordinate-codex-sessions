"""Development dispatch evidence must survive missing ACKs and late notifications."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from develop_checkpoint import Checkpoint, _digest
from peer_rpc import MissingPeerAnswers, PeerRPCError


class CheckpointDelivery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.path = self.folder / "dispatch.json"
        self.rpc = Mock(supports_dispatch_events=True)
        self.prompts = {"a": "review this candidate", "b": "review another candidate"}

    def run_batch(self, *, resume=True):
        cp = Checkpoint(self.folder, {}, resume=resume)
        return cp.run(self.rpc, self.prompts, 30, {}, stage="review")

    def interrupt(self, *events):
        def start(prompts, timeout, schema):
            for event in events:
                self.rpc.dispatch_event(*event)
            raise KeyboardInterrupt
        self.rpc.run_turns.side_effect = start
        with self.assertRaises(KeyboardInterrupt):
            self.run_batch(resume=False)
        self.rpc.run_turns.reset_mock()
        self.rpc.run_turns.side_effect = AssertionError("unexpected resend")

    def batch(self):
        return json.loads(self.path.read_bytes())["data"]["batches"][0]

    def test_lost_ack_binds_first_observed_turn_across_restarts(self):
        self.interrupt(("a", "sending", None), ("b", "verified", "sibling"))
        marker = self.batch()["markers"]["a"][0]
        for status in ({"status": "inProgress", "turn_id": "original", "live": True}, None,
                       {"status": "completed", "turn_id": "another", "output": "wrong"}):
            self.rpc.find_turn.return_value = status
            with self.assertRaises(PeerRPCError):
                self.run_batch()
            self.assertEqual(self.batch()["sent"]["a"], "original")
        self.rpc.find_turn.return_value = {"status": "completed", "turn_id": "original", "output": "right"}
        self.assertEqual(self.run_batch(), {"a": "right", "b": "sibling"})
        self.assertEqual([call.args for call in self.rpc.find_turn.call_args_list], [("a", marker)] * 4)
        self.rpc.run_turns.assert_not_called()

    def test_incomplete_identity_never_authorizes_result_or_replacement(self):
        self.interrupt(("a", "sending", None), ("b", "verified", "sibling"))
        snapshot = self.path.read_bytes()
        for value in (None, " ", 1, True):
            for status in ("completed", "interrupted", "inProgress"):
                with self.subTest(value=value, status=status):
                    self.path.write_bytes(snapshot)
                    self.rpc.find_turn.return_value = dict(status=status, turn_id=value, live=False, output="x")
                    with self.assertRaises(PeerRPCError):
                        self.run_batch()
        self.rpc.run_turns.assert_not_called()

    def test_invalid_output_does_not_erase_the_first_history_binding(self):
        self.interrupt(("a", "sending", None), ("b", "verified", "sibling"))
        for turn, output in (("original", 3), ("other", "unexpected")):
            self.rpc.find_turn.return_value = dict(status="completed", turn_id=turn, output=output)
            with self.assertRaises(PeerRPCError):
                self.run_batch()
            self.assertEqual(self.batch()["sent"]["a"], "original")
        self.rpc.find_turn.return_value = dict(status="completed", turn_id="original", output="valid")
        self.assertEqual(self.run_batch(), {"a": "valid", "b": "sibling"})
        self.rpc.run_turns.assert_not_called()

    def test_existing_listener_receives_durable_events_and_survives_interrupt(self):
        listener = self.rpc.dispatch_event = Mock()

        def stop(prompts, timeout, schema):
            self.rpc.dispatch_event("a", "sending", None)
            raise KeyboardInterrupt

        self.rpc.run_turns.side_effect = stop
        with self.assertRaises(KeyboardInterrupt):
            self.run_batch(resume=False)
        listener.assert_called_once_with("a", "sending", None)
        self.assertIs(self.rpc.dispatch_event, listener)
        self.assertEqual(self.batch()["sent"], {"a": None})

    def test_late_sending_cannot_clear_ack_and_duplicate_events_do_not_rewrite(self):
        cp = Checkpoint(self.folder, {})

        def duplicate(prompts, timeout, schema):
            for stage, value in (("sending", None), ("started", "first"), ("sending", None),
                                 ("started", "first"), ("sending", None)):
                self.rpc.dispatch_event("a", stage, value)
            raise KeyboardInterrupt

        self.rpc.run_turns.side_effect = duplicate
        with patch.object(cp, "_save", wraps=cp._save) as save, self.assertRaises(KeyboardInterrupt):
            cp.run(self.rpc, self.prompts, 30, {})
        self.assertEqual(self.batch()["sent"], {"a": "first"})
        self.assertEqual(save.call_count, 3)

    def test_stopped_privileged_turn_may_have_effects_and_cannot_be_replaced(self):
        self.interrupt(("a", "sending", None), ("b", "verified", "sibling"))
        snapshot = self.path.read_bytes()
        for team, inherited in ((True, False), (False, True)):
            self.rpc.team_members, self.rpc.inherit_permissions = team, inherited
            for status in ("interrupted", "inProgress"):
                with self.subTest(team=team, status=status):
                    self.path.write_bytes(snapshot)
                    self.rpc.find_turn.return_value = dict(status=status, live=False, turn_id="known")
                    for _ in range(2):
                        with self.assertRaisesRegex(PeerRPCError, "effects"):
                            self.run_batch()
                    self.assertEqual(len(self.batch()["markers"]["a"]), 1)
                    self.rpc.find_turn.return_value = dict(status="completed", turn_id="known", output="ok")
                    self.assertEqual(self.run_batch(), {"a": "ok", "b": "sibling"})
        self.rpc.run_turns.assert_not_called()

    def test_legacy_unsent_replacement_is_not_an_unsent_first_attempt(self):
        self.interrupt(("a", "sending", None), ("b", "verified", "sibling"))
        self.rpc.team_members = self.rpc.inherit_permissions = False
        self.rpc.find_turn.return_value = dict(status="interrupted", turn_id="known")
        # An older retry can stop after it rotates its marker but before sending.
        self.rpc.run_turns.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.run_batch()
        batch = self.batch()
        self.assertEqual(len(batch["markers"]["a"]), 2)
        self.assertNotIn("a", batch["sent"])
        self.rpc.run_turns.reset_mock()
        self.rpc.run_turns.side_effect = None
        self.rpc.run_turns.return_value = {"a": "replaced"}
        self.rpc.team_members = True
        with self.assertRaisesRegex(PeerRPCError, "effects"):
            self.run_batch()
        self.rpc.run_turns.assert_not_called()
        self.rpc.team_members = False
        self.assertEqual(self.run_batch(), {"a": "replaced", "b": "sibling"})
        self.assertTrue(self.rpc.run_turns.call_args.args[0]["a"].startswith(batch["markers"]["a"][1]))

    def test_verified_survives_missing_answer_and_no_callback_can_mutate_closed_batch(self):
        def missing(prompts, timeout, schema):
            self.old_callback = self.rpc.dispatch_event
            self.old_callback("a", "verified", "first")
            self.old_callback("a", "verified", "first")
            raise MissingPeerAnswers("b missing", {})

        self.rpc.run_turns.side_effect = missing
        with self.assertRaises(MissingPeerAnswers) as error:
            self.run_batch(resume=False)
        self.assertEqual(error.exception.replies, {"a": "first"})
        before = self.path.read_bytes()
        self.old_callback("b", "verified", "late")
        self.assertEqual(self.path.read_bytes(), before)
        with self.assertRaises(MissingPeerAnswers) as error:
            self.run_batch()
        self.assertEqual(error.exception.replies, {"a": "first"})
        self.rpc.find_turn.assert_not_called()
        self.assertEqual(self.rpc.run_turns.call_count, 1)

    def test_conflicting_receipt_cannot_replace_acknowledgment_or_verified_answer(self):
        for kind in ("started", "verified", "return", "disconnect"):
            with self.subTest(kind=kind):
                self.path.unlink(missing_ok=True)

                def conflict(prompts, timeout, schema):
                    self.rpc.dispatch_event("a", "started", "first")
                    self.rpc.dispatch_event("a", "verified", "first")
                    if kind in ("started", "verified"):
                        self.rpc.dispatch_event("a", kind, "other")
                    if kind == "disconnect":
                        raise PeerRPCError("closed", completed_replies={"a": "other"})
                    return {"a": "other", "b": "sibling"}

                self.rpc.run_turns.side_effect = conflict
                with self.assertRaises(PeerRPCError):
                    self.run_batch(resume=False)
                self.assertEqual(self.batch()["sent"]["a"], "first")
                self.assertEqual(self.batch()["answers"]["a"], "first")
                with self.assertRaises(PeerRPCError):
                    self.run_batch()
                self.rpc.find_turn.assert_not_called()

    def test_legacy_checkpoint_continues_only_an_unsent_peer_and_rejects_invalid_delivery_shape(self):
        self.interrupt(("a", "verified", "original"))
        original = json.loads(self.path.read_bytes())
        original["data"]["batches"][0].pop("stage")
        marker = self.batch()["markers"]["b"][0]

        def replace(**fields):
            data = json.loads(json.dumps(original["data"]))
            data["batches"][0].update(fields)
            self.path.write_text(json.dumps({"data": data, "sha256": _digest(data)}), encoding="utf-8")

        self.rpc.run_turns.side_effect = None
        self.rpc.run_turns.return_value = {"b": "second"}
        for fields in ({"sent": []}, {"sent": {"b": False}}, {"markers": {"a": [marker], "b": [marker]}},
                       {"answers": {"a": False}}, {"stage": "author"}, {"errors": "not a list"},
                       {"markers": {"a": [marker], "b": []}}):
            with self.subTest(fields=fields):
                replace(**fields)
                with self.assertRaises(ValueError):
                    self.run_batch()
        self.rpc.find_turn.assert_not_called()
        self.rpc.run_turns.assert_not_called()
        replace()
        self.assertEqual(self.run_batch(), {"a": "original", "b": "second"})
        self.assertEqual(self.rpc.run_turns.call_args.args[0], {"b": marker + "\n" + self.prompts["b"]})
        self.assertEqual(self.run_batch(), {"a": "original", "b": "second"})
        self.assertEqual(self.rpc.run_turns.call_count, 1)


if __name__ == "__main__":
    unittest.main()
