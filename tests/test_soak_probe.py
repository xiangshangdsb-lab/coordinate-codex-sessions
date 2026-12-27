"""The sustained probe must fail on omission, duplication or an unrelated row."""
import sqlite3
import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import measure_soak as soak


class SoakProbe(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY, recipient TEXT, body TEXT)")
        self.db.executemany("INSERT INTO messages VALUES(?,?,?)",
                            [(i, "b" if i % 2 else "c", str(i)) for i in range(1, 8)])
        self.page = [dict(row) for row in self.db.execute(
            "SELECT * FROM messages WHERE recipient='b' AND id<=6 ORDER BY id DESC LIMIT 2")]

    def verify(self, items, cutoff=6, more=True):
        snapshot = soak.window(items, cutoff, more)
        soak.verify_windows(self.db, "inbox", 2, [snapshot])

    def test_only_the_actual_window_at_the_observed_cutoff_is_valid(self):
        self.verify(self.page)
        for items in (self.page[:1], self.page[::-1], self.page * 2,
                      [self.page[0], self.page[0]], [dict(self.page[0], recipient="c"), self.page[1]],
                      [dict(self.page[0], body="corrupt"), self.page[1]]):
            with self.subTest(items=items), self.assertRaises(ValueError):
                self.verify(items)
        with self.assertRaises(ValueError):
            self.verify(self.page, more=False)
        with self.assertRaises(ValueError):
            self.verify(self.page, cutoff=7)
        with self.assertRaises(ValueError):
            self.verify(self.page, cutoff=True)

    def test_read_cannot_go_backwards_or_reveal_a_token(self):
        before = soak.window(self.page, 5, True)
        after = soak.window(self.page, 6, True)
        with self.assertRaises(ValueError):
            soak.verify_windows(self.db, "inbox", 2, [after, before])
        with self.assertRaises(ValueError):
            soak.window([dict(self.page[0], token="secret")], 6, True)

    def test_null_cutoff_is_valid_only_for_a_completely_empty_window(self):
        self.assertEqual(soak.window([], None, False), soak.window([], 0, False))
        for rows, more in ((self.page, False), ([], True)):
            with self.assertRaises(ValueError):
                soak.window(rows, None, more)

    def test_contention_tail_attributes_each_slow_write_to_the_same_operation(self):
        from measure_contention import writer_tail
        rows = dict(write=[100] * 98 + [300, 400, 500], begin=[90] * 99 + [390, 3],
                    commit=[1] * 100 + [460], write_body=[1] * 101)
        self.assertEqual(writer_tail(rows), dict(n=2, begin=1, commit=1, write_body=0, other=0))
        rows["write_body"].pop()
        with self.assertRaises(ValueError):
            writer_tail(rows)

    def test_commit_attribution_keeps_the_real_runner_operation(self):
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from test_research_reliability import Host, route
        import auto
        import auto_run
        import measure_sqlite as probe

        with TemporaryDirectory() as tmp, patch.dict(probe.phases, clear=True), patch.dict(probe.totals, clear=True):
            folder = Path(tmp).resolve()
            plan = auto.normalize(dict(goal="Check", acceptance="Verify", routes=[route("one")]), folder)
            runner = auto_run.Run(plan, folder, Host(None), 60, 2, 0)
            runner.setup()
            runner.ensure_peers()
            with patch.object(sqlite3, "connect", probe.metered):
                runner.seed_tasks()
            self.assertEqual(probe.phases["seed_tasks"]["commit_dml"], 1)
            self.assertNotIn("write_transaction", probe.phases)

    @unittest.skipUnless(hasattr(sqlite3, "SQLITE_BUSY"), "Requires SQLite error codes")
    def test_admission_probe_separates_short_dispatch_from_readers_and_occupancy(self):
        from collections import Counter, defaultdict
        from contextlib import closing
        import board
        from measure_contention import meter

        samples = defaultdict(list)
        admissions = {}
        connect = meter("dispatch", samples, [], Counter(), admissions)
        with closing(connect(":memory:")) as conn, conn:
            board.begin_read(conn)
        self.assertEqual(admissions, {})
        for short in (False, True, True):
            with closing(connect(":memory:")) as conn, conn:
                board.begin_write(conn, dispatch=short)
                conn.execute("CREATE TABLE example (id)")
                conn.execute("INSERT INTO example VALUES(1)")
        self.assertEqual(admissions["short_begins"], 2)
        self.assertGreater(admissions["first_short_ns"], 0)
        self.assertEqual(samples["held"], [a + b for a, b in zip(samples["write_body"], samples["commit"])])
        self.assertEqual(len(samples["held"]), 3)

    def test_contention_exposure_distinguishes_preexisting_writes(self):
        from measure_contention import exposure
        rows = {"writer0": {"samples": {"write": [2, 4, 6]}, "progress": [4, 8, 18]},
                "writer1": {"samples": {}, "progress": []},
                "dispatch": {"progress": [6]}, "reader0": {"progress": [2]}}
        self.assertEqual(exposure(rows, 6), {"before": 1, "overlap": 1, "after": 1})
        self.assertEqual(exposure(rows, None), {"before": 3, "overlap": 0, "after": 0})

    def test_message_cost_probe_rejects_crossed_and_missing_evidence(self):
        from measure_message_io import verify_pair, message
        import json
        expected = message(4, 601)
        row = [5, expected.actor, expected.to, expected.task, expected.body]
        event = [expected.actor, expected.task, json.dumps({"recipient": expected.to, "message_id": 5})]
        verify_pair(expected, 5, row, event)
        for wrong in (None, [expected.actor, "unrelated", event[2]],
                      [expected.actor, expected.task, '{"message_id":6}']):
            with self.assertRaises(ValueError):
                verify_pair(expected, 5, row, wrong)
        for raw in ("true", "1.0", '501, "message_id":1'):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                verify_pair(expected, 1, [1, *row[1:]], [*event[:2],
                            '{"recipient":' + json.dumps(expected.to) + ',"message_id":' + raw + '}'])

    def test_trigger_trace_entries_do_not_inflate_committed_row_changes(self):
        from contextlib import closing
        from unittest.mock import patch
        import measure_sqlite as probe
        with patch.dict(probe.phases, clear=True), patch.dict(probe.totals, clear=True), \
                closing(probe.metered(":memory:")) as conn:
            conn.executescript("CREATE TABLE data(n INTEGER); INSERT INTO data VALUES(1); "
                               "CREATE TRIGGER guard BEFORE UPDATE ON data WHEN NEW.n<0 "
                               "BEGIN SELECT RAISE(ABORT,'negative'); END;")
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("UPDATE data SET n=2")
            with self.assertRaises(sqlite3.IntegrityError), conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("UPDATE data SET n=3")
                conn.execute("UPDATE data SET n=-1")
            self.assertEqual(conn.execute("SELECT n FROM data").fetchone()[0], 2)
            self.assertEqual(probe.totals["committed_row_changes"], 1)

    def test_read_polling_does_not_contaminate_writes_on_the_same_connection(self):
        from collections import Counter, defaultdict
        from contextlib import closing
        import board
        from measure_contention import meter
        samples, admissions = defaultdict(list), {}
        connect = meter("dispatch", samples, [], Counter(), admissions)
        with closing(connect(":memory:")) as db:
            with db:
                board.begin_read(db)
            with db:
                board.begin_write(db)
                db.execute("CREATE TABLE example (id)")
                db.execute("INSERT INTO example VALUES(1)")
            with db:
                board.begin_read(db)
        self.assertEqual(admissions, {})
        self.assertEqual(len(samples["begin"]), 1)
        self.assertEqual(len(samples["held"]), 1)
        self.assertEqual(len(samples["write"]), 1)
        self.assertEqual(len(samples["snapshot"]), 2)

    def test_progress_window_includes_final_silence_and_excludes_drain(self):
        self.assertEqual(soak.window_gap(10, 20, [11, 14, 91]), 6)
        self.assertEqual(soak.window_gap(10, 20, []), 10)
        self.assertEqual(soak.window_gap(10, 20, [19, 20]), 9)
