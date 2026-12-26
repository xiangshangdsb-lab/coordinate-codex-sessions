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

    def status_view(self, receipt, expected_code=0):
        write_json(self.path, receipt)
        before = self.path.read_bytes()
        args = ["bridge", "--workspace", str(self.root), "--run-dir", str(self.run_dir), "--status"]
        with patch.object(sys, "argv", args), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(bridge.main(), expected_code)
        self.assertEqual(self.path.read_bytes(), before)
        return json.loads(output.getvalue())

    def test_research_preview_flags_missing_tail_and_omitted_limits(self):
        for limits in (["check"] * 16 + ["must not deploy"], ["x" * 500 + " do not deploy"]):
            with self.subTest(count=len(limits)):
                receipt = dict(self.receipt, status="completed", conclusion="证" * 6000 + " hold",
                               limits=limits, result_file=str(self.child / "result.json"))
                view = self.status_view(receipt)
                self.assertEqual(view["truncated_fields"], ["conclusion", "limits"])
                self.assertEqual(view["limit_count"], len(limits))
                self.assertEqual(view["result_file"], receipt["result_file"])
                self.assertEqual(view["conclusion"], "证" * 6000)
                self.assertEqual(view["limits"], [item[:500] for item in limits[:16]])

    def test_edit_preview_reports_partial_evidence_and_file_list(self):
        changes = [{"path": str(i)} for i in range(33)]
        receipt = dict(self.receipt, mode="edit", status="applied", changed_files=changes,
                       evidence={"a": {"review": "x" * 600 + " verify separately", "approved": True}},
                       result_file=str(self.run_dir / "work" / "result.json"))
        view = self.status_view(receipt)
        self.assertEqual(view["truncated_fields"], ["evidence", "changed_files"])
        self.assertEqual(view["changed_file_count"], 33)
        self.assertEqual(view["changed_files"], changes[:32])
        self.assertIs(view["evidence"]["a"]["approved"], True)
        self.assertEqual(view["evidence"]["a"]["review"], "x" * 600)
        self.assertEqual(view["result_file"], receipt["result_file"])

    def test_complete_previews_keep_their_original_shape_at_limits(self):
        research = dict(self.receipt, status="completed", conclusion="证" * 6000, limits=["文" * 500] * 16)
        self.assertEqual(self.status_view(research), research)
        edit = dict(self.receipt, mode="edit", status="applied", changed_files=[{}] * 32,
                    evidence={"a": {"review": "x" * 600, "approved": False}})
        self.assertEqual(self.status_view(edit), dict(edit, changed_file_count=32))

    def test_long_child_error_survives_in_receipt_and_is_flagged_in_failed_preview(self):
        for mode in ("edit", "research"):
            for tail in ("", " Independent review rejected. Preserve original."):
                with self.subTest(mode=mode, tail=tail):
                    error = "检" * 4000 + tail
                    receipt = dict(self.receipt, mode=mode)
                    child = self.run_dir / "work" if mode == "edit" else self.child
                    result = {"status": "failed", "error": error}
                    if mode == "edit":
                        bridge.edit_receipt(receipt, child, result, 1)
                    else:
                        bridge.research_receipt(receipt, result, child / "result.json", child / "report.md", error)
                    view = self.status_view(receipt, 1)
                    self.assertEqual(view.get("truncated_fields", []), ["error"] if tail else [])
                    self.assertEqual(view["error"], error[:4000])
                    self.assertEqual(view["result_file"], str(child / "result.json"))
                    self.assertEqual(load(self.path)["error"], error)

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

    def test_bridge_input_error_is_bounded_and_flagged_until_new_progress(self):
        directory = self.root / "invalid"
        args = ["bridge", "--workspace", str(self.root), "--run-dir", str(directory)]
        with patch.object(sys, "argv", args), redirect_stdout(io.StringIO()) as output, \
                patch.object(sys, "stdin") as stream, patch.object(bridge, "start", side_effect=ValueError("x" * 4001)):
            stream.buffer.read.return_value = b"{}"
            self.assertEqual(bridge.main(), 1)
        view = json.loads(output.getvalue())
        self.assertEqual(view["error"], "x" * 4000)
        self.assertEqual(view["truncated_fields"], ["error"])
        self.assertNotIn("result_file", view)
        self.assertEqual(bridge.status(self.root, directory), view)
        with run_lock(directory):
            live = bridge.status(self.root, directory)
            self.assertNotIn("error", live)
            self.assertNotIn("truncated_fields", live)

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
