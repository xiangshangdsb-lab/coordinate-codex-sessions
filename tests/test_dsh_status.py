"""Offline DSH status and response routing on real run directories."""

from contextlib import closing, redirect_stdout
import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import dsh_bridge as bridge
from auto import load, run_lock, write_json
from peer_interaction import MCP, publish_request


class StatusTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.run_dir = self.root / "run"
        self.child = self.run_dir / "analysis" / "one"
        self.child.mkdir(parents=True)
        self.path = self.run_dir / "receipt.json"
        self.receipt = {"run_id": self.run_dir.name, "workspace": str(self.root), "mode": "research",
                        "status": "running", "workers": []}
        write_json(self.path, self.receipt)
        write_json(self.child / "request.json", {"cwd": str(self.root), "team_members": True})

    def request(self, owner):
        return publish_request(owner / "interactions", {"method": MCP, "params": {"mode": "form"}})

    def answer(self, ticket):
        args = ["bridge", "--workspace", str(self.root), "--run-dir", str(self.run_dir), "--respond", ticket]
        output = io.StringIO()
        with io.TextIOWrapper(io.BytesIO(b'{"action":"decline"}')) as stream, \
                patch.object(sys, "argv", args), patch.object(sys, "stdin", stream), redirect_stdout(output):
            code = bridge.main()
        return code, json.loads(output.getvalue())["status"]

    def test_bridge_returns_only_phase_counts_and_its_own_requests(self):
        write_json(self.child / "progress.json", {"run_dir": str(self.child), "status": "running",
                                                "message": "private", "peers": [{"alias": "private"}]})
        with closing(sqlite3.connect(self.child / "board.sqlite3")) as db, db:
            db.execute("CREATE TABLE tasks(state TEXT)")
            db.executemany("INSERT INTO tasks VALUES (?)", [("active",), ("review",), ("review",), ("accepted",)])
        stale, live = self.request(self.child), self.request(self.run_dir)
        with run_lock(self.run_dir), run_lock(self.child):
            current = bridge.status(self.root, self.run_dir)
            request = load(self.run_dir / "interactions" / f"{live}.request.json")
            self.assertEqual(current, {**self.receipt, "phase": "running", "requests": [request],
                                       "route_counts": {"active": 1, "review": 2, "accepted": 1}})
            self.assertEqual(self.answer(stale), (1, "failed"))
            self.assertEqual(self.answer(live), (0, "submitted"))
        self.assertEqual(load(self.path), self.receipt)
        self.assertEqual(bridge.status(self.root, self.run_dir)["status"], "interrupted")

    def test_unavailable_progress_does_not_hide_requests(self):
        ticket = self.request(self.run_dir)
        with run_lock(self.run_dir):
            for progress in ({"status": "running", "run_dir": "another"}, {"status": "completed"},
                             {"status": "private"}, {"status": []}):
                write_json(self.child / "progress.json", progress)
                self.assertNotIn("phase", bridge.status(self.root, self.run_dir))
            write_json(self.child / "progress.json", {"status": "planning"})
            (self.child / "board.sqlite3").write_bytes(b"bad board")
            current = bridge.status(self.root, self.run_dir)
            self.assertEqual(current["status"], "running")
            self.assertEqual(current["requests"][0]["id"], ticket)

    def test_extra_requests_are_counted_and_visible_as_others_are_answered(self):
        tickets = sorted(self.request(self.run_dir) for _ in range(9))
        with run_lock(self.run_dir):
            current = bridge.status(self.root, self.run_dir)
            self.assertEqual([row["id"] for row in current["requests"]], tickets[:8])
            self.assertEqual(current["request_count"], 9)
            self.assertEqual(self.answer(tickets[0]), (0, "submitted"))
            remaining = bridge.status(self.root, self.run_dir)["requests"]
            self.assertEqual([row["id"] for row in remaining], tickets[1:])

    def test_manual_resume_uses_only_the_live_child_queue(self):
        previous = {**self.receipt, "status": "failed", "error": "stopped",
                    "result_file": str(self.child / "result.json")}
        write_json(self.path, previous)
        stale, live = self.request(self.run_dir), self.request(self.child)
        with run_lock(self.child):
            current = bridge.status(self.root, self.run_dir)
            self.assertEqual(current["status"], "running")
            self.assertNotIn("error", current)
            self.assertEqual([item["id"] for item in current["requests"]], [live])
            self.assertEqual(self.answer(stale), (1, "failed"))
            self.assertEqual(self.answer(live), (0, "submitted"))
            self.assertEqual(bridge.status(self.root, self.run_dir)["requests"], [])
            self.assertEqual(load(self.child / "interactions" / f"{live}.response.json"), {"action": "decline"})
        self.assertFalse((self.run_dir / "interactions" / f"{stale}.response.json").exists())
        self.assertEqual(bridge.status(self.root, self.run_dir), previous)
        self.assertEqual(load(self.path), previous)

    def test_resumed_child_must_match_the_workspace_and_recorded_result(self):
        ticket = self.request(self.child)
        with run_lock(self.child):
            for cwd, result in ((self.run_dir, self.child), (self.root, self.run_dir)):
                with self.subTest(cwd=cwd, result=result):
                    write_json(self.child / "request.json", {"cwd": str(cwd)})
                    write_json(self.path, {**self.receipt, "result_file": str(result / "result.json")})
                    self.assertEqual(bridge.status(self.root, self.run_dir)["status"], "interrupted")
                    self.assertEqual(self.answer(ticket), (1, "failed"))

    def test_ambiguous_child_is_never_selected_for_a_response(self):
        another = self.child.parent / "two"
        another.mkdir()
        write_json(another / "request.json", {"cwd": str(self.root)})
        ticket = self.request(self.child)
        with run_lock(self.child):
            self.assertEqual(bridge.status(self.root, self.run_dir)["status"], "interrupted")
            self.assertEqual(self.answer(ticket), (1, "failed"))

    def test_edit_transaction_recovery_never_reopens_old_requests(self):
        work = self.run_dir / "work"
        work.mkdir()
        write_json(self.path, {**self.receipt, "mode": "edit"})
        tickets = [self.request(self.run_dir), self.request(work)]
        with run_lock(work):
            current = bridge.status(self.root, self.run_dir)
            self.assertEqual(current["status"], "running")
            self.assertEqual(current["requests"], [])
            for ticket in tickets:
                self.assertEqual(self.answer(ticket), (1, "failed"))

    def test_edit_request_survives_an_unreadable_progress_file(self):
        work = self.run_dir / "work"
        work.mkdir()
        write_json(self.path, {**self.receipt, "mode": "edit"})
        (work / "progress.json").write_bytes(b"{")
        ticket = self.request(self.run_dir)
        with run_lock(self.run_dir):
            current = bridge.status(self.root, self.run_dir)
            self.assertEqual(current["requests"][0]["id"], ticket)
            self.assertEqual(self.answer(ticket), (0, "submitted"))

    def test_response_rechecks_run_after_reading_stdin(self):
        ticket = self.request(self.run_dir)
        with run_lock(self.run_dir):
            final = {**self.receipt, "status": "completed"}

            def finish(*args):
                write_json(self.path, final)
                return b'{"action":"decline"}'

            args = ["bridge", "--workspace", str(self.root), "--run-dir", str(self.run_dir), "--respond", ticket]
            with patch.object(sys, "argv", args), patch.object(sys, "stdin") as stream, redirect_stdout(io.StringIO()):
                stream.buffer.read.side_effect = finish
                self.assertEqual(bridge.main(), 1)
        self.assertFalse((self.run_dir / "interactions" / f"{ticket}.response.json").exists())


if __name__ == "__main__":
    unittest.main()
