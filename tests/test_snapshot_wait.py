"""A delayed reader may wait for a snapshot, never replay its business reads."""
from contextlib import contextmanager
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import auto_run
import board


@contextmanager
def busy_reader(failure, budget=10000):
    original = sqlite3.connect
    events = []

    class Delayed(sqlite3.Connection):
        def execute(self, sql, *args):
            verb = sql.upper()
            if verb == "BEGIN" or verb == "PRAGMA SCHEMA_VERSION" or verb.startswith("SELECT"):
                timeout = super().execute("PRAGMA busy_timeout").fetchone()[0]
                events.append((verb, timeout))
                code = failure(verb, len(events))
                if code is not None:
                    error = sqlite3.OperationalError("snapshot unavailable")
                    error.sqlite_errorcode = code
                    raise error
            return super().execute(sql, *args)

    def open_db(*args, **kwargs):
        conn = original(*args, **kwargs, factory=Delayed)
        conn.execute(f"PRAGMA busy_timeout={budget}")
        return conn

    with patch.object(sqlite3, "connect", open_db):
        yield events


@unittest.skipUnless(hasattr(sqlite3, "SQLITE_BUSY"), "Requires SQLite error codes")
class SnapshotWait(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "board.sqlite3"
        self.command("init", "--lead", "a", "--goal", "Check", "--acceptance", "Test")
        self.command("join", "--actor", "a", "--thread", "00000000-0000-0000-0000-000000000001")

    def command(self, *argv):
        return board.run(board.parse(["--db", str(self.db), *argv]))

    def test_busy_before_snapshot_never_restarts_the_read_transaction(self):
        def snapshot():
            with auto_run.transaction(self.db, write=False) as db:
                return board.status(db, None)

        for load in (snapshot, lambda: self.command("status"), lambda: board.get_inbox(self.db, "a")):
            expected = load()
            with busy_reader(lambda sql, n: sqlite3.SQLITE_BUSY if n == 2 else None) as events:
                self.assertEqual(load(), expected)
            self.assertEqual(sum(sql == "BEGIN" for sql, _ in events), 1)
            # Leave ordinary short contention on native SQLite backoff.
            self.assertGreaterEqual(events[1][1], 200)
            self.assertLess(events[1][1], 500)
            self.assertLess(events[2][1], events[1][1])
            self.assertTrue(all(ms == 10000 for sql, ms in events if sql.startswith("SELECT")))

    def test_snapshots_never_even_request_lease_secrets(self):
        self.command("add", "--actor", "a", "--id", "one", "--question", "Q",
                     "--deliverable", "D", "--acceptance", "A")
        owner = self.command("claim", "--actor", "a", "--task", "one")
        self.assertTrue(owner.pop("token"))

        def authorize(op, table, field, *_):
            if op == sqlite3.SQLITE_READ and (table, field) == ("tasks", "token"):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        with auto_run.transaction(self.db, write=False) as conn:
            conn.set_authorizer(authorize)
            self.assertEqual(board.status(conn, None)["tasks"], [owner])

    def test_targeted_message_checks_existence_without_loading_unrelated_evidence(self):
        self.command("add", "--actor", "a", "--id", "one", "--question", "Q",
                     "--deliverable", "D", "--acceptance", "A")
        self.command("join", "--actor", "b", "--thread", "00000000-0000-0000-0000-000000000002")

        def authorize(op, table, field, *_):
            if op == sqlite3.SQLITE_READ and table == "tasks" and field != "id":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        original = board.connect

        def narrow(*args, **kwargs):
            db = original(*args, **kwargs)
            db.set_authorizer(authorize)
            return db

        with patch.object(board, "connect", narrow):
            args = ("tell", "--actor", "a", "--to", "b", "--kind", "evidence", "--body", "Note", "--task")
            self.assertEqual(self.command(*args, "one")["task_id"], "one")
            with self.assertRaises(board.BoardError) as error:
                self.command(*args, "missing")
            self.assertEqual(error.exception.code, "unknown_task")
        self.assertEqual(len(board.get_inbox(self.db, "b")["messages"]), 1)

    def test_a_named_claim_uses_the_task_index_and_keeps_assignment_checks(self):
        self.command("join", "--actor", "b", "--thread", "00000000-0000-0000-0000-000000000002")
        with auto_run.transaction(self.db) as conn:
            conn.executemany("INSERT INTO tasks (id,question,deliverable,acceptance,state,assignee) "
                             "VALUES (?, 'Q', 'D', 'A', 'ready','a')", [(f"r{i}",) for i in range(128)])
        with self.assertRaises(board.BoardError) as denied:
            self.command("claim", "--actor", "b", "--task", "r127")
        self.assertEqual(denied.exception.code, "task_unavailable")
        original = sqlite3.connect
        plans = []

        class Observed(sqlite3.Connection):
            def execute(self, sql, *args):
                if "select candidate.id" in sql.lower():
                    plans.append((sql, *args))
                return super().execute(sql, *args)

        def traced(*args, **kwargs):
            return original(*args, factory=Observed, **kwargs)

        with patch.object(sqlite3, "connect", traced):
            self.assertEqual(self.command("claim", "--actor", "a", "--task", "r127")["id"], "r127")
        self.assertEqual(len(plans), 1)
        with auto_run.transaction(self.db, write=False) as conn:
            steps = [r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + plans[0][0], plans[0][1])]
        self.assertTrue(any("SEARCH candidate" in item for item in steps), steps)
        self.assertEqual(self.command("claim", "--actor", "a")["id"], "r0")

    def test_application_busy_and_extended_errors_are_not_retried(self):
        for code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_IOERR, sqlite3.SQLITE_BUSY_SNAPSHOT):
            with self.subTest(code=code):
                with busy_reader(lambda sql, n: code if sql.startswith("SELECT") else None) as events:
                    with self.assertRaises(sqlite3.OperationalError):
                        self.command("status")
                self.assertEqual(sum(sql.startswith("SELECT") for sql, _ in events), 1)
                if code != sqlite3.SQLITE_BUSY:
                    with busy_reader(lambda sql, n: code if n == 2 else None) as events:
                        with self.assertRaises(sqlite3.OperationalError):
                            self.command("status")
                    self.assertEqual(len(events), 2)

    def test_snapshot_is_pinned_before_business_and_exits_with_original_timeout(self):
        from contextlib import closing

        with closing(sqlite3.connect(self.db, timeout=0)) as writer:
            with auto_run.transaction(self.db, write=False) as reader:
                writer.execute("UPDATE project SET goal='Changed'")
                with self.assertRaises(sqlite3.OperationalError) as failure:
                    writer.commit()
                self.assertEqual(failure.exception.sqlite_errorcode, sqlite3.SQLITE_BUSY)
                self.assertEqual(board.project(reader)["goal"], "Check")
                self.assertEqual(reader.execute("PRAGMA busy_timeout").fetchone()[0], 10000)
            writer.commit()
            self.assertEqual(self.command("status")["project"]["goal"], "Changed")

    def test_short_timeout_and_spent_deadline_do_not_restart_the_budget(self):
        for budget in (0, 2, 10000):
            with busy_reader(lambda sql, n: sqlite3.SQLITE_BUSY if n >= 2 else None, budget) as events:
                with patch.object(board, "time") as timer:
                    timer.monotonic.side_effect = [0, 12]
                    with self.assertRaises(sqlite3.OperationalError):
                        self.command("status")
                self.assertEqual(len(events), 2)
                self.assertLessEqual(events[-1][1], budget)


if __name__ == "__main__":
    unittest.main()
