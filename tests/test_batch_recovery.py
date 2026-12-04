"""Behavior regressions for development and the App Server transport."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import develop
from peer_rpc import MissingPeerAnswers, PeerRPC, PeerRPCError


class Development(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.plan = {
            "goal": "Update both files",
            "tasks": [
                {"id": "one", "goal": "Update a", "files": ["a.txt"]},
                {"id": "two", "goal": "Update b", "files": ["b.txt"]},
            ],
        }
        self.a, self.b = str(uuid4()), str(uuid4())
        self.rpc = Mock()
        self.rpc.start_root.side_effect = [self.a, self.b]
        self.rpc.profiles = {}
        self.rpc.title_errors = {}

    def propose(self, path):
        return json.dumps({"outcome": "edit", "summary": "Update file",
                           "edits": [{"path": path, "before": "old", "after": "new"}]})

    def test_only_author_without_final_is_retried_then_both_are_reviewed(self):
        approved = json.dumps({"approved": True, "reason": "Independently checked"})
        self.rpc.run_turns.side_effect = [
            MissingPeerAnswers("one missing", {self.a: self.propose("a.txt")}),
            {self.b: self.propose("b.txt")},
            {self.a: approved, self.b: approved},
        ]
        result = {}
        actual = develop.collaborate(self.rpc, self.plan, {"a.txt": b"old", "b.txt": b"old"},
                                     self.root, time.monotonic() + 10, result, project="Fixture")
        self.assertEqual(actual, {"a.txt": b"new", "b.txt": b"new"})
        self.assertEqual([set(row.args[0]) for row in self.rpc.run_turns.call_args_list],
                         [{self.a, self.b}, {self.b}, {self.a, self.b}])
        self.assertTrue(all(worker["reviewer_thread_id"] != worker["thread_id"] for worker in result["workers"]))

    def test_real_transport_failure_is_not_retried_as_missing_final(self):
        verified = {self.a: self.propose("a.txt")}
        unverified = {self.b: {"turn_id": "turn-b", "reason": "proof unavailable", "text": self.propose("b.txt")}}
        self.rpc.run_turns.side_effect = PeerRPCError("protocol stream closed", completed_replies=verified,
                                                      unverified_replies=unverified)
        with self.assertRaisesRegex(PeerRPCError, "protocol stream closed"):
            develop.collaborate(self.rpc, self.plan, {"a.txt": b"old", "b.txt": b"old"},
                                self.root, time.monotonic() + 10, {}, project="Fixture")
        self.assertEqual(self.rpc.run_turns.call_count, 1)
        self.assertEqual(develop.load(next(self.root.glob("partial-authors-*.json"))), verified)
        self.assertEqual(develop.load(next(self.root.glob("unverified-authors-*.json"))), unverified)

    def test_declared_read_dependency_is_part_of_prewrite_and_cold_checks(self):
        run = self.root / "run"
        run.mkdir()
        ref = self.root / "contract.txt"
        ref.write_bytes(b"version-1")
        self.plan["tasks"][1]["read_files"] = ["contract.txt"]
        plan = develop.parse_plan(self.plan)
        baseline = develop.freeze(self.root, run, plan)
        self.assertEqual(baseline["contract.txt"], b"version-1")
        journal = {"phase": "reviewed", "attempted": 0, "workspace": str(self.root),
                   "baseline": {key: develop.sha(value) for key, value in baseline.items()}, "changes": []}
        develop.settle(self.root, run, journal)
        ref.write_bytes(b"version-2")
        with self.assertRaisesRegex(ValueError, "since changed.*contract"):
            develop.settle(self.root, run, develop.load(run / "transaction.json"))

    def test_cold_recovery_rejects_a_stale_independent_approval(self):
        run = self.root / "run"
        run.mkdir()
        (self.root / "a.txt").write_bytes(b"old")
        approved_hash = "2fa0e2263d84ba0ee600305510d19185c6df7a55da9af7d78db152b41358b896"
        candidate_hash = "b28dd3782ec00364eadc43cddcb888b9a8c2c3ebfdc7d59328a140d2e9f391f8"
        evidence = {role: {"approved": True, "round": 1, "candidate_sha256": approved_hash}
                    for role in ("one", "two")}
        develop.write_json(run / "reviews-1.json", evidence)
        develop.write_json(run / "progress.json", {"evidence": evidence, "workers": [
            {"task": "one", "thread_id": self.a, "reviewer_thread_id": self.b},
            {"task": "two", "thread_id": self.b, "reviewer_thread_id": self.a},
        ]})
        journal = {"phase": "reviewed", "attempted": 0, "workspace": str(self.root),
                   "candidate_sha256": candidate_hash, "baseline": {"a.txt": develop.sha(b"old")},
                   "changes": [{"path": "a.txt", "before": develop.encode(b"old"),
                                "after": develop.encode(b"new"), "nonce": uuid4().hex}]}
        with self.assertRaisesRegex(ValueError, "approval.*current candidate"):
            develop.settle(self.root, run, journal)
        self.assertEqual((self.root / "a.txt").read_bytes(), b"old")


class Transport(unittest.TestCase):
    def test_host_title_rejection_preserves_answer_and_leaves_a_retry_record(self):
        ident = str(uuid4())
        with tempfile.TemporaryDirectory() as home, patch.dict("os.environ", {"CODEX_HOME": home}):
            rpc = PeerRPC(Path.cwd(), codex=sys.executable, team_members=True)
            root = {"thread": {"id": ident, "sessionId": ident, "ephemeral": False},
                    "sandbox": {"type": "readOnly"}, "approvalPolicy": "never"}
            name_failure = {"code": -32603}
            for entry in (
                {"id": 1, "result": root},
                {"id": 2, "error": name_failure},
                {"id": 3, "result": {"turn": {"id": "t"}}},
                {"id": 4, "error": name_failure},
                {"id": 5, "error": name_failure},
                {"method": "turn/completed", "params": {"threadId": ident, "turn": {
                    "id": "t", "status": "completed",
                    "items": [{"type": "agentMessage", "text": "business output"}],
                }}},
            ):
                rpc.messages.put(entry)
            with patch.object(rpc, "_send"):
                rpc.start_root(title="Presenter")
                self.assertEqual(rpc.run_turns({ident: "Respond"}), {ident: "business output"})
            self.assertIn("thread/name/set", rpc.title_errors[ident])
            self.assertTrue(rpc._pending_title_path(ident).is_file())

    def test_blocked_stdin_obeys_total_deadline(self):
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(1.5)"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8",
        )
        self.addCleanup(child.wait, 3)
        self.addCleanup(child.kill)
        rpc = PeerRPC(Path.cwd(), codex=sys.executable, deadline=time.monotonic() + 0.15)
        rpc.process = child
        start = time.monotonic()
        try:
            with self.assertRaises(PeerRPCError):
                rpc._request("fixture", {"data": "x" * (1024 * 1024)})
        finally:
            rpc.close()
        self.assertLess(time.monotonic() - start, 0.9)

    def test_close_allows_graceful_host_cleanup_when_there_is_time(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "closed"
            child = subprocess.Popen(
                [sys.executable, "-c", "from pathlib import Path; import sys, time; "
                 "sys.stdin.read(); time.sleep(.5); Path(sys.argv[1]).write_text('done')", str(marker)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
            )
            rpc = PeerRPC(Path.cwd(), codex=sys.executable, deadline=time.monotonic() + 5)
            rpc.process = child
            rpc.close()
            self.assertTrue(marker.is_file(), "the owned host must get a chance to release session state")

    def test_host_permissions_are_inherited_in_v1_and_isolated_in_v2(self):
        ident = str(uuid4())
        permission = {"sandbox": {"type": "dangerFullAccess"}, "approvalPolicy": "on-request"}
        root = {"thread": {"id": ident, "sessionId": ident, "ephemeral": False}, **permission}
        rpc = PeerRPC(Path.cwd(), codex=sys.executable, team_members=True)
        rpc._request = Mock(return_value=root)
        self.assertEqual(rpc.start_root(), ident)
        self.assertEqual(rpc.resume_root(ident), ident)
        for call in rpc._request.call_args_list:
            self.assertNotIn("sandbox", call.args[1])
            self.assertNotIn("approvalPolicy", call.args[1])
        rpc.messages.put({"id": 1, "result": {"turn": {"id": "t"}}})
        rpc.finished_turns[ident, "t"] = {"status": "completed",
                                          "items": [{"type": "agentMessage", "text": "done"}]}
        with patch.object(rpc, "_send") as sent:
            self.assertEqual(rpc.run_turns({ident: "test"}), {ident: "done"})
        turn = sent.call_args.args[0]["params"]
        self.assertFalse({"sandboxPolicy", "approvalPolicy", "model", "effort"} & turn.keys())
        self.assertFalse({"apps", "hooks", "plugins", 'web_search="disabled"'} & set(rpc._cli_options))
        isolated = PeerRPC(Path.cwd(), codex=sys.executable)
        isolated._request = Mock(return_value=root)
        with self.assertRaisesRegex(PeerRPCError, "read-only"):
            isolated.start_root()


if __name__ == "__main__":
    unittest.main()
