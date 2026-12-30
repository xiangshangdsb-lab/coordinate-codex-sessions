"""A missing Desktop notification must not leave a verified member unread."""

import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from peer_rpc import PeerRPC, PeerRPCError


class MissingMemberNotice(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root, self.parent, self.turn = (str(uuid4()) for _ in range(3))
        env = patch.dict(os.environ, CODEX_THREAD_ID=self.parent, CODEX_TEAM_KEEP_NOTIFICATIONS="0")
        env.start()
        self.addCleanup(env.stop)
        self.rpc = PeerRPC(folder.name, codex=sys.executable, team_members=True, inherit_permissions=True)
        self.addCleanup(self.rpc.close)
        self.rpc.roots.add(self.root)
        self.rpc.permissions[self.root] = {"source": "coordinator_turn"}
        self.rpc.rollout_paths[self.root] = "verified.jsonl"
        self.rpc.host_permissions = Mock(source="coordinator_turn")
        self.rpc.host_permissions.parameters.return_value = {}
        self.rpc.host_permissions.verify_turn.return_value = True
        self.rpc._send = self.send
        self.sent = []
        self.changes = []
        self.status = "idle"
        self.row = self.root
        self.position = {"type": "turn", "turnId": self.turn}
        self.revision = "first"
        self.latest = {"id": self.turn, "threadId": self.root, "status": "completed"}
        self.conflict = False
        self.failed_method = None
        self.extra = []

    def send(self, msg, *, deadline):
        method, params = msg["method"], msg["params"]
        self.assertEqual(params["threadId"], self.root)
        self.sent.append(method)
        if method == self.failed_method:
            raise PeerRPCError("optional lookup unavailable")
        if method == "turn/start":
            self.rpc.messages.put({"id": msg["id"], "result": {"turn": {"id": self.turn}}})
            self.rpc.messages.put({"method": "turn/completed", "params": {
                "threadId": self.root, "turn": {**self.latest, "id": self.turn, "threadId": self.root,
                    "status": "completed", "items": [
                        {"type": "agentMessage", "phase": "final_answer", "text": "verified"}]}}})
            for event in self.extra:
                self.rpc.messages.put(event)
            return
        if method == "thread/read":
            self.assertIs(params.get("includeTurns"), False)
            result = {"thread": {"id": self.row, "sessionId": self.row, "status": {"type": self.status}},
                      "readState": {"revision": self.revision, "firstUnread": self.position}}
        elif method == "thread/turns/list":
            self.assertEqual(params, {"threadId": self.root, "limit": 1, "sortDirection": "desc",
                                      "itemsView": "notLoaded"})
            result = {"data": [self.latest]}
        elif method == "thread/readState/update":
            self.changes.append(params)
            if self.conflict:
                self.rpc.messages.put({"id": msg["id"], "error": {"code": -32600}})
                return
            result = {"readState": {"revision": "after", "firstUnread": None}}
        else:
            self.fail("Unexpected method " + method)
        self.rpc.messages.put({"id": msg["id"], "result": result})

    def complete(self):
        self.assertEqual(self.rpc.run_turns({self.root: "inspect"}, timeout=2), {self.root: "verified"})

    def test_missing_notice_checks_the_exact_last_turn(self):
        self.complete()
        self.assertEqual(self.changes, [{"threadId": self.root, "expectedRevision": "first",
                                         "operation": {"type": "read"}}])
        self.assertEqual(self.sent, ["turn/start", "thread/read", "thread/turns/list", "thread/readState/update"])
        self.assertEqual(self.rpc.notices.status[self.root, self.turn], "read")
        self.assertFalse(self.rpc.responses)

    def test_newer_turn_does_not_get_swept_up_with_the_previous_result(self):
        self.latest["id"] = "newer"
        self.complete()
        self.assertIn("thread/turns/list", self.sent)
        self.assertFalse(self.changes)

    def test_manual_unread_is_preserved(self):
        self.position = {"type": "threadStart"}
        self.complete()
        self.assertFalse(self.changes)

    def test_earlier_unread_is_preserved(self):
        self.position["turnId"] = "earlier"
        self.complete()
        self.assertFalse(self.changes)

    def test_missing_coordinator_id_does_not_request_a_thread_wide_receipt(self):
        with patch.dict(os.environ, CODEX_THREAD_ID=""):
            self.complete()
        self.assertEqual(self.sent, ["turn/start"])
        self.assertFalse(self.changes)

    def test_foreign_row_cannot_acknowledge_this_turn(self):
        self.row = self.parent
        self.complete()
        self.assertFalse(self.changes)

    def test_active_worker_is_preserved(self):
        self.status = "active"
        self.complete()
        self.assertFalse(self.changes)

    def test_conflict_cannot_be_retried_at_a_new_revision(self):
        self.conflict = True
        self.complete()
        self.assertEqual(len(self.changes), 1)
        self.assertEqual(self.rpc.notices.status[self.root, self.turn], "unconfirmed")

    def test_unavailable_optional_metadata_cannot_fail_the_job(self):
        self.failed_method = "thread/read"
        self.complete()
        self.assertFalse(self.changes)

    def test_unsupported_entry_makes_no_requests(self):
        self.rpc.managed_v1 = False
        self.complete()
        self.assertEqual(self.sent, ["turn/start"])

    def test_new_activity_blocks_a_late_notice_for_the_preceding_turn(self):
        self.extra = [{"method": "turn/started", "params": {
            "threadId": self.root, "turn": {"id": "new", "status": "inProgress"}}},
            {"method": "thread/readState/changed", "params": {
                "threadId": self.root, "readState": {"firstUnread": self.position, "revision": "later"}}}]
        self.complete()
        self.assertFalse(self.changes)

    def test_receipt_without_a_read_position_is_not_proof(self):
        current = self.rpc.notices
        key = self.root, self.turn
        current.pending[20] = key
        self.assertTrue(current.accept({"id": 20, "result": {"readState": {"revision": "new"}}}))
        self.assertEqual(current.status[key], "unconfirmed")

    def test_queued_call_is_not_executed_or_lost(self):
        call = {"id": 89, "method": "item/tool/call", "params": {"threadId": self.root}}
        self.extra = [call]
        self.complete()
        self.assertEqual(self.sent, ["turn/start"])
        self.assertEqual(self.rpc.messages.get_nowait(), call)

    def test_expired_deadline_sends_nothing(self):
        self.rpc.notices.verified[self.root, self.turn] = "verified"
        self.rpc._finish_member_receipts(time.monotonic() - 1)
        self.assertFalse(self.sent)
