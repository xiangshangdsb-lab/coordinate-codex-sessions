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
    def cold_history(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "native-agents.json"
        root, child, leaf = (str(uuid4()) for _ in range(3))

        def started(target):
            return {"type": "subAgentActivity", "kind": "started",
                    "id": str(uuid4()), "agentThreadId": target}

        NativeAgents(path, {root}).item(root, "root-turn", started(child))
        self.ledger = NativeAgents(path, {root})
        self.assertEqual(set(self.ledger.agents), {child})
        self.parents = {child: root, leaf: child}
        self.history = {
            child: {"threadId": child, "id": "child-turn", "status": "completed",
                    "items": [started(leaf)]},
            leaf: {"threadId": leaf, "id": "leaf-turn", "status": "failed", "items": []},
        }
        self.calls = []

        def request(method, params, timeout):
            thread = params["threadId"]
            self.calls.append((method, thread))
            if method == "thread/read":
                return {"thread": {"id": thread, "parentThreadId": self.parents[thread]}}
            self.assertEqual(method, "thread/turns/list")
            self.assertEqual(params["itemsView"], "full")
            self.assertEqual(params["sortDirection"], "desc")
            return {"data": [self.history[thread]]}

        self.rpc = Mock()
        self.rpc._request.side_effect = request
        return root, child, leaf

    def test_refresh_follows_started_in_completed_history_once(self):
        root, child, leaf = self.cold_history()
        self.ledger.refresh(self.rpc, time.monotonic() + 5)
        self.assertEqual(self.calls, [("thread/read", child), ("thread/turns/list", child),
                                      ("thread/read", leaf), ("thread/turns/list", leaf)])
        rows = NativeAgents(self.ledger.path, {root}).agents
        self.assertEqual(set(rows), {child, leaf})
        self.assertEqual((rows[child]["status"], rows[child]["finished"]),
                         ("completed", "child-turn"))
        self.assertEqual((rows[leaf]["parent"], rows[leaf]["root"]), (child, root))
        self.assertEqual((rows[leaf]["status"], rows[leaf]["finished"]),
                         ("failed", "leaf-turn"))

    def test_refresh_blocks_new_descendant_with_wrong_parent(self):
        root, child, leaf = self.cold_history()
        self.parents[leaf] = root
        with self.assertRaisesRegex(ValueError, "lineage"):
            self.ledger.refresh(self.rpc, time.monotonic() + 5)
        self.assertEqual(self.calls, [("thread/read", child), ("thread/turns/list", child),
                                      ("thread/read", leaf)])
        for rows in (self.ledger.agents, NativeAgents(self.ledger.path, {root}).agents):
            self.assertEqual(rows[leaf]["status"], "pending")
            self.assertNotIn("finished", rows[leaf])

    def test_terminal_activity_in_discovered_history_cannot_bypass_lineage(self):
        root, child, leaf = self.cold_history()
        self.parents[leaf] = root
        self.history[child]["items"].append({"type": "subAgentActivity", "kind": "completed",
                                              "agentThreadId": leaf, "id": "same-page"})
        with self.assertRaisesRegex(ValueError, "lineage"):
            self.ledger.refresh(self.rpc, time.monotonic() + 5)
        self.assertIn(("thread/read", leaf), self.calls)
        self.assertNotIn(("thread/turns/list", leaf), self.calls)
        saved = NativeAgents(self.ledger.path, {root}).agents
        self.assertEqual(saved[leaf]["status"], "pending")

    def test_completed_activity_does_not_hide_a_deeper_descendant(self):
        root, child, leaf = self.cold_history()
        last = str(uuid4())
        self.history[child]["items"].append({"type": "subAgentActivity", "kind": "completed",
                                              "agentThreadId": leaf, "id": "terminal"})
        self.history[leaf] = {"id": "branch", "status": "completed", "items": [
            {"type": "subAgentActivity", "kind": "started", "agentThreadId": last, "id": "start-last"}]}
        self.parents[last] = leaf
        self.history[last] = {"id": "final", "status": "failed", "items": []}
        self.ledger.refresh(self.rpc, time.monotonic() + 5)
        rows = NativeAgents(self.ledger.path, {root}).agents
        self.assertIn(last, rows)
        self.assertEqual((rows[last]["parent"], rows[last]["root"], rows[last]["status"]),
                         (leaf, root, "failed"))

    def test_refresh_rejects_a_foreign_page_even_if_turn_omits_thread_id(self):
        root, child, leaf = self.cold_history()
        original = self.rpc._request.side_effect
        del self.history[child]["threadId"]

        def request(method, params, timeout):
            page = original(method, params, timeout)
            if method == "thread/turns/list":
                page["threadId"] = root
            return page

        self.rpc._request.side_effect = request
        with self.assertRaisesRegex(ValueError, "thread"):
            self.ledger.refresh(self.rpc, time.monotonic() + 5)
        saved = NativeAgents(self.ledger.path, {root}).agents
        self.assertEqual(saved[child]["status"], "pending")
        self.assertNotIn(leaf, saved)

    def test_refresh_cannot_finish_child_from_another_threads_turn(self):
        root, child, leaf = self.cold_history()
        self.history[child]["threadId"] = root
        try:
            self.ledger.refresh(self.rpc, time.monotonic() + 5)
        except ValueError:
            pass
        self.assertEqual(self.calls, [("thread/read", child), ("thread/turns/list", child)])
        for rows in (self.ledger.agents, NativeAgents(self.ledger.path, {root}).agents):
            self.assertEqual(rows[child]["status"], "pending")
            self.assertNotIn("finished", rows[child])
            self.assertNotIn(leaf, rows)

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
