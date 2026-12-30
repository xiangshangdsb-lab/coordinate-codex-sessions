from pathlib import Path
import sys
import time
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from peer_rpc import PeerRPCError
from peer_readiness import check_ready


class ThreadMCPReady(unittest.TestCase):
    def check(self, *states):
        self.calls = []
        deadline = time.monotonic() + 1

        def request(method, params, timeout):
            self.assertEqual(method, "mcpServerStatus/list")
            self.assertEqual(params["serverName"], "comfy-cloud")
            self.assertEqual(params["detail"], "toolsAndAuthOnly")
            self.assertTrue(0 < timeout <= 1)
            root = params["threadId"]
            self.assertIn(root, ("one", "two"))
            row = dict(name="comfy-cloud", runtimeStatus="connected", authStatus="oAuth",
                       tools={"get_server_info": {"name": "get_server_info"}}, toolsError=None)
            if root == "two":
                row.update(states[min(self.calls.count(root), len(states) - 1)])
            self.calls.append(root)
            return {"data": [row], "nextCursor": None}

        rpc = Mock()
        rpc.responses = {}

        def submit(method, params, *, deadline):
            answer = request(method, params, deadline - time.monotonic())
            key = len(self.calls)
            rpc.responses[key] = answer
            return key

        rpc._submit.side_effect = submit
        rpc._result.side_effect = lambda key, method, deadline: rpc.responses.pop(key)
        check_ready(rpc, ["one", "two"], {"comfy-cloud": {"get_server_info"}}, deadline)

    def test_each_root_must_connect_even_with_cached_tools(self):
        self.check({"runtimeStatus": "starting"}, {})
        self.assertIn("one", self.calls)
        self.assertGreaterEqual(self.calls.count("two"), 2)

    def test_first_root_cannot_cover_invalid_second_root(self):
        for state in ({"runtimeStatus": "failed"}, {"authStatus": "notLoggedIn"},
                      {"tools": {}}, {"name": "other"},
                      {"tools": {"other": {"name": "other"}}}):
            with self.subTest(state=state):
                with self.assertRaises((PeerRPCError, ValueError)):
                    self.check(state)
                self.assertIn("two", self.calls)
