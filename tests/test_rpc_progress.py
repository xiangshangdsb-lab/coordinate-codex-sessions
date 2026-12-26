from pathlib import Path
from queue import Empty
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import peer_interaction
from peer_rpc import PeerRPC, PeerRPCError, _END_OF_STREAM


class RPCProgress(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.directory = Path(folder.name) / "interactions"
        self.rpc = PeerRPC(Path(folder.name), codex=sys.executable, team_members=True,
                           register_v1_roots=False, interaction_dir=self.directory)
        self.rpc._send = Mock()
        self.now = 100.0
        clock = patch("peer_rpc.time")
        clock.start().monotonic.side_effect = lambda: self.now
        self.addCleanup(clock.stop)
        get = self.rpc.messages.get

        def receive(block=True, timeout=None):
            # Advance only the simulated RPC clock while waiting for the next poll.
            try:
                return get(block=False)
            except Empty:
                if block and timeout:
                    self.now += timeout
                raise

        self.rpc.messages.get = receive

    def start(self, root):
        rpc = self.rpc
        rpc.roots.add(root)
        rpc.rollout_paths[root] = root + ".jsonl"
        rpc.permissions[root] = {}
        rpc.messages.put({"id": len(rpc.roots), "result": {"turn": {"id": root + "-turn"}}})

    def finish(self, root):
        self.rpc.messages.put({"method": "turn/completed", "params": {
            "threadId": root, "turn": {
                "id": root + "-turn", "status": "completed",
                "items": [{"type": "agentMessage", "phase": "final_answer", "text": root + " result"}],
            },
        }})

    def verify_with(self, verify):
        self.rpc.host_permissions = Mock()
        self.rpc.host_permissions.parameters.return_value = {}
        self.rpc.host_permissions.verify_turn.side_effect = verify

    def test_sibling_progress_does_not_trigger_repeated_rollout_reads(self):
        reads = []

        def verify(path, root, turn):
            reads.append(root)
            return "busy" in reads

        self.verify_with(verify)
        self.start("waiting")
        self.finish("waiting")
        self.start("busy")
        for _ in range(128):
            self.rpc.messages.put({"method": "item/completed", "params": {
                "threadId": "busy", "turnId": "busy-turn",
                "item": {"type": "agentMessage", "phase": "commentary", "text": "working"},
            }})
        self.finish("busy")
        results = self.rpc.run_turns({"waiting": "inspect", "busy": "review"}, timeout=2)
        self.assertEqual(results, {"waiting": "waiting result", "busy": "busy result"})
        self.assertEqual(reads.count("waiting"), 2)
        self.assertEqual(reads.count("busy"), 1)
        self.assertEqual(self.rpc._send.call_count, 2)
        for root in results:
            self.assertEqual(self.rpc.permissions[root]["last_verified_turn_id"], root + "-turn")

    def test_disconnect_checks_pending_receipt_before_retry_interval(self):
        self.verify_with([False, True])
        self.start("waiting")
        self.finish("waiting")
        self.rpc.messages.put(_END_OF_STREAM)
        with self.assertRaises(PeerRPCError) as error:
            self.rpc.run_turns({"waiting": "inspect"}, timeout=2)
        self.assertEqual(error.exception.completed_replies, {"waiting": "waiting result"})
        self.assertEqual(self.rpc.host_permissions.verify_turn.call_count, 2)
        self.assertEqual(self.rpc._send.call_count, 1)

    def test_short_deadline_leaves_time_to_verify_buffered_receipt(self):
        self.verify_with([False, True])
        self.start("waiting")
        self.finish("waiting")
        self.assertEqual(self.rpc.run_turns({"waiting": "inspect"}, timeout=0.04),
                         {"waiting": "waiting result"})
        self.assertLess(self.now, 100.04)

    def test_duplicate_interaction_reuses_one_ticket_until_resolution(self):
        self.start("root")
        method = peer_interaction.USER_INPUT
        request = {"id": 7, "method": method, "params": {"questions": [], "threadId": "root"}}
        self.rpc.messages.put(request)
        self.rpc.messages.put({**request, "params": {"threadId": "root", "questions": []}})
        self.rpc.messages.put({"method": "serverRequest/resolved", "params": {"requestId": 7}})
        self.finish("root")
        self.assertEqual(self.rpc.run_turns({"root": "inspect"}), {"root": "root result"})
        self.assertEqual(peer_interaction.pending_requests(self.directory), [])
        self.assertEqual(self.rpc.approval_requests, {method: 1})
        self.assertEqual(self.rpc._send.call_count, 1)

    def test_conflicting_request_does_not_replace_existing_ticket(self):
        request = {"id": 7, "method": peer_interaction.PERMISSIONS,
                   "params": {"permissions": {"network": {"enabled": True}}}}
        self.rpc.messages.put(request)
        self.rpc._receive(101)
        original = peer_interaction.pending_requests(self.directory)
        for change in ({"method": peer_interaction.FILE_CHANGE}, {"method": "item/tool/call"},
                       {"params": {"permissions": {"network": {"enabled": 1}}}}):
            with self.subTest(change=change):
                self.rpc.messages.put({**request, **change})
                with self.assertRaisesRegex(PeerRPCError, "Conflicting"):
                    self.rpc._receive(101)
                self.assertEqual(peer_interaction.pending_requests(self.directory), original)
                self.rpc._send.assert_not_called()

    def test_reusing_a_resolved_id_requires_a_new_decision(self):
        request = {"id": 7, "method": peer_interaction.FILE_CHANGE, "params": {"itemId": "patch"}}
        self.rpc.messages.put(request)
        self.rpc._receive(101)
        first, = peer_interaction.pending_requests(self.directory)
        self.rpc.messages.put(request)
        self.rpc._receive(101)
        decision = {"decision": "accept"}
        peer_interaction.respond(self.directory, first["id"], decision)
        self.rpc.messages.put(request)
        self.rpc._receive(101)
        self.rpc._send.assert_called_once_with({"id": 7, "result": decision}, deadline=101)
        second, = peer_interaction.pending_requests(self.directory)
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(self.rpc.approval_requests, {peer_interaction.FILE_CHANGE: 2})

    def test_structured_approval_requires_the_offered_json_types(self):
        permissions = {"network": {"enabled": True, "ports": [1, 2]}}
        offered = {"allow": {"ports": [1, 2], "enabled": True}}
        for method, params, key, value, invalid in (
            (peer_interaction.PERMISSIONS, {"permissions": permissions}, "permissions", permissions,
             {"network": {"enabled": 1, "ports": [1, 2]}}),
            (peer_interaction.COMMAND, {"availableDecisions": [offered, "cancel"]}, "decision",
             {"allow": {"enabled": True, "ports": [1, 2]}}, {"allow": {"ports": [True, 2], "enabled": True}}),
        ):
            with self.subTest(method=method):
                ticket = peer_interaction.publish_request(self.directory, {"method": method, "params": params})
                with self.assertRaises(ValueError):
                    peer_interaction.respond(self.directory, ticket, {key: invalid})
                self.assertTrue(any(item["id"] == ticket for item in peer_interaction.pending_requests(self.directory)))
                peer_interaction.respond(self.directory, ticket, {key: value})

    def test_malformed_decision_list_cannot_be_treated_as_a_substring(self):
        ticket = peer_interaction.publish_request(self.directory, {
            "method": peer_interaction.COMMAND, "params": {"availableDecisions": "acceptForSession"}})
        with self.assertRaises(ValueError):
            peer_interaction.respond(self.directory, ticket, {"decision": "accept"})
