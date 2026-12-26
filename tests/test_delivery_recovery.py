"""Recover research work without equating missing history with a failed send."""

from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock
from uuid import UUID

from test_research_reliability import Host, review, route, work
import auto
import auto_run
from peer_rpc import NoRolloutError, PeerRPC, PeerRPCError, _END_OF_STREAM


def answer(data):
    ctx = data["context"]
    if "submission" in ctx:
        return review(ctx)
    return work(ctx, findings=data["route"]["id"])


class Team(Host):
    team_members = True
    supports_dispatch_events = True
    dispatch_event = None

    def __init__(self):
        super().__init__(answer)
        self.starts = []
        self.sent = []

    def start_root(self, **options):
        root = str(UUID(int=100 + len(self.starts)))
        self.starts.append(root)
        self.roots.add(root)
        return root

    def run_turns(self, prompts, **options):
        for root, prompt in prompts.items():
            marker = prompt.splitlines()[0]
            if self.dispatch_event:
                self.dispatch_event(root, "sending", None)
                self.dispatch_event(root, "started", "turn-" + marker.split("-")[-1])
            self.sent.append((root, marker))
        outputs = super().run_turns(prompts, **options)
        for key in self.sent:
            self.turns[key]["turn_id"] = "turn-" + key[1].split("-")[-1]
        return outputs


class DeliveryRecovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.plan = auto.normalize({"goal": "Keep original work", "acceptance": "Verify",
                                    "routes": [route("only")]}, self.root)

    def run_board(self, peer):
        return auto_run.run(self.plan, self.root, peer, timeout_seconds=10, poll_interval=0)

    def rows(self):
        with auto_run.transaction(self.root / "board.sqlite3", write=False) as conn:
            return [tuple(row) for row in conn.execute("SELECT id,state,sends FROM dispatches ORDER BY id")]

    def interrupt(self, *, hook=True):
        class Stop(Team):
            supports_dispatch_events = hook

            def run_turns(self, prompts, **options):
                super().run_turns(prompts, **options)
                raise KeyboardInterrupt

        peer = Stop()
        with self.assertRaises(KeyboardInterrupt):
            self.run_board(peer)
        self.assertIsNone(peer.dispatch_event)
        return peer

    def test_missing_ack_history_does_not_resend_or_rotate_after_repeated_restarts(self):
        previous = self.interrupt()
        root, marker = previous.sent[0]
        for _ in range(3):
            peer = Team()
            result = self.run_board(peer)
            self.assertEqual(peer.sent, [])
            self.assertEqual(peer.starts, [])
            self.assertEqual(result["status"], "transport_error")
            self.assertEqual(result["pending_deliveries"], [
                {"request_id": marker, "actor": "a", "stage": "work", "state": "started"}])
            self.assertEqual(self.rows(), [(1, "sent", 1)])
        peer = Team()
        peer.turns.update(previous.turns)
        result = self.run_board(peer)
        self.assertEqual(result["status"], "completed", result["message"])
        self.assertNotIn("pending_deliveries", result)
        self.assertEqual(len(peer.sent), 1)
        self.assertNotEqual(peer.sent[0][0], root)
        self.assertEqual(result["routes"][0]["result"], "only")
        self.assertEqual(self.rows(), [(1, "applied", 1), (2, "applied", 1)])

    def test_no_rollout_cannot_reset_an_unconfirmed_send(self):
        previous = self.interrupt(hook=False)
        old = previous.sent[0][0]
        with auto_run.transaction(self.root / "board.sqlite3") as conn:
            conn.execute("DROP TABLE IF EXISTS dispatch_delivery")

        class MissingRoot(Team):
            def resume_root(self, root, **options):
                if root == old:
                    raise NoRolloutError("No rollout yet")
                return super().resume_root(root, **options)

        peer = MissingRoot()
        result = self.run_board(peer)
        self.assertEqual((peer.starts, peer.sent), ([], []))
        self.assertEqual(result["status"], "transport_error")
        self.assertEqual(self.rows(), [(1, "sent", 1)])

    def test_legacy_send_binds_first_observed_turn_before_any_later_recovery(self):
        previous = self.interrupt(hook=False)
        key = previous.sent[0]
        with auto_run.transaction(self.root / "board.sqlite3") as conn:
            conn.execute("DROP TABLE IF EXISTS dispatch_delivery")
            conn.execute("UPDATE dispatches SET sends=?", (auto_run.MAX_SENDS,))
        no_history = Team()
        result = self.run_board(no_history)
        self.assertEqual(no_history.sent, [])
        self.assertEqual(result["pending_deliveries"][0]["state"], "unknown")
        observing = Team()
        observing.find_turn = Mock(side_effect=[
            {"status": "inProgress", "turn_id": "turn-1", "live": True}, PeerRPCError("disconnected")])
        result = self.run_board(observing)
        self.assertEqual(result["pending_deliveries"][0]["state"], "observed")
        recovered = Team()
        for wrong_id in ("other", None):
            recovered.turns[key] = dict(previous.turns[key], turn_id=wrong_id)
            self.assertEqual(self.run_board(recovered)["status"], "transport_error")
            self.assertEqual(recovered.sent, [])
        recovered.turns[key] = previous.turns[key]
        self.assertEqual(self.run_board(recovered)["status"], "completed")
        self.assertEqual(len(recovered.sent), 1)

    def test_unacknowledged_send_before_eof_blocks_duplicate_even_without_team_flag(self):
        first, second = (str(UUID(int=n)) for n in (100, 101))
        peer = PeerRPC(self.root, codex=sys.executable, inherit_permissions=True)
        self.addCleanup(peer.close)
        peer.roots.update((first, second))
        peer.start_root = Mock(side_effect=[first, second])
        peer.messages.put(_END_OF_STREAM)
        peer._send = Mock()
        peer.find_turn = Mock(return_value=None)
        listener = peer.dispatch_event = Mock()
        result = self.run_board(peer)
        self.assertEqual(result["status"], "transport_error")
        self.assertEqual(result["pending_deliveries"][0]["state"], "unknown")
        self.assertIs(peer.dispatch_event, listener)
        listener.assert_called_once_with(first, "sending", None)
        self.assertEqual(len([call for call in peer._send.call_args_list if call.args[0]["method"] == "turn/start"]), 1)
        resumed = Team()
        resumed.team_members = False
        resumed.inherit_permissions = True
        self.assertEqual(self.run_board(resumed)["status"], "transport_error")
        self.assertEqual(resumed.sent, [])
        self.assertEqual(self.rows(), [(1, "sent", 1)])
        marker = result["pending_deliveries"][0]["request_id"]
        resumed.turns[first, marker] = {"status": "completed", "output": auto.encode(work({"cross_route_context": []}))}
        self.assertEqual(self.run_board(resumed)["status"], "transport_error")
        self.assertEqual(resumed.sent, [])

    def test_stopped_or_unrecognized_history_cannot_implicitly_issue_a_new_attempt(self):
        previous = self.interrupt()
        for status in ("inProgress", "unsupported", None):
            with self.subTest(status=status):
                peer = Team()
                peer.turns[previous.sent[0]] = {"turn_id": "turn-1", "status": status, "live": False}
                self.assertEqual(self.run_board(peer)["status"], "transport_error")
                self.assertEqual(peer.sent, [])
                self.assertEqual(self.rows(), [(1, "sent", 1)])

    def test_first_id_survives_malformed_history_without_an_ack(self):
        previous = self.interrupt(hook=False)
        key = previous.sent[0]
        peer = Team()
        peer.turns[key] = {"turn_id": "turn-1", "status": None}
        self.assertEqual(self.run_board(peer)["status"], "transport_error")
        resumed = Team()
        resumed.turns[key] = dict(previous.turns[key], turn_id="different")
        self.assertEqual(self.run_board(resumed)["status"], "transport_error")
        self.assertEqual(resumed.sent, [])
        resumed.turns[key] = previous.turns[key]
        self.assertEqual(self.run_board(resumed)["status"], "completed")

    def test_verified_reply_survives_interruption_without_authorizing_a_changed_history(self):
        class Stop(Team):
            def run_turns(self, prompts, **options):
                outputs = super().run_turns(prompts, **options)
                for root, output in outputs.items():
                    self.dispatch_event(root, "verified", output)
                    self.dispatch_event(root, "verified", output)
                raise KeyboardInterrupt

        previous = Stop()
        with self.assertRaises(KeyboardInterrupt):
            self.run_board(previous)
        key = previous.sent[0]
        peer = Team()
        original = previous.turns[key]
        for status, output in (("completed", ""), ("completed", original["output"].replace("only", "changed")),
                               ("interrupted", ""), ("inProgress", "")):
            with self.subTest(status=status):
                peer.turns[key] = dict(original, status=status, output=output)
                self.assertEqual(self.run_board(peer)["status"], "transport_error")
                self.assertEqual(self.rows(), [(1, "sent", 1)])
                self.assertEqual(peer.sent, [])
        peer.turns[key] = original
        self.assertEqual(self.run_board(peer)["status"], "completed")
        self.assertEqual(len(peer.sent), 1)

    def test_same_batch_result_cannot_replace_verified_reply(self):
        class Drift(Team):
            def run_turns(self, prompts, **options):
                outputs = super().run_turns(prompts, **options)
                for root, output in outputs.items():
                    self.dispatch_event(root, "verified", output)
                    outputs[root] = output.replace("only", "changed")
                return outputs

        previous = Drift()
        self.assertEqual(self.run_board(previous)["status"], "transport_error")
        self.assertEqual(self.rows(), [(1, "sent", 1)])
        peer = Team()
        peer.turns.update(previous.turns)
        self.assertEqual(self.run_board(peer)["routes"][0]["result"], "only")

    def test_verified_before_ack_cannot_bind_an_unattributed_reply(self):
        assert_raises = self.assertRaises

        class Unbound(Team):
            def run_turns(self, prompts, **options):
                root = next(iter(prompts))
                self.dispatch_event(root, "sending", None)
                with assert_raises(auto_run.TransportFault):
                    self.dispatch_event(root, "verified", "unattributed")
                raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            self.run_board(Unbound())
        self.assertEqual(self.rows(), [(1, "sent", 1)])

    def test_duplicate_ack_is_idempotent_and_callback_cannot_outlive_the_batch(self):
        self.plan["routes"].append(route("next"))
        assert_raises = self.assertRaises

        class Stop(Team):
            def run_turns(self, prompts, **options):
                self.notify = self.dispatch_event
                self.first, self.other = prompts
                self.notify(self.first, "sending", None)
                for _ in range(2):
                    self.notify(self.first, "started", "turn-1")
                with assert_raises(auto_run.TransportFault):
                    self.notify(self.first, "sending", None)
                raise KeyboardInterrupt

        stopped = Stop()
        with self.assertRaises(KeyboardInterrupt):
            self.run_board(stopped)
        self.assertIsNone(stopped.dispatch_event)
        stopped.notify(stopped.other, "sending", None)
        self.assertEqual(self.rows(), [(1, "sent", 1), (2, "ready", 0)])
        with auto_run.transaction(self.root / "board.sqlite3", write=False) as conn:
            self.assertEqual([tuple(row) for row in conn.execute("SELECT * FROM dispatch_delivery")],
                             [(1, stopped.first, "turn-1", None, "started")])

    def test_other_turn_cannot_substitute_for_acknowledged_turn(self):
        previous = self.interrupt()
        key = previous.sent[0]
        peer = Team()
        peer.turns[key] = dict(previous.turns[key], turn_id="different")
        result = self.run_board(peer)
        self.assertEqual(result["status"], "transport_error")
        self.assertEqual(peer.sent, [])
        self.assertEqual(self.rows(), [(1, "sent", 1)])

    def test_partial_write_leaves_unsubmitted_sibling_ready_for_original_dispatch(self):
        self.plan["routes"].append(route("second"))

        class Stop(Team):
            def run_turns(self, prompts, **options):
                first, second = prompts
                self.unsent = second, prompts[second].splitlines()[0]
                super().run_turns({first: prompts[first]}, **options)
                raise PeerRPCError("Disconnected before sending the sibling")

        stopped = Stop()
        self.assertEqual(self.run_board(stopped)["status"], "transport_error")
        self.assertEqual(self.rows(), [(1, "applied", 1), (2, "ready", 0)])
        peer = Team()
        result = self.run_board(peer)
        self.assertEqual(result["status"], "completed", result["message"])
        self.assertEqual(peer.sent[0], stopped.unsent)
        self.assertEqual(len(peer.sent), 3)
        self.assertTrue(all(r["owner"] != r["reviewer"] for r in result["routes"]))


if __name__ == "__main__":
    unittest.main()
