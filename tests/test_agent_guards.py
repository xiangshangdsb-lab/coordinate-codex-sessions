import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from native_agents import NativeAgents


class AgentGuards(unittest.TestCase):
    def test_refresh_checks_entire_lineage_before_reading_turns(self):
        root, parent, child, stranger = (str(uuid4()) for _ in range(4))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "native-agents.json"
            ledger = NativeAgents(path, {root})
            for sender, target, kind in ((root, parent, "started"),
                                         (parent, child, "started"),
                                         (root, parent, "completed")):
                ledger.item(sender, "turn", {"type": "subAgentActivity", "kind": kind,
                                             "id": str(uuid4()), "agentThreadId": target})
            before = path.read_bytes()
            parents = {child: parent, parent: stranger}
            calls = []

            def request(method, params, timeout):
                thread = params["threadId"]
                calls.append((method, thread))
                if method == "thread/read":
                    return {"thread": {"id": thread, "parentThreadId": parents[thread]}}
                self.assertEqual((method, thread), ("thread/turns/list", child))
                return {"data": [{"id": "child-turn", "status": "completed"}]}

            rpc = Mock()
            rpc._request.side_effect = request
            reads = [("thread/read", child), ("thread/read", parent)]
            with self.assertRaisesRegex(ValueError, "lineage"):
                ledger.refresh(rpc, time.monotonic() + 5)
            self.assertEqual(calls, reads)
            self.assertEqual(ledger.agents[child]["status"], "pending")
            self.assertEqual(path.read_bytes(), before)

            parents[parent] = root
            calls.clear()
            ledger.refresh(rpc, time.monotonic() + 5)
            self.assertEqual(calls, reads + [("thread/turns/list", child)])
            row = NativeAgents(path, {root}).agents[child]
            self.assertEqual((row["status"], row["finished"]), ("completed", "child-turn"))


if __name__ == "__main__":
    unittest.main()
