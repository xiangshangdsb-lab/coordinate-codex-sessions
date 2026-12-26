"""Post-receipt work may share a commit. Transport boundaries never may."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from test_dispatch_persistence import Peer, run
from test_research_reliability import route
import auto
import auto_run
import board


class BoardCost(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name).resolve()
        self.db = self.path / "board.sqlite3"

    def test_failed_second_application_preserves_both_durable_buffers(self):
        submit = board.submit
        calls = []

        def fail_after_write(conn, args):
            submit(conn, args)
            calls.append(args.task)
            if len(calls) == 2:
                raise sqlite3.OperationalError("simulated second submit failure")

        original = Peer(self.path)
        with patch.object(board, "submit", fail_after_write), self.assertRaises(sqlite3.OperationalError):
            run(self.path, original, pair=True)
        self.assertEqual(len(original.prompts), 2)
        with auto_run.transaction(self.db, write=False) as conn:
            self.assertEqual([r[0] for r in conn.execute("SELECT state FROM dispatches")], ["buffered"] * 2)
            self.assertEqual(conn.execute("SELECT count(*) FROM events WHERE kind='submit'").fetchone()[0], 0)
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM dispatch_delivery WHERE turn_id IS NOT NULL AND answer_sha256 IS NOT NULL"
            ).fetchone()[0], 2)
        resumed = Peer(self.path)
        result = run(self.path, resumed, pair=True)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(resumed.prompts), 2)
        self.assertTrue(all("submission" in item["context"] for item in resumed.prompts))

    def test_four_peer_batch_limits_commits_and_materialized_evidence_scans(self):
        plan = auto.normalize({"goal": "Compare", "acceptance": "Review",
                               "routes": [route(f"r{i}") for i in range(4)],
                               "peers": [{"alias": name} for name in "abcd"]}, self.path)
        original = board.connect
        commits = []
        scans = []

        def connect(*args, **kwargs):
            conn = original(*args, **kwargs)
            writes = []

            def trace(sql):
                text = sql.lstrip().upper()
                if text.startswith(("INSERT", "UPDATE", "DELETE")):
                    writes.append(text.split()[1:3])
                if text.startswith("COMMIT") and writes:
                    commits.append(writes.copy())
                    writes.clear()
                if text.startswith(("SELECT ID, TASK_ID, ATTEMPT, OUTPUT FROM DISPATCHES",
                                    "SELECT D.ID, D.TASK_ID, D.ATTEMPT, D.OUTPUT, T.STATE FROM TASKS")):
                    scans.append(1)

            conn.set_trace_callback(trace)
            return conn

        peer = Peer(self.path)
        with patch.object(board, "connect", connect):
            result = auto_run.run(plan, self.path, peer)
        self.assertEqual(result["status"], "completed", result["message"])
        self.assertEqual(len(peer.prompts), 8)
        # 8 each for sending, ACK, verification and durable buffering, plus
        # setup, joins, seed, schedule, application and completion.
        self.assertLessEqual(len(commits), 43)
        self.assertGreaterEqual(len(commits), 32)
        self.assertGreater(len(scans), 0)
        self.assertLessEqual(len(scans), 14)

    def test_ready_rows_always_contain_the_complete_prompt_at_insert(self):
        plan = auto.normalize({"goal": "Preserve" * 500 + "END-GOAL", "acceptance": "Review",
                               "routes": [route("one"), route("two")]}, self.path)
        runner = auto_run.Run(plan, self.path, Peer(self.path), 20, 2, 0)
        runner.setup()
        with auto_run.transaction(self.db) as conn:
            conn.execute("CREATE TRIGGER full_prompt AFTER INSERT ON dispatches "
                         "WHEN instr(NEW.prompt, 'END-GOAL')=0 "
                         "BEGIN SELECT RAISE(ABORT, 'missing prompt at insert'); END")
        self.assertEqual(runner.execute()["status"], "completed")
        with auto_run.transaction(self.db, write=False) as conn:
            rows = conn.execute("SELECT id, prompt FROM dispatches").fetchall()
            self.assertEqual(len(rows), 4)
            for key, prompt in rows:
                self.assertEqual(prompt.partition("\n")[0], runner.marker(key))

    def test_read_only_finish_probe_needs_no_reserved_write_lock(self):
        plan = auto.normalize({"goal": "Compare", "acceptance": "Review",
                               "routes": [route("one")]}, self.path)
        runner = auto_run.Run(plan, self.path, Peer(self.path), 5, 2, 0)
        runner.setup()
        runner.ensure_peers()
        runner.seed_tasks()
        original = board.connect

        def bounded(*args, **kwargs):
            conn = original(*args, **kwargs)
            conn.execute("PRAGMA busy_timeout=30")
            return conn

        with closing(sqlite3.connect(self.db)) as writer, patch.object(board, "connect", bounded):
            writer.execute("BEGIN IMMEDIATE")
            self.assertEqual(runner.finish_if_ready(), "active")


if __name__ == "__main__":
    unittest.main()
