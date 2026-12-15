import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from peer_rpc import PeerRPC


class NativeLifecycle(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.directory = Path(scratch.name)
        self.rpc = PeerRPC(self.directory, codex=sys.executable, team_members=True,
                           interaction_dir=self.directory / "interactions")
        self.root = str(uuid4())
        self.rpc.roots.add(self.root)
        self.rpc.messages.put({"id": 1, "result": {"turn": {"id": self.turn_id(self.root)}}})

    @staticmethod
    def turn_id(thread):
        return "turn-" + thread

    def collab(self, sender, receiver, tool="spawnAgent", state="running"):
        self.rpc.messages.put({"method": "item/completed", "params": {
            "threadId": sender, "turnId": self.turn_id(sender),
            "item": {
                "id": str(uuid4()), "type": "collabAgentToolCall", "tool": tool,
                "status": "completed", "senderThreadId": sender,
                "receiverThreadIds": [receiver],
                "agentsStates": {receiver: {"status": state, "message": None}},
            },
        }})

    def finish(self, thread, text):
        self.rpc.messages.put({"method": "turn/completed", "params": {
            "threadId": thread, "turn": {
                "id": self.turn_id(thread), "status": "completed",
                "items": [{"type": "agentMessage", "phase": "final_answer", "text": text}],
            },
        }})

    def run_root(self):
        self.finish(self.root, "root answer")
        with patch.object(self.rpc, "_send"):
            replies = self.rpc.run_turns({self.root: "Review the proposal"}, timeout=5)
        self.assertEqual(replies, {self.root: "root answer"})
        receipt = self.directory / "native-agents.json"
        self.assertTrue(receipt.is_file(), "Missing native agent receipt")
        return json.loads(receipt.read_text(encoding="utf-8"))["agents"]

    def test_descendant_turns_record_lineage_without_replacing_root_answer(self):
        child, grandchild, stranger, unrelated = (str(uuid4()) for _ in range(4))
        self.collab(self.root, child)
        self.collab(child, grandchild)
        self.collab(stranger, unrelated)
        self.finish(unrelated, "unrelated answer")
        self.finish(stranger, "stranger answer")
        self.finish(grandchild, "grandchild answer")
        self.finish(child, "child answer")
        agents = self.run_root()
        self.assertNotIn(stranger, agents)
        self.assertNotIn(unrelated, agents)
        for thread, parent in ((child, self.root), (grandchild, child)):
            with self.subTest(thread=thread):
                self.assertEqual(agents[thread]["parent"], parent)
                self.assertEqual(agents[thread]["root"], self.root)
                self.assertEqual(agents[thread]["status"], "completed")

    def activity(self, child, kind, sender=None):
        self.rpc.messages.put({"method": "item/completed", "params": {
            "threadId": sender or self.root, "turnId": self.turn_id(sender or self.root),
            "item": {"type": "subAgentActivity", "id": str(uuid4()), "kind": kind,
                     "agentThreadId": child, "agentPath": "/root/math",
                     "model": "gpt-6.3-astra", "reasoningEffort": "low"},
        }})

    def test_desktop_activity_and_empty_wait(self):
        child, stranger = str(uuid4()), str(uuid4())
        self.activity(child, "started")
        self.activity(stranger, "started", sender=str(uuid4()))
        self.activity(child, "completed")
        self.rpc.messages.put({"method": "item/completed", "params": {
            "threadId": self.root, "turnId": self.turn_id(self.root),
            "item": {"id": "call_wait", "type": "collabAgentToolCall", "tool": "wait",
                     "status": "completed", "senderThreadId": self.root,
                     "receiverThreadIds": [], "agentsStates": {}},
        }})
        agents = self.run_root()
        self.assertEqual(set(agents), {child})
        self.assertEqual(agents[child]["root"], self.root)
        self.assertEqual(agents[child]["status"], "completed")

    def test_activity_notification_does_not_erase_failed_turn(self):
        child = str(uuid4())
        self.activity(child, "started")
        self.rpc.messages.put({"method": "turn/completed", "params": {
            "threadId": child, "turn": {"id": "failed-turn", "status": "failed", "items": []}}})
        self.activity(child, "completed")
        self.assertEqual(self.run_root()[child]["status"], "failed")

    def test_desktop_interruption_is_not_success(self):
        child = str(uuid4())
        self.activity(child, "started")
        self.activity(child, "interrupted")
        self.activity(child, "completed")
        self.assertEqual(self.run_root()[child]["status"], "interrupted")

    def test_followup_cannot_settle_from_a_previous_turn(self):
        child = str(uuid4())
        self.activity(child, "started")
        self.activity(child, "completed")
        self.activity(child, "interacted")
        with patch.object(self.rpc, "_request", return_value={
                "data": [{"status": "completed", "id": "old", "items": []}] }):
            self.assertEqual(self.run_root()[child]["status"], "pending")

    def test_late_child_turn_is_collected_after_root(self):
        child = str(uuid4())
        self.activity(child, "started")
        self.finish(self.root, "root answer")
        self.finish(child, "late answer")
        with patch.object(self.rpc, "_send"):
            result = self.rpc.run_turns({self.root: "Review"}, timeout=5)
        self.assertEqual(result, {self.root: "root answer"})
        agents = json.loads((self.directory / "native-agents.json").read_text())["agents"]
        self.assertEqual(agents[child]["status"], "completed")

    def test_late_old_turn_cannot_finish_an_active_followup_across_restart(self):
        from native_agents import NativeAgents
        path = self.directory / "native-agents.json"
        child = str(uuid4())
        ledger = NativeAgents(path, {self.root})
        for index, kind in enumerate(("started", "completed", "started")):
            ledger.item(self.root, "parent", {"type": "subAgentActivity", "id": str(index),
                                              "kind": kind, "agentThreadId": child})
        old = {"id": "old", "status": "completed"}
        ledger.latest(child, old)
        ledger.latest(child, {"id": "new", "status": "inProgress"})
        ledger = NativeAgents(path, {self.root})
        ledger.turn(child, old)
        self.assertEqual(json.loads(path.read_text())["agents"][child]["status"], "pending")
        ledger.turn(child, {"id": "new", "status": "completed"})
        self.assertEqual(json.loads(path.read_text())["agents"][child]["status"], "completed")

    def test_transport_marks_interruption_separately_from_failure(self):
        from peer_rpc import PeerRPCError
        self.rpc.messages.put({"method": "turn/completed", "params": {
            "threadId": self.root,
            "turn": {"id": self.turn_id(self.root), "status": "interrupted", "items": []}}})
        with patch.object(self.rpc, "_send"), self.assertRaises(PeerRPCError) as caught:
            self.rpc.run_turns({self.root: "Review"}, timeout=5)
        self.assertIn(self.root, caught.exception.failed_turns)
        self.assertEqual(caught.exception.interrupted_turns, {self.root})

    def test_successful_wait_preserves_failed_agent_state(self):
        child = str(uuid4())
        self.collab(self.root, child)
        self.collab(self.root, child, tool="wait", state="failed")
        agents = self.run_root()
        self.assertEqual(agents[child]["status"], "failed")


if __name__ == "__main__":
    unittest.main()
