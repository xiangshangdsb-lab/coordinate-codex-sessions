"""The sustained probe must fail on omission, duplication or an unrelated row."""
import sqlite3
import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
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
