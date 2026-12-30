"""Launch pacing must leave the existing RPC receiver and checkpoint live."""
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_rpc_fanout as fanout
import peer_interaction
from peer_rpc import PeerRPCError


class PressureDispatch(unittest.TestCase):
    def setUp(self):
        self.batch = fanout.Fanout()
        self.addCleanup(self.batch.doCleanups)
        self.batch.setUp()
        self.rpc = self.batch.rpc
        clock = self.batch.simulated_clock()
        clock.start()
        self.addCleanup(clock.stop)

    def test_setup_waits_before_submit(self):
        trace = []
        submit = self.rpc._submit

        def record(method, params, *, deadline):
            trace.append(("submit", method, deadline))
            return submit(method, params, deadline=deadline)

        def wait(method, deadline, pump):
            trace.append(("wait", method, deadline))
            self.batch.now += 0.25

        def send(message, *, deadline):
            self.rpc.messages.put(dict(id=message["id"], result={}))

        self.rpc.launch_gate = SimpleNamespace(wait=wait)
        self.rpc._submit = record
        self.rpc._send = send
        for method in ("thread/start", "thread/resume"):
            with self.subTest(method=method):
                trace.clear()
                cutoff = self.batch.now + 5
                self.rpc._request(method, {}, timeout=5)
                self.assertEqual(trace, [("wait", method, cutoff), ("submit", method, cutoff)])

    def test_slow_registration_does_not_release_the_following_launch_immediately(self):
        from launch_pressure import PressureGate
        gate = PressureGate(360 << 20, lambda: (800 << 20, 2500 << 20, 6000 << 20),
                            now=lambda: self.batch.now)
        self.rpc.launch_gate = gate
        times = []

        def send(message, *, deadline):
            times.append(self.batch.now)
            if len(times) == 1:
                self.batch.now += 3  # A delayed ACK is followed by startup work.
            self.rpc.messages.put(dict(id=message["id"], result={}))

        self.rpc._send = send
        self.rpc._request("thread/start", {})
        confirmed = self.batch.now
        self.rpc._request("thread/resume", {})
        self.assertGreater(times[1], confirmed)
        self.assertLess(times[1], confirmed + 4)

    def exercise_wave(self, *, expire):
        starts, waits, replies = [], [], {}
        events = self.batch.events
        expected = {"0": "answer-0", "1": "answer-1", "2": "answer-2"}

        def send(message, *, deadline):
            if "method" not in message:
                replies[message["id"]] = message["result"]
            elif message["method"] == "turn/start":
                root = message["params"]["threadId"]
                self.assertEqual(waits, starts + [root])
                starts.append(root)
                self.assertIn((root, "sending", None), events)
                self.rpc.messages.put(dict(id=message["id"], result=dict(
                    threadId=root, turn=dict(id="shared-id"))))
                if root == "2":
                    # Root 1 cannot finish until root 2 has been submitted.
                    self.batch.terminal(1)
                    self.batch.terminal(2)
            elif message["method"] == "thread/read":
                self.batch.send(message, deadline=deadline)
            else:
                self.assertEqual(message["method"], "turn/interrupt")

        def wait(method, deadline, pump):
            self.assertEqual((method, deadline), ("turn/start", 105.0))
            root = str(len(waits))
            self.assertEqual(starts, waits)
            self.assertNotIn((root, "sending", None), events)
            waits.append(root)
            if root == "0":
                return
            previous = starts[-1]
            wake = self.batch.now + 0.02
            pump(wake)
            self.assertIn((previous, "started", "shared-id"), events)
            if root == "1":
                return
            self.rpc.messages.put(dict(id="tool", method="item/tool/call", params=dict(
                threadId="0", tool="workspace_list", arguments={"path": "."})))
            self.rpc.messages.put(dict(id="grant", method=peer_interaction.PERMISSIONS,
                                       params=dict(threadId="0", permissions={})))
            self.batch.terminal(0)
            for _ in range(8):
                if ("0", "verified", "answer-0") in events:
                    break
                pump(self.batch.now + 0.02)
            self.assertTrue(replies["tool"]["success"])
            self.assertEqual(replies["grant"], {"permissions": {}, "scope": "turn"})
            self.assertEqual(self.batch.verified, ["0"])
            self.assertIn(("0", "verified", "answer-0"), events)
            self.assertFalse(any(r == "2" for r, _, _ in events))
            if expire:
                raise TimeoutError("launch pressure")

        self.rpc.launch_gate = SimpleNamespace(wait=wait)
        self.rpc._send = send
        self.rpc._bounded_io = lambda operation, *args, **kwargs: operation()
        with patch("peer_rpc.handle", return_value="entries"):
            if expire:
                with self.assertRaises(PeerRPCError) as caught:
                    self.batch.run_fanout(3)
                self.assertEqual(caught.exception.completed_replies, {"0": "answer-0"})
                self.assertEqual(starts, ["0", "1"])
                self.assertFalse(any(r == "2" for r, _, _ in events))
                self.assertNotIn("2", caught.exception.failed_turns)
            else:
                self.assertEqual(self.batch.run_fanout(3), expected)
                self.assertEqual(starts, list(expected))
                self.assertCountEqual(self.batch.verified, expected)
        self.assertEqual(waits, list(expected))

    def test_wait_services_siblings_before_next_launch(self):
        self.exercise_wave(expire=False)

    def test_timeout_preserves_verified_reply_without_marking_unsent_root(self):
        self.exercise_wave(expire=True)

    def test_disabled_gate_submits_whole_wave_before_any_ack(self):
        starts = []

        def send(message, *, deadline):
            if message["method"] == "turn/start":
                starts.append(message["params"]["threadId"])
                if len(starts) == 3:
                    for index in reversed(range(3)):
                        self.batch.ack(index)
                        self.batch.terminal(index)
            else:
                self.batch.send(message, deadline=deadline)

        self.rpc.launch_gate = None
        self.rpc._send = send
        self.assertEqual(self.batch.run_fanout(3), {str(i): f"answer-{i}" for i in range(3)})
        self.assertEqual(starts, ["0", "1", "2"])
