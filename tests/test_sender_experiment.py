"""Regression checks for isolated sender experiments, never installed with the runtime."""
from pathlib import Path
import sqlite3
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import measure_contention as probe
import test_board_pages

board = test_board_pages.board


class SyntheticSender(unittest.TestCase):
    setUp = test_board_pages.Pages.setUp
    call = test_board_pages.Pages.call
    tell = test_board_pages.Pages.tell

    def test_candidates_keep_per_message_commit_and_only_poll_before_begin(self):
        from unittest.mock import patch
        acquire = board._acquire
        seen = []

        def measure(conn, execute, sql, step, **kwargs):
            if sql == "BEGIN IMMEDIATE":
                seen.append((conn.in_transaction, step, conn.execute("PRAGMA busy_timeout").fetchone()[0]))
            return acquire(conn, execute, sql, step, **kwargs)

        with patch.object(board, "_acquire", measure):
            for mode in ("reuse", "poll", "yield", "gap"):
                with probe.experimental_writer(board, self.db, mode) as send:
                    send(actor="a", to="b", kind="evidence", body=mode)
            self.tell()
        self.assertEqual(seen, [(False, x, 10000) for x in (2000, 300, 2000, 2000, 2000)])

    def test_message_writer_commits_independently_and_rechecks_every_reply(self):
        with probe.experimental_writer(board, self.db, "gap") as send:
            one = send(actor="a", to="b", task="z", kind="evidence", body="原文\n🧪")
            self.assertEqual(board.read_page(self.db, "inbox", actor="b")["items"], [one])
            second = self.tell(to="c")
            two = send(actor="b", to="a", kind="review", body="OK", reply_to=one["id"])
            self.assertEqual(two["id"], second["id"] + 1)
            with self.assertRaises(board.BoardError):
                send(actor="b", to="a", kind="review", body="X", reply_to=second["id"])
        with self.assertRaises(board.BoardError):
            send(actor="a", to="b", kind="evidence", body="stale")
        self.assertEqual(self.tell()["id"], two["id"] + 1)

    def test_writer_never_retries_a_reported_commit_failure(self):
        from unittest.mock import patch
        connect = sqlite3.connect

        class Late(sqlite3.Connection):
            def __exit__(self, *args):
                super().__exit__(*args)
                raise sqlite3.OperationalError("after commit")

        with patch.object(sqlite3, "connect", lambda *a, **k: connect(*a, **k, factory=Late)):
            with probe.experimental_writer(board, self.db, "gap") as send:
                with self.assertRaisesRegex(sqlite3.OperationalError, "after commit"):
                    send(actor="a", to="b", kind="evidence", body="only once")
                with self.assertRaises(board.BoardError):
                    send(actor="a", to="b", kind="evidence", body="stale")
        self.assertEqual([x["body"] for x in self.call("inbox", "--actor", "b")["messages"]], ["only once"])
        self.assertEqual(self.tell()["id"], 2)


    def test_writer_fails_before_lock_on_permission_or_path_change(self):
        from unittest.mock import patch
        import os
        for change in ("permission", "replace"):
            with self.subTest(change=change), probe.experimental_writer(board, self.db, "gap") as send:
                with patch.object(board, "begin_write", side_effect=AssertionError("unexpected lock")):
                    if change == "permission":
                        if os.access in os.supports_effective_ids:
                            with patch.object(os, "access", return_value=False), self.assertRaises(board.BoardError):
                                send(actor="a", to="b", kind="evidence", body="denied")
                    else:
                        with patch.object(probe, "_writer_identity", return_value=None), self.assertRaises(board.BoardError):
                            send(actor="a", to="b", kind="evidence", body="wrong board")
        self.assertEqual(self.tell()["id"], 1)

    def test_writer_checks_storage_boundaries_on_real_connection(self):
        from unittest.mock import patch
        observed = []
        original = board.tell

        def record(conn, args):
            observed.append((conn.in_transaction, conn.execute("PRAGMA synchronous").fetchone()[0],
                             conn.execute("PRAGMA journal_mode").fetchone()[0]))
            return original(conn, args)

        with patch.object(board, "tell", record), probe.experimental_writer(board, self.db, "gap") as send:
            for n in range(3):
                send(actor="a", to="b", kind="evidence", body=str(n))
        self.assertEqual(observed, [(True, 2, "delete")] * 3)


    def test_writer_does_not_report_success_if_name_changes_during_write(self):
        from unittest.mock import patch
        original = board.tell
        changed = False
        identity = probe._writer_identity

        def replace(conn, args):
            nonlocal changed
            row = original(conn, args)
            changed = True
            return row

        with patch.object(board, "tell", replace), probe.experimental_writer(board, self.db, "gap") as send:
            with patch.object(probe, "_writer_identity", lambda path: None if changed else identity(path)):
                with self.assertRaises(board.BoardError):
                    send(actor="a", to="b", kind="evidence", body="interrupted")
        self.assertEqual(self.tell()["id"], 1)

    def test_reused_sends_yield_between_commits_without_holding_a_lock(self):
        from unittest.mock import patch
        import os
        seen = []

        def step(delay):
            seen.append((delay, self.tell()["id"]))

        clock = iter([1_000_000, 1_050_000, 2_000_000, 3_000_000, 4_000_000])
        with patch.object(board.time, "sleep", step), patch.object(board.time, "monotonic_ns", lambda: next(clock)):
            with probe.experimental_writer(board, self.db, "gap") as send:
                for n in range(3):
                    send(actor="a", to="b", kind="evidence", body=str(n))
        self.assertEqual(seen, [(0.0001, 2)] if os.access in os.supports_effective_ids else [])

    def test_without_access_revalidation_the_writer_reopens_for_every_message(self):
        from unittest.mock import patch
        import os
        with patch.object(os, "supports_effective_ids", set()), patch.object(board, "connect", wraps=board.connect) as opened:
            with probe.experimental_writer(board, self.db, "gap") as send:
                for n in range(2):
                    send(actor="a", to="b", kind="evidence", body=str(n))
            self.assertEqual(opened.call_count, 2)

    def test_experiment_rejects_an_unidentifiable_file(self):
        from unittest.mock import Mock
        path = Mock()
        path.stat.return_value.st_ino = 0
        with self.assertRaisesRegex(ValueError, "identity"):
            probe._writer_identity(path)
