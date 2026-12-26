"""Bound scheduling work without changing evidence order or review decisions."""
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from test_research_reliability import Host, review, route, work
import auto
import auto_run
import board


class ScheduleCost(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name).resolve()

    def test_schedule_does_not_sort_full_replies_in_a_temporary_table(self):
        # Dispatch order is the opposite of board order. A handoff between two
        # declared dependencies must still appear between them in both prompts.
        routes = [route("first", assignee="c"), route("middle", assignee="b"),
                  route("last", assignee="a"), route("target", ["first", "last"])]
        plan = auto.normalize(dict(goal="Check", acceptance="Verify", routes=routes,
                                   peers=[{"alias": a} for a in "abc"]), self.path)
        seen = []
        reads = set()
        original = board.connect

        def trace(sql):
            text = sql.upper()
            if text.startswith("SELECT") and "OUTPUT" in text and "TASKS" in text:
                reads.add(sql)

        def connect(*args, **kwargs):
            db = original(*args, **kwargs)
            db.set_trace_callback(trace)
            return db

        def answer(item):
            name, ctx = item["route"]["id"], item["context"]
            if name == "target":
                incoming = ctx["cross_route_context"]
                seen.append([entry["from_route"] for entry in incoming])
                for entry in incoming:
                    source = entry["from_route"]
                    if source == "middle":
                        self.assertEqual(entry["handoffs"][0]["route_id"], "target")
                        self.assertNotIn("findings", entry)
                    else:
                        self.assertEqual(entry["findings"], source * 1500)
            if "submission" in ctx:
                return review(ctx)
            return work(ctx, findings=name * 1500, handoffs=["target"] if name == "middle" else [])

        with patch.object(board, "connect", connect):
            result = auto_run.run(plan, self.path, Host(answer))
        self.assertEqual(result["status"], "completed", result["message"])
        self.assertEqual(seen, [["first", "middle", "last"]] * 2)
        self.assertTrue(reads)
        with auto_run.transaction(self.path / "board.sqlite3", write=False) as db:
            for sql in reads:
                details = [row[3] for row in db.execute("EXPLAIN QUERY PLAN " + sql)]
                self.assertFalse(any("TEMP B-TREE FOR ORDER BY" in d for d in details), details)

    def test_prior_work_is_not_repeatedly_decoded_for_every_fixed_assignment(self):
        # Count the materialized Unicode at the SQLite / application boundary.
        # A new assignment must not decode all earlier findings to check identity.
        names = [f"r{i}" for i in range(12)]
        plan = auto.normalize(dict(goal="Check", acceptance="Verify",
                                   routes=[route(n, assignee="b") for n in names],
                                   peers=[{"alias": a} for a in "abc"]), self.path)
        text = "原文 with quoted 🚩 evidence\n" * 180
        materialized = 0
        original = board.connect

        def read(cursor, values):
            nonlocal materialized
            row = sqlite3.Row(cursor, values)
            if "output" in row.keys() and isinstance(row["output"], str):
                materialized += row["output"].count(text[:8])
            return row

        def connect(*args, **kwargs):
            db = original(*args, **kwargs)
            db.row_factory = read
            return db

        def answer(item):
            name, ctx = item["route"]["id"], item["context"]
            if "submission" in ctx:
                self.assertEqual(ctx["submission"]["findings"], text + name)
                return review(ctx)
            return work(ctx, findings=text + name)

        with patch.object(board, "connect", connect):
            result = auto_run.run(plan, self.path, Host(answer))
        self.assertEqual(result["status"], "completed", result["message"])
        self.assertEqual([item["result"] for item in result["routes"]], [text + n for n in names])
        self.assertGreater(materialized, 0)
        # Each finding appears twice in the submission. Allow eight complete
        # copies per route for handoff, dispatch, application and final report.
        self.assertLessEqual(materialized, 8 * 2 * 180 * len(names))

    def test_retiring_one_job_invalidates_handoffs_before_the_next_send(self):
        routes = [route("base"), route("other"), route("first", ["base"], assignee="a"),
                  route("second", ["base"], assignee="b")]
        plan = auto.normalize(dict(goal="Verify", acceptance="Check", routes=routes,
                                   peers=[{"alias": a} for a in "abc"]), self.path)

        def answer(item):
            ctx = item["context"]
            return review(ctx) if "submission" in ctx else work(ctx)

        host = Host(answer)
        runner = auto_run.Run(plan, self.path, host, 60, 2, 0)
        runner.setup()
        peers = runner.ensure_peers()
        runner.seed_tasks()
        for _ in range(2):
            runner.dispatch(runner.schedule(), peers)
        pending = runner.schedule()
        self.assertEqual([j["task_id"] for j in pending], ["first", "second"])
        pending[0]["inputs"] = "{}"  # No longer covers the required base.
        host.prompts.clear()
        with auto_run.transaction(runner.db) as db:
            # Model another board change caused by retiring "first". The
            # second prompt is now missing a new handoff from "other".
            replacement = work({"cross_route_context": []}, handoffs=["second"])
            db.execute("CREATE TRIGGER new_evidence AFTER UPDATE OF state ON dispatches "
                       "WHEN NEW.state='obsolete' AND NEW.task_id='first' BEGIN "
                       "UPDATE dispatches SET output='" + auto_run.encode(replacement) + "' "
                       "WHERE task_id='other' AND stage='work'; END")
        runner.dispatch(pending, peers)
        self.assertEqual(host.prompts, [])
        with auto_run.transaction(runner.db, write=False) as db:
            self.assertEqual([r[0] for r in db.execute(
                "SELECT state FROM dispatches WHERE task_id IN ('first', 'second')")], ["obsolete"] * 2)

    def test_siblings_share_unchanged_graph_only_until_the_next_board_write(self):
        names = [f"leaf{i}" for i in range(6)]
        routes = [route("base"), route("hot", ["base"])]
        routes.extend(route(n, ["hot"], assignee=actor) for n, actor in zip(names, "abcdef"))
        routes.append(route("join", names))
        plan = auto.normalize(dict(goal="Check", acceptance="Verify", routes=routes,
                                   peers=[{"alias": a} for a in "abcdef"]), self.path)
        original = board.connect
        reads = []

        def connect(*args, **kwargs):
            db = original(*args, **kwargs)
            seen = set()

            def trace(sql):
                text = sql.upper()
                if text.startswith(("UPDATE", "INSERT", "DELETE", "BEGIN", "COMMIT")):
                    seen.clear()
                if text.startswith("SELECT") and "FROM DEPENDENCIES" in text and "WHERE" not in text:
                    reads.append(text in seen)
                    seen.add(text)

            db.set_trace_callback(trace)
            return db

        def answer(item):
            ctx = item["context"]
            self.assertCountEqual([e["findings"] for e in ctx["cross_route_context"]],
                                  item["route"]["depends"])
            if "submission" in ctx:
                return review(ctx)
            return work(ctx, findings=item["route"]["id"])

        peer = Host(answer)
        with patch.object(board, "connect", connect):
            result = auto_run.run(plan, self.path, peer)
        self.assertEqual(result["status"], "completed", result["message"])
        self.assertEqual(len(peer.prompts), len(routes) * 2)
        self.assertTrue(all(r["owner"] != r["reviewer"] for r in result["routes"]))
        self.assertTrue(reads)
        self.assertEqual(sum(reads), 0)

    def test_missing_work_body_cannot_reuse_cached_evidence(self):
        plan = auto.normalize(dict(goal="Check", acceptance="Verify",
                                   routes=[route("base"), route("next", ["base"])]), self.path)
        host = Host(lambda item: (review if "submission" in item["context"] else work)(item["context"]))
        runner = auto_run.Run(plan, self.path, host, 60, 2, 0)
        runner.setup()
        peers = runner.ensure_peers()
        runner.seed_tasks()
        for _ in range(2):
            runner.dispatch(runner.schedule(), peers)
        with auto_run.transaction(runner.db) as db:
            db.execute("UPDATE dispatches SET output=NULL WHERE stage='work'")
        with self.assertRaises(auto_run.AutoRunError):
            runner.schedule()
        self.assertEqual(len(host.prompts), 2)

    def test_empty_looking_corrupt_handoffs_must_not_count_as_no_recipients(self):
        import json

        plan = auto.normalize(dict(goal="Check", acceptance="Verify", routes=[route("solo")]), self.path)
        peer = Host(lambda item: (review if "submission" in item["context"] else work)(item["context"]))
        self.assertEqual(auto_run.run(plan, self.path, peer)["status"], "completed")
        db = self.path / "board.sqlite3"
        with auto_run.transaction(db, write=False) as conn:
            original = json.loads(conn.execute("SELECT output FROM dispatches WHERE stage='work'").fetchone()[0])
        for bad in (None, False, 0, {}, "", [{"route_id": "solo", "observation": "old", "implication": "self"}],
                    [{"route_id": "missing", "observation": "old", "implication": "misdirected"}]):
            with self.subTest(value=bad):
                with auto_run.transaction(db) as conn:
                    conn.execute("UPDATE dispatches SET output=? WHERE stage='work'",
                                 (auto_run.encode(dict(original, handoffs=bad)),))
                replay = Host(lambda _: self.fail("Replayed work"))
                with self.assertRaises(auto_run.AutoRunError):
                    auto_run.run(plan, self.path, replay)
                self.assertFalse(replay.prompts)


    def test_approval_must_cover_an_integer_source_version_not_a_lookalike(self):
        plan = auto.normalize(dict(goal="Check", acceptance="Verify",
                                   routes=[route("base"), route("child", ["base"])]), self.path)
        peer = Host(lambda item: (review if "submission" in item["context"] else work)(item["context"]))
        self.assertEqual(auto_run.run(plan, self.path, peer)["status"], "completed")
        db = self.path / "board.sqlite3"
        with auto_run.transaction(db, write=False) as conn:
            key, inputs = conn.execute("SELECT id,inputs FROM dispatches WHERE stage='review' "
                                       "AND task_id='child'").fetchone()
        self.assertEqual(inputs, '{"base":1}')
        for bad in ('{"base":true}', '{"base":1.0}', '{"base":2,"base":1}', '["base"]'):
            with self.subTest(inputs=bad):
                with auto_run.transaction(db) as conn:
                    conn.execute("UPDATE dispatches SET inputs=? WHERE id=?", (bad, key))
                replay = Host(lambda _: self.fail("Unexpected work"))
                result = auto_run.run(plan, self.path, replay)
                self.assertEqual(result["status"], "blocked")
                self.assertEqual(result["routes"][1]["disposition"], "unknown")
                self.assertFalse(replay.prompts)
