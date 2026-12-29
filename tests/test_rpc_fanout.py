"""Exercise one RPC fan-out on the in-memory protocol, with no model or network."""
from pathlib import Path
from queue import Empty
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from develop_roots import DevelopmentRPC
from peer_rpc import PeerRPCError, _END_OF_STREAM


class CountReads(dict):
    """Measure routing work independently of host speed and thread scheduling."""

    reads = 0

    def get(self, *args):
        self.reads += 1
        return super().get(*args)

    def __contains__(self, key):
        self.reads += 1
        return super().__contains__(key)


class Fanout(unittest.TestCase):
    def setUp(self):
        self.rpc = DevelopmentRPC(Path.cwd(), codex=sys.executable, team_members=True, inherit_permissions=True)
        self.addCleanup(self.rpc.close)
        self.rpc.responses = CountReads()
        self.rpc.finished_turns = CountReads()
        self.rpc.host_permissions = SimpleNamespace(parameters=lambda **kw: {})
        self.verified = []
        self.events = []
        self.rpc.dispatch_event = lambda *event: self.events.append(event)

        def verify(key, path, deadline):
            self.assertEqual(path, key[0] + ".jsonl")
            self.assertEqual(key[1], "shared-id")
            self.verified.append(key[0])
            return True

        self.rpc._check_rollout_permissions = verify
        self.rpc._send = self.send
        self.lookups = {}

    def send(self, message, *, deadline):
        if message["method"] == "thread/read":
            root = message["params"]["threadId"]
            self.assertNotIn(root, self.lookups)
            self.lookups[root] = message["id"]
            self.rpc.messages.put(dict(id=message["id"], result=dict(thread=dict(path=root + ".jsonl"))))
        else:
            self.assertEqual(message["method"], "turn/start")

    def ack(self, index):
        self.rpc.messages.put(dict(id=index + 1, result=dict(threadId=str(index), turn=dict(id="shared-id"))))

    def terminal(self, index, answer=None):
        root = str(index)
        item = dict(type="agentMessage", phase="final_answer", text=answer or "answer-" + root)
        turn = dict(id="shared-id", status="completed", items=[item])
        self.rpc.messages.put(dict(method="turn/completed", params=dict(threadId=root, turn=turn)))

    def run_fanout(self, count):
        prompts = {str(i): "work" for i in range(count)}
        self.rpc.roots.update(prompts)
        return self.rpc.run_turns(prompts, timeout=5)

    def simulated_clock(self):
        self.now = 100.0
        get = self.rpc.messages.get

        def receive(block=True, timeout=None):
            try:
                return get(block=False)
            except Empty:
                if block and timeout:
                    self.now += timeout
                raise

        self.rpc.messages.get = receive
        return patch("peer_rpc.time", SimpleNamespace(monotonic=lambda: self.now))

    def test_reverse_acks_and_delayed_permission_lookups_route_only_matching_events(self):
        count = 128
        for i in reversed(range(count)):
            if i % 2 == 0:
                self.terminal(i)  # Completion before its ACK.
            self.ack(i)
            if i % 2:
                self.terminal(i)
        # All thread/read results stay queued behind the other assignments.
        for _ in range(count):
            self.rpc.messages.put(dict(method="item/completed", params=dict(
                threadId="0", turnId="shared-id", item=dict(type="reasoning"))))
        roots = [str(i) for i in range(count)]
        self.assertEqual(self.run_fanout(count), {r: "answer-" + r for r in roots})
        self.assertCountEqual(self.verified, roots)
        self.assertCountEqual(self.lookups, roots)
        for stage in ("sending", "started", "verified"):
            self.assertCountEqual([root for root, phase, _ in self.events if stage == phase], roots)
        self.assertFalse(self.rpc.responses)
        self.assertLess(self.rpc.responses.reads, count * 16)
        self.assertLess(self.rpc.finished_turns.reads, count * 16)

    def test_conflicting_completion_while_lookup_pending_quarantines_just_its_root(self):
        for i in range(3):
            self.ack(i)
            self.terminal(i)
        self.terminal(1, "conflict")
        # A pending lookup must not keep a terminal conflict waiting for timeout.
        with self.assertRaisesRegex(PeerRPCError, "Peer turns failed") as caught:
            self.run_fanout(3)
        self.assertEqual(set(caught.exception.failed_turns), {"1"})
        self.assertEqual(caught.exception.completed_replies, {"0": "answer-0", "2": "answer-2"})
        self.assertCountEqual(self.verified, ["0", "2"])
        self.assertFalse(self.rpc.responses)

    def conflict_without_lookup_reply(self, reroute):
        self.rpc._send = lambda *args, **kwargs: None
        self.ack(0)
        self.terminal(0)
        if reroute:
            self.rpc.messages.put(dict(method="model/rerouted", params=dict(threadId="0", turnId="shared-id")))
        else:
            self.terminal(0, "conflict")
        with self.simulated_clock(), self.assertRaisesRegex(PeerRPCError, "conflict") as caught:
            self.run_fanout(1)
        self.assertEqual(self.now, 100.0)
        self.assertFalse(caught.exception.completed_replies)
        self.assertFalse(self.verified)

    def test_late_reroute_wakes_pending_check_immediately(self):
        self.conflict_without_lookup_reply(True)

    def test_late_conflict_wakes_pending_check_immediately(self):
        self.conflict_without_lookup_reply(False)

    def test_path_and_context_retries_do_not_extend_a_sibling_cutoff(self):
        reads, attempts = [], []

        def send(message, *, deadline):
            if message["method"] == "thread/read":
                root = message["params"]["threadId"]
                reads.append(root)
                if root == "0":
                    thread = {} if reads.count(root) == 1 else dict(path="0.jsonl")
                    self.rpc.messages.put(dict(id=message["id"], result=dict(thread=thread)))

        def verify(key, path, deadline):
            attempts.append((key[0], path))
            return len(attempts) == 2

        self.rpc._send = send
        self.rpc._check_rollout_permissions = verify
        for i in range(2):
            self.ack(i)
            self.terminal(i)
        with self.simulated_clock(), self.assertRaisesRegex(PeerRPCError, "permissions") as caught:
            self.run_fanout(2)
        self.assertAlmostEqual(self.now, 103.0)
        self.assertEqual(reads, ["0", "1", "0"])
        self.assertEqual(attempts, [("0", "0.jsonl")] * 2)
        self.assertEqual(caught.exception.completed_replies, {"0": "answer-0"})
        self.assertEqual(set(caught.exception.unverified_replies), {"1"})

    def test_disconnect_drains_unbound_ack_and_late_conflict(self):
        self.rpc.rollout_paths = {str(i): f"{i}.jsonl" for i in range(4)}
        self.ack(0)
        self.terminal(0)
        self.terminal(2)
        self.terminal(1)
        self.rpc.messages.put(dict(id=4, error=dict(message="launch rejected")))
        self.ack(1)
        self.ack(2)
        self.terminal(2, "conflict")
        self.rpc.messages.put(_END_OF_STREAM)
        with self.assertRaisesRegex(PeerRPCError, "turn/start") as caught:
            self.run_fanout(4)
        self.assertEqual(caught.exception.completed_replies, {"0": "answer-0", "1": "answer-1"})
        self.assertEqual(set(caught.exception.failed_turns), {"2"})
        self.assertCountEqual(self.verified, ["0", "1"])
