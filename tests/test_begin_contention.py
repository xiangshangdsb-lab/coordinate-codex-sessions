"""Only a busy BEGIN may wait again, within its initial lock budget."""
from contextlib import contextmanager
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import auto
import auto_run
import board


@contextmanager
def intercept(fail, timeout=10_000):
    """Raise at an exact acquisition point without relying on OS scheduling."""
    attempts, restored = [], []
    connect = sqlite3.connect

    class Probe(sqlite3.Connection):
        def before(self):
            attempts.append(super().execute("PRAGMA busy_timeout").fetchone()[0])
            code = fail(self, len(attempts))
            if code is not None:
                error = sqlite3.OperationalError("injected")
                error.sqlite_errorcode = code
                raise error

        def execute(self, sql, *args):
            if sql == "BEGIN IMMEDIATE":
                self.before()
            return super().execute(sql, *args)

        def executescript(self, sql):
            if sql.startswith("BEGIN IMMEDIATE;"):
                self.before()
            return super().executescript(sql)

        def __exit__(self, *args):
            restored.append(super().execute("PRAGMA busy_timeout").fetchone()[0])
            return super().__exit__(*args)

    def instrument(*args, **kwargs):
        db = connect(*args, factory=Probe, **kwargs)
        db.execute(f"PRAGMA busy_timeout={timeout}")
        return db

    with patch.object(sqlite3, "connect", instrument):
        yield attempts, restored


@unittest.skipUnless(hasattr(sqlite3, "SQLITE_BUSY"), "Requires SQLite error codes")
class BeginContention(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.db = self.folder / "board.sqlite3"
        self.db.touch()

    def test_manual_and_automatic_writers_restore_timeout_before_work(self):
        init = SimpleNamespace(command="init", db=self.db, action=board.init, acceptance="Check", goal="Check", lead="a")
        join = SimpleNamespace(command="join", db=self.db, action=board.join, actor="a", thread="fixture")

        def transaction():
            with auto_run.transaction(self.db) as conn:
                self.assertEqual(conn.execute("PRAGMA busy_timeout").fetchone()[0], 10_000)
                self.assertEqual(conn.execute("SELECT count(*) FROM events").fetchone()[0], 2)

        for run in (lambda: board.run(init), lambda: board.run(join), transaction):
            with intercept(lambda db, n: sqlite3.SQLITE_BUSY if n == 1 else None) as (attempts, restored):
                run()
                self.assertEqual(attempts, [2000, 3])
                self.assertEqual(restored, [10_000])

    def test_only_one_persistently_delayed_run_switches_to_shorter_admission(self):
        plan = auto.normalize(dict(goal="Check", acceptance="Check", routes=[
            dict(id="a", question="Check", deliverable="Evidence", acceptance="Check")]), self.folder)
        runner = auto_run.Run(plan, self.folder, object(), 60, 2, 0)
        other = auto_run.Run(plan, self.folder, object(), 60, 2, 0)

        def write(current, first, waited):
            with intercept(lambda db, n: sqlite3.SQLITE_BUSY if n == 1 else None) as (attempts, restored), \
                    patch.object(auto_run.time, "perf_counter", side_effect=[0, waited]):
                with current.write_transaction() as conn:
                    self.assertEqual(conn.execute("PRAGMA busy_timeout").fetchone()[0], 10_000)
                self.assertEqual(attempts, [first, 3])
                self.assertEqual(restored, [10_000])

        for _ in range(4):
            write(runner, 2000, 2.1)
        for _ in range(20):
            write(runner, 2000, .1)
        write(runner, 2000, 1.7)
        write(runner, 300, .001)
        write(other, 2000, .001)

        def after_begin(conn, _):
            sqlite3.Connection.execute(conn, "BEGIN IMMEDIATE")
            return sqlite3.SQLITE_BUSY

        with intercept(after_begin) as (attempts, restored), self.assertRaises(sqlite3.OperationalError):
            with runner.write_transaction():
                self.fail("Must not re-enter a transaction after BEGIN")
        self.assertEqual(attempts, [300])
        self.assertEqual(restored, [10_000])
        with intercept(lambda db, n: sqlite3.SQLITE_BUSY, timeout=800) as (attempts, restored), \
                patch.object(board, "time") as timer:
            timer.monotonic.side_effect = [0, .3, .8]
            with self.assertRaises(sqlite3.OperationalError), runner.write_transaction():
                self.fail("Must not run work beyond the lock budget")
        self.assertEqual(attempts, [300, 3])
        self.assertEqual(restored, [800])

    def test_setup_never_replays_schema_after_begin(self):
        plan = auto.normalize(dict(goal="Check", acceptance="Check", routes=[
            dict(id="a", question="Check", deliverable="Evidence", acceptance="Check")]), self.folder)
        runner = auto_run.Run(plan, self.folder, object(), 60, 2, 0)

        def after_begin(conn, _):
            sqlite3.Connection.execute(conn, "BEGIN IMMEDIATE")
            return sqlite3.SQLITE_BUSY

        with intercept(after_begin) as (attempts, restored), self.assertRaises(sqlite3.OperationalError):
            runner.setup()
        self.assertEqual(len(attempts), 1)
        self.assertEqual(restored, [10_000])
        with intercept(lambda db, n: sqlite3.SQLITE_BUSY if n == 1 else None) as (attempts, restored):
            runner.setup()
        self.assertEqual(attempts, [2000, 3])
        self.assertEqual(restored, [10_000])

    def test_deadline_short_budget_and_non_busy_errors_are_final(self):
        for code, budget in ((sqlite3.SQLITE_BUSY, 10_000), (sqlite3.SQLITE_BUSY, 50), (sqlite3.SQLITE_IOERR, 10_000)):
            with intercept(lambda db, n: code, budget) as (attempts, restored), patch.object(board, "time") as timer:
                timer.monotonic.side_effect = [0, 11]
                with self.assertRaises(sqlite3.OperationalError), auto_run.transaction(self.db):
                    self.fail("Acquisition unexpectedly succeeded")
            self.assertEqual(attempts, [min(budget, 2000)])
            self.assertEqual(restored, [budget])


if __name__ == "__main__":
    unittest.main()
