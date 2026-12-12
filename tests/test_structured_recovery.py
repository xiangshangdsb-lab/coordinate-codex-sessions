"""Recovery of the shared planning and synthesis turn runner."""

import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from auto import SUMMARY_SCHEMA, structured_turn
from peer_rpc import MissingPeerAnswers, PeerRPCError


ANSWER = {"conclusion": "Decision", "basis": [], "limits": []}
STOPPED = {"status": "inProgress", "live": False}
COMPLETE = {"status": "completed", "output": json.dumps(ANSWER)}


class StructuredRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.rpc = Mock()
        self.rpc.run_turns.return_value = {"root": json.dumps(ANSWER)}
        self.budget = 3
        sleep = patch("auto.time.sleep", side_effect=self.advance)
        self.sleep = sleep.start()
        self.addCleanup(sleep.stop)

    def advance(self, seconds):
        self.budget -= seconds

    def remaining(self):
        if self.budget <= 0:
            raise TimeoutError("shared deadline")
        return self.budget

    def recover(self):
        return structured_turn(self.rpc, "root", "stage", "Give the result", SUMMARY_SCHEMA,
                               lambda value: value, self.remaining)

    def test_stopped_in_progress_turn_uses_second_marker_without_waiting(self):
        history = {"stage-1": STOPPED, "stage-2": None}
        self.rpc.find_turn.side_effect = lambda root, marker, **kwargs: history[marker]

        self.assertEqual(self.recover(), ANSWER)
        self.sleep.assert_not_called()
        self.rpc.run_turns.assert_called_once_with(
            {"root": "stage-2\nGive the result\nThe last turn did not complete. Return the requested JSON."},
            timeout=3, output_schema=SUMMARY_SCHEMA,
        )

    def test_live_or_unknown_history_waits_and_reuses_completed_answer(self):
        for first in ({"status": "inProgress", "live": True}, {"status": "inProgress"},
                      {"status": "inProgress", "live": None}):
            with self.subTest(first=first):
                self.rpc.reset_mock()
                self.sleep.reset_mock()
                self.budget = 3
                self.rpc.find_turn.side_effect = [first, COMPLETE]
                self.assertEqual(self.recover(), ANSWER)
                self.sleep.assert_called_once_with(1)
                self.rpc.run_turns.assert_not_called()
                self.assertEqual([call.kwargs["timeout"] for call in self.rpc.find_turn.call_args_list], [3, 2])

    def test_two_abandoned_attempts_exhaust_existing_correction_limit(self):
        self.rpc.find_turn.return_value = STOPPED
        with self.assertRaisesRegex(ValueError, "did not complete"):
            self.recover()
        self.assertEqual([call.args[1] for call in self.rpc.find_turn.call_args_list], ["stage-1", "stage-2"])
        self.sleep.assert_not_called()
        self.rpc.run_turns.assert_not_called()

    def test_correction_wait_uses_only_the_remaining_budget(self):
        history = {"stage-1": STOPPED, "stage-2": {"status": "inProgress", "live": True}}

        def find(root, marker, *, timeout):
            if marker == "stage-1":
                self.advance(2.5)
            return history[marker]

        self.rpc.find_turn.side_effect = find
        with self.assertRaisesRegex(TimeoutError, "shared deadline"):
            self.recover()
        self.sleep.assert_called_once_with(0.5)
        self.assertEqual([call.kwargs["timeout"] for call in self.rpc.find_turn.call_args_list], [3, 0.5])
        self.rpc.run_turns.assert_not_called()

    def test_reuses_existing_correction_after_first_turn_stops(self):
        self.rpc.find_turn.side_effect = [STOPPED, COMPLETE]
        self.assertEqual(self.recover(), ANSWER)
        self.sleep.assert_not_called()
        self.rpc.run_turns.assert_not_called()

    def test_unknown_turn_never_dispatches_after_deadline(self):
        self.rpc.find_turn.return_value = {"status": "inProgress"}
        with self.assertRaisesRegex(TimeoutError, "shared deadline"):
            self.recover()
        self.assertEqual([call.args[1] for call in self.rpc.find_turn.call_args_list], ["stage-1"] * 3)
        self.rpc.run_turns.assert_not_called()

    def test_completed_without_final_uses_the_remaining_correction_live_and_after_restart(self):
        for cold in (False, True):
            with self.subTest(cold=cold):
                self.rpc.reset_mock()
                self.rpc.find_turn.side_effect = [{"status": "completed"} if cold else None, None]
                self.rpc.run_turns.side_effect = ([{"root": json.dumps(ANSWER)}] if cold else
                                                 [MissingPeerAnswers("no final", {}), {"root": json.dumps(ANSWER)}])
                self.assertEqual(self.recover(), ANSWER)
                sent = [next(iter(call.args[0].values())) for call in self.rpc.run_turns.call_args_list]
                self.assertEqual(len(sent), 1 if cold else 2)
                self.assertTrue(sent[-1].startswith("stage-2\n"))
                self.assertIn("Completed turn has no final answer", sent[-1])

    def test_invalid_unicode_in_a_nested_field_spends_one_correction(self):
        self.rpc.find_turn.side_effect = [None, None]
        invalid = json.dumps({**ANSWER, "limits": ["\udcff"]})
        self.rpc.run_turns.side_effect = [{"root": invalid}, {"root": json.dumps(ANSWER)}]
        self.assertEqual(self.recover(), ANSWER)
        self.assertEqual(self.rpc.run_turns.call_count, 2)

    def test_communication_error_propagates_without_spending_a_correction(self):
        self.rpc.find_turn.return_value = None
        self.rpc.run_turns.side_effect = PeerRPCError("Disconnected")
        with self.assertRaisesRegex(PeerRPCError, "Disconnected"):
            self.recover()
        self.rpc.run_turns.assert_called_once()

    def test_terminal_history_cannot_consume_a_correction_or_restart_work(self):
        for status in ("failed", "interrupted"):
            with self.subTest(status=status):
                self.rpc.reset_mock()
                self.rpc.find_turn.side_effect = [{"status": status, "error": "Terminal host diagnostic"}, None]
                with self.assertRaisesRegex(PeerRPCError, "Terminal host diagnostic") as raised:
                    self.recover()
                self.assertIn(status, raised.exception.failed_turns["root"])
                self.rpc.find_turn.assert_called_once_with("root", "stage-1", timeout=3)
                self.rpc.run_turns.assert_not_called()
