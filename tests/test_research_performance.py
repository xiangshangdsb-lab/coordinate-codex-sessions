"""Bound scheduling reads on a real board without timing or a live transport."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_research_reliability import Host, review, route, work
import auto
import auto_run
import board


class ScheduleReads(unittest.TestCase):
    def measure(self, count, chain):
        reads = 0
        connect = board.connect

        def trace(statement):
            nonlocal reads
            if statement.lstrip().upper().startswith(("SELECT", "WITH")):
                reads += 1

        def traced(*args, **kwargs):
            conn = connect(*args, **kwargs)
            conn.set_trace_callback(trace)
            return conn

        def answer(data):
            context = data["context"]
            name = data["route"]["id"]
            expected = data["route"]["depends"]
            incoming = context["cross_route_context"]
            self.assertEqual([item["from_route"] for item in incoming], expected)
            for item in incoming:
                self.assertEqual(item["review_state"], "accepted")
                self.assertEqual(item["findings"], item["from_route"])
            return review(context) if "submission" in context else work(context, findings=name)

        with tempfile.TemporaryDirectory() as tmp, patch.object(board, "connect", traced):
            path = Path(tmp)
            names = [f"r{i}" for i in range(count)]
            routes = [route(name, [names[i-1]] if chain and i else []) for i, name in enumerate(names)]
            plan = auto.normalize({"goal": "Compare", "acceptance": "Check", "routes": routes}, path)
            host = Host(answer)
            result = auto_run.run(plan, path, host, timeout_seconds=60)
            self.assertEqual(result["status"], "completed")
            self.assertEqual(len(host.prompts), 2 * count)
            self.assertEqual([row["id"] for row in result["routes"]], names)
            self.assertEqual(result["unresolved_handoffs"], [])
        return reads

    def test_doubling_independent_routes_does_not_quadruple_reads(self):
        self.assertLess(self.measure(32, False), 2.5 * self.measure(16, False))

    def test_doubling_chain_length_does_not_quadruple_reads(self):
        self.assertLess(self.measure(32, True), 2.5 * self.measure(16, True))

    def test_fresh_read_does_not_reuse_approval_for_another_attempt_or_newer_submission(self):
        def answer(data):
            context = data["context"]
            return review(context) if "submission" in context else work(context)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            routes = [route("base"), route("next", ["base"]), route("other")]
            plan = auto.normalize({"goal": "Compare", "acceptance": "Check", "routes": routes}, path)
            runner = auto_run.Run(plan, path, Host(answer), 60, 2, 1)
            self.assertEqual(runner.execute()["status"], "completed")
            with auto_run.transaction(runner.db) as conn:
                # Base now has an unreviewed newer candidate. The independent
                # route's old approval is for the wrong attempt altogether.
                conn.execute(
                    "INSERT INTO dispatches(task_id,attempt,stage,actor,state,prompt,inputs,output) "
                    "SELECT task_id,attempt,stage,actor,state,prompt,inputs,output FROM dispatches "
                    "WHERE task_id='base' AND stage='work'")
                conn.execute("UPDATE tasks SET attempt=attempt+1 WHERE id='other'")
            result = runner.report("completed", "Recheck")
            self.assertEqual(result["status"], "blocked")
            problems = {(row["target_route"], row.get("reason")) for row in result["unresolved_handoffs"]}
            self.assertEqual(problems, {("base", "current_candidate_not_approved"),
                                        ("next", "prerequisite_pending"),
                                        ("other", "current_candidate_not_approved")})

    def test_report_uses_reviewed_results_without_loading_archived_prompts(self):
        import sqlite3
        def answer(data):
            context = data["context"]
            return review(context) if "submission" in context else work(context)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            plan = auto.normalize({"goal": "Compare", "acceptance": "Verify",
                                   "routes": [route("one"), route("two")]}, path)
            runner = auto_run.Run(plan, path, Host(answer), 60, 2, 1)
            expected = runner.execute()
            connect = board.connect
            reads = []
            def observe(action, table, column, *_):
                if action == sqlite3.SQLITE_READ and table == "dispatches":
                    reads.append(column)
                return sqlite3.SQLITE_OK
            def traced(*args, **kwargs):
                db = connect(*args, **kwargs)
                db.set_authorizer(observe)
                return db
            with patch.object(board, "connect", traced):
                actual = runner.report("completed", "")
            self.assertEqual(actual["routes"], expected["routes"])
            self.assertEqual(actual["discussion"], expected["discussion"])
            self.assertIn("output", reads)
            self.assertNotIn("prompt", reads)

    def test_report_keeps_review_evidence_without_reading_unused_event_history(self):
        import sqlite3

        def answer(data):
            context = data["context"]
            return review(context) if "submission" in context else work(context)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            plan = auto.normalize({"goal": "Compare", "acceptance": "Verify",
                                   "routes": [route("one"), route("two", ["one"])]}, path)
            runner = auto_run.Run(plan, path, Host(answer), 60, 2, 1)
            expected = runner.execute()
            connect = board.connect

            def without_events(action, table, _column, *_):
                if action == sqlite3.SQLITE_READ and table == "events":
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            def guarded(*args, **kwargs):
                conn = connect(*args, **kwargs)
                conn.set_authorizer(without_events)
                return conn

            before = runner.db.read_bytes()
            with patch.object(board, "connect", guarded):
                actual = runner.report("completed", "")
            self.assertEqual(actual["routes"], expected["routes"])
            self.assertEqual(actual["discussion"], expected["discussion"])
            self.assertEqual(actual["unresolved_handoffs"], [])
            self.assertEqual(runner.db.read_bytes(), before)
