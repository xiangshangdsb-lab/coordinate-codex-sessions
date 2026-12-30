"""Workspace results can trigger overlapping large catalog reads on Windows."""

from collections import deque
from pathlib import Path
from queue import Empty
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from launch_pressure import PressureGate
from peer_rpc import PeerRPC, PeerRPCError


class WorkspaceReplies(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.rpc = PeerRPC(d.name, codex=sys.executable, team_members=True, inherit_permissions=True)
        self.addCleanup(self.rpc.close)
        self.rpc.roots.update(("a", "b", "c"))
        self.rpc.working_roots.update(self.rpc.roots)
        self.rpc._turn_events = deque()
        self.now = 40.
        self.sent = []
        self.memory = (560 << 20, 5600 << 20, 10000 << 20)
        self.rpc.launch_gate = PressureGate(360 << 20, lambda: self.memory, now=lambda: self.now)
        self.rpc._send = lambda msg, *, deadline: self.sent.append((msg["id"], self.now, deadline))
        self.rpc._bounded_io = lambda fn, *_args, **_kw: fn()
        clock = patch("peer_rpc.time")
        clock.start().monotonic.side_effect = lambda: self.now
        self.addCleanup(clock.stop)
        get = self.rpc.messages.get

        def receive(block=True, timeout=None):
            try:
                return get(block=False)
            except Empty:
                if block and timeout:
                    self.now += timeout
                raise

        self.rpc.messages.get = receive

    def request(self, root, ident):
        self.rpc.messages.put({"method": "item/tool/call", "id": ident, "params": {
            "threadId": root, "turnId": root + "-turn", "tool": "workspace_list", "arguments": {}}})
        self.rpc._receive(60)

    def until(self, count, deadline=60):
        for _ in range(500):
            if len(self.sent) == count:
                return
            self.rpc._receive(deadline, poll=True)
        self.fail("no progress")

    def test_distinct_roots_are_spread_without_holding_same_batch_or_approvals(self):
        self.request("a", "a1")
        self.request("a", "a2")
        self.request("b", "b1")
        self.request("c", "c1")
        self.rpc._forward_interaction = lambda event, deadline: self.sent.append((event["id"], self.now, deadline))
        self.rpc.messages.put({"method": "item/commandExecution/requestApproval", "id": 98, "params": {}})
        self.rpc._receive(60)
        self.until(5)
        self.assertEqual([k for k, _, _ in self.sent], ["a1", "a2", 98, "b1", "c1"])
        a, a2, approval, b, c = [t for _, t, _ in self.sent]
        self.assertEqual(a, a2)
        self.assertEqual(approval, a)
        self.assertLess(a, b)
        self.assertLess(b, c)
        self.assertLess(c, 48)

    def test_idle_non_polling_receive_wakes_to_deliver_and_keeps_original_deadline(self):
        self.request("a", 1)
        self.request("b", 2)
        with self.assertRaisesRegex(PeerRPCError, "timed out"):
            self.rpc._receive(45)
        self.assertEqual([i for i, _, _ in self.sent], [1, 2])
        self.assertTrue(40 < self.sent[1][1] < 45)
        self.assertEqual(self.sent[1][2], 45)
        self.assertAlmostEqual(self.now, 45)

    def test_no_reply_spacing_without_a_competing_root(self):
        self.rpc.roots = self.rpc.working_roots = {"a"}
        self.rpc.launch_gate.last = self.now
        self.request("a", "a1")
        self.assertEqual(self.sent, [("a1", 40., 60)])

    def test_unmanaged_and_small_hosts_return_immediately(self):
        self.rpc.launch_gate = None
        for root in ("a", "b", "c"):
            self.request(root, root)
        self.assertEqual(self.sent, [(k, 40, 60) for k in ("a", "b", "c")])

    def test_queued_terminal_event_beats_a_due_workspace_reply(self):
        self.request("a", 1)
        self.request("b", 2)
        self.rpc.messages.put({"method": "turn/completed", "params": {
            "threadId": "b", "turn": {"id": "b-turn", "status": "interrupted"}}})
        self.now += 3
        self.rpc._receive(60, poll=True)
        self.rpc._receive(60, poll=True)
        self.assertEqual([x[0] for x in self.sent], [1])
        self.assertIn(("b", "b-turn"), self.rpc.finished_turns)

    def test_a_cancelled_turn_never_receives_a_delayed_reply(self):
        self.request("a", 1)
        self.request("b", 2)
        self.rpc.finished_turns["b", "b-turn"] = {"id": "b-turn", "status": "interrupted"}
        self.now += 3
        self.rpc._receive(60, poll=True)
        self.assertEqual([x[0] for x in self.sent], [1])

    def test_queued_work_cannot_extend_a_short_deadline(self):
        self.request("a", 1)
        self.request("b", 2)
        with self.assertRaisesRegex(PeerRPCError, "timed out"):
            self.rpc._receive(40.1)
        self.assertAlmostEqual(self.now, 40.1)
        self.assertEqual([i for i, _, _ in self.sent], [1])
