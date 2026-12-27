"""Public bounded-reading contract. No page may require a lock across calls."""
from contextlib import closing
from functools import lru_cache
from pathlib import Path
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from uuid import UUID

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import board


@lru_cache(maxsize=1)
def page_seed():
    # Cache bytes only. Never share an open connection, cursor or lease.
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "board.sqlite3"

        def call(*args):
            return board.run(board.parse(["--db", str(path), *args]))

        call("init", "--lead", "a", "--goal", "Source", "--acceptance", "All evidence")
        for i, actor in enumerate("abc"):
            call("join", "--actor", actor, "--thread", str(UUID(int=i + 1)))
        for name in ("z", "a", "z1"):
            call("add", "--id", name, "--actor", "a", "--question", name,
                 "--deliverable", "result", "--acceptance", "verify", "--resource", "test",
                 *(("--depends", "z") if name == "a" else ()))

        with closing(board.connect(path, "ro")) as db:
            if db.execute("PRAGMA journal_mode").fetchone()[0] != "delete" or db.execute(
                    "SELECT 1 FROM tasks WHERE token IS NOT NULL OR attempt != 0").fetchone():
                raise AssertionError("Unsafe page fixture")
        if list(path.parent.iterdir()) != [path]:
            raise AssertionError("Page fixture still has side files")
        return path.read_bytes()


class Pages(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "board.sqlite3"
        self.db.write_bytes(page_seed())

    def call(self, *args):
        return board.run(board.parse(["--db", str(self.db), *args]))

    def tell(self, to="b", task="z", body="Evidence"):
        return self.call("tell", "--actor", "a", "--to", to, "--task", task,
                         "--kind", "evidence", "--body", body)

    def test_latest_window_and_inbox_are_exact_scoped_and_read_only(self):
        self.assertEqual(board.read_page(self.db, "inbox", actor="b")["items"], [])
        first = self.tell()
        self.tell("c", body="Private to c")
        self.tell(task="z1")
        last = self.tell(body="原文\n🧪")
        self.call("ack", "--actor", "b", "--message", str(first["id"]))
        before = self.db.read_bytes()
        page = board.read_page(self.db, "inbox", actor="b", limit=1, reverse=True)
        self.assertEqual(page["items"], [last])
        self.assertEqual(page["cutoff"], last["id"])
        self.assertTrue(page["more"])
        events = self.call("status")["events"]
        self.assertEqual(board.read_page(self.db, "events", limit=3, reverse=True)["items"],
                         events[::-1][:3])
        self.assertEqual(board.read_page(self.db, "inbox", actor="b", unread=True,
                                         task="z")["items"], [last])
        self.assertEqual(self.db.read_bytes(), before)
        with self.assertRaisesRegex(board.BoardError, "joined"):
            board.read_page(self.db, "inbox", actor="missing")


    def test_snapshot_covers_all_keys_with_cutoffs_and_no_lease_credential(self):
        lease = self.call("claim", "--actor", "a", "--task", "z")
        expected = self.call("status")
        pages = list(board.read_pages(self.db, "snapshot", limit=1))
        self.assertNotIn(lease["token"], json.dumps(pages))
        self.assertTrue(all("token" not in x for page in pages for x in page["items"]))
        self.assertEqual([p["sequence"] for p in pages], list(range(1, len(pages) + 1)))
        self.assertTrue(all(p["more"] for p in pages[:-1]))
        self.assertFalse(pages[-1]["more"])
        for section, rows in expected.items():
            group = [p for p in pages if p["section"] == section]
            items = [row for page in group for row in page["items"]]
            if section == "project":
                rows = [rows]
            if section == "tasks":
                rows.sort(key=lambda r: r["id"])
            self.assertEqual(items, rows)
            self.assertTrue(all(p["cutoff"] == group[-1]["through"] for p in group))
            self.assertEqual([p["after"] for p in group], [None] + [p["through"] for p in group[:-1]])

    def test_page_releases_lock_and_refuses_to_stitch_after_any_committed_change(self):
        self.tell()
        self.tell()
        for change in ("INSERT INTO events(at,kind,detail) VALUES(1,'independent','{}')",
                       "DELETE FROM events WHERE id=2",
                       "UPDATE tasks SET result='replaced' WHERE id='a'",
                       "UPDATE messages SET ack_at=22 WHERE id=2",
                       "UPDATE participants SET thread_id='changed' WHERE alias='b'"):
            with self.subTest(change=change), closing(board.read_pages(self.db, "inbox", actor="b", limit=1)) as pages:
                self.assertTrue(next(pages)["more"])
                with closing(sqlite3.connect(self.db, timeout=0)) as writer, writer:
                    writer.execute(change)
                with self.assertRaises(board.BoardError) as error:
                    next(pages)
                self.assertEqual(error.exception.code, "page_invalidated")
                self.assertEqual(len(list(board.read_pages(self.db, "inbox", actor="b", limit=1))), 2)

    def test_keyset_handles_sparse_unread_filters_and_reverse_traversal(self):
        self.tell()
        with closing(sqlite3.connect(self.db)) as db, db:
            db.executemany("INSERT INTO messages(id,sender,recipient,kind,body,task_id,sent_at) "
                           "VALUES (?,'a','b','review','note','a',12)", [(i * 2,) for i in range(1, 805)])
        last = self.tell()
        self.call("ack", "--actor", "b", "--message", "1")
        for reverse in (False, True):
            pages = list(board.read_pages(self.db, "inbox", actor="b", task="z", unread=True, reverse=reverse))
            self.assertGreater(len(pages), 1)
            self.assertTrue(pages[0]["more"])
            self.assertEqual([row for page in pages for row in page["items"]], [last])
            items = [row for p in board.read_pages(self.db, "inbox", actor="b", reverse=reverse, limit=31)
                     for row in p["items"]]
            self.assertEqual(items, self.call("inbox", "--actor", "b")["messages"][::-1 if reverse else 1])


    def test_byte_budget_splits_pages_or_reports_one_overlarge_record_intact(self):
        items = [self.tell(body=(str(i) + " " + "a" * 400000)) for i in range(4)]
        pages = list(board.read_pages(self.db, "inbox", actor="b"))
        self.assertGreater(len(pages), 1)
        self.assertEqual([x for page in pages for x in page["items"]], items)
        for page in pages:
            self.assertLessEqual(len(json.dumps(page["items"])), 1048576)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE messages SET body=? WHERE id=1", ("x" * 1100000,))
        with self.assertRaises(board.BoardError) as error:
            board.read_page(self.db, "inbox", actor="b")
        self.assertEqual(error.exception.code, "page_too_large")
        self.assertEqual(len(self.call("inbox", "--actor", "b")["messages"][0]["body"]), 1100000)

    def test_corruption_does_not_emit_success_or_echo_bodies(self):
        for bad in ('{"unclosed":', '{"k":1,"k":2}', 'null', '{"n":NaN}',
                    '{"nested":{"token":"secret-value"}}', '{"huge":1e999}'):
            with self.subTest(value=bad):
                with closing(sqlite3.connect(self.db)) as db, db:
                    db.execute("UPDATE events SET detail=? WHERE id=2", (bad,))
                with closing(board.read_pages(self.db, "events", limit=1)) as pages:
                    self.assertTrue(next(pages)["more"])
                    with self.assertRaises(board.BoardError) as error:
                        next(pages)
                    self.assertEqual(error.exception.code, "page_corrupt")
                    self.assertNotIn("secret-value", str(error.exception))
        self.tell()
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE messages SET body=x'00ff'")
        with self.assertRaises(board.BoardError) as error:
            board.read_page(self.db, "inbox", actor="b")
        self.assertEqual(error.exception.code, "page_corrupt")

    def test_large_relation_sets_must_not_be_cut_in_the_middle(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.executemany("INSERT INTO resources(task_id,name) VALUES('a',?)",
                           [(str(i) + "t" * 26000,) for i in range(42)])
        with self.assertRaises(board.BoardError) as error:
            board.read_page(self.db, "tasks")
        self.assertEqual(error.exception.code, "page_too_large")
        self.assertEqual(len(next(t for t in self.call("status")["tasks"] if t["id"] == "a")["resources"]), 43)

    def test_invalid_argument_is_an_error_not_an_unscoped_query(self):
        for view, args in (("inbox", {}), ("inbox", {"actor": ""}), ("events", {"actor": "x"}),
                           ("tasks", {"task": "z"}), ("snapshot", {"unread": True}),
                           ("events", {"limit": False}), ("events", {"limit": 257}),
                           ("events", {"limit": -1}), ("events", {"reverse": "false"})):
            with self.assertRaises(board.BoardError) as error:
                board.read_page(self.db, view, **args)
            self.assertEqual(error.exception.code, "usage")


    def cli(self, *args):
        return subprocess.run([sys.executable, "-B", SCRIPTS / "board.py", "--db", self.db, *args],
                              capture_output=True, text=True, timeout=15)

    def test_cli_stream_has_a_single_terminal_frame_and_keeps_full_interface(self):
        self.tell("c")
        self.tell()
        self.tell()
        page = self.cli("page", "inbox", "--actor", "b", "--reverse", "--limit", "1")
        self.assertEqual(page.returncode, 0, page.stderr)
        self.assertTrue(json.loads(page.stdout)["more"])
        stream = self.cli("page", "inbox", "--actor", "b", "--limit", "1", "--stream")
        self.assertEqual(stream.returncode, 0, stream.stderr)
        frames = [json.loads(line) for line in stream.stdout.splitlines()]
        self.assertEqual([p["more"] for p in frames], [True, False])
        old = self.cli("inbox", "--actor", "b")
        self.assertEqual([item for p in frames for item in p["items"]], json.loads(old.stdout)["messages"])

    def test_stream_failure_is_visible_and_restart_never_appends_to_a_partial_view(self):
        from unittest.mock import patch
        import io

        test = self

        class Interrupt(io.StringIO):
            def flush(self):
                if self.getvalue().count("\n") == 1:
                    test.tell()

        buf, err = Interrupt(), io.StringIO()
        args = ["--db", str(self.db), "page", "events", "--stream", "--limit", "1"]
        with patch.object(sys, "stdout", buf), patch.object(sys, "stderr", err):
            self.assertEqual(board.main(args), 1)
        self.assertTrue(json.loads(buf.getvalue())["more"])
        self.assertEqual(json.loads(err.getvalue())["error"], "page_invalidated")
        self.assertTrue(json.loads(err.getvalue())["discard"])
        self.assertEqual([row for p in board.read_pages(self.db, "events") for row in p["items"]],
                         self.call("status")["events"])


    def test_bad_primary_keys_and_malformed_detail_never_look_like_a_complete_page(self):
        for sql in ("INSERT INTO tasks(id,question,deliverable,acceptance,state) VALUES(NULL,'q','d','a','ready')",
                    "INSERT INTO participants VALUES(NULL,'x',1)",
                    "INSERT INTO tasks(id,question,deliverable,acceptance,state) VALUES(x'61','q','d','a','ready')",
                    "INSERT INTO participants VALUES(printf('%08000d', 1),'x',1)",
                    "UPDATE events SET detail=x'7b7d' WHERE id=1",
                    "UPDATE events SET detail='{\"bad\":\"\\udc00\"}' WHERE id=1"):
            with self.subTest(sql=sql):
                other = self.db.with_name("invalid.db")
                other.write_bytes(self.db.read_bytes())
                with closing(sqlite3.connect(other)) as db, db:
                    db.execute(sql)
                with self.assertRaises(board.BoardError) as error:
                    list(board.read_pages(other, "snapshot", limit=1))
                self.assertEqual(error.exception.code, "page_corrupt")

    @unittest.skipIf(sys.platform == "win32", "Symlink creation requires additional Windows privileges")
    def test_alias_replacement_invalidates_a_live_read(self):
        alias = self.db.with_name("link.db")
        alias.symlink_to(self.db)
        other = self.db.with_name("copy.db")
        other.write_bytes(self.db.read_bytes())
        with closing(board.read_pages(alias, "events", limit=1)) as pages:
            next(pages)
            alias.unlink()
            alias.symlink_to(other)
            with self.assertRaises(board.BoardError) as error:
                next(pages)
            self.assertEqual(error.exception.code, "page_invalidated")


    @unittest.skipIf(sys.platform == "win32", "POSIX in-place restore with an open SQLite handle")
    def test_in_place_restore_with_equal_header_counter_cannot_mix_versions(self):
        import os
        other = self.db.with_name("restored.db")
        other.write_bytes(self.db.read_bytes())
        for path, text in ((self.db, "old"), (other, "new")):
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute("UPDATE tasks SET result=?", (text * 200000,))
        self.assertEqual(self.db.read_bytes()[24:28], other.read_bytes()[24:28])
        with closing(board.read_pages(self.db, "tasks", limit=1)) as pages:
            self.assertTrue(next(pages)["items"][0]["result"].startswith("old"))
            # No live read transaction. Simulate a restore, not a SQLite write.
            self.db.write_bytes(other.read_bytes())
            os.utime(self.db, (1600000000, 1600000000))
            with self.assertRaises(board.BoardError) as error:
                next(pages)
            self.assertEqual(error.exception.code, "page_invalidated")


    def test_preserve_unverified_archive_even_when_peer_text_has_a_lone_surrogate(self):
        evidence = {"dispatch_id": 7, "thread_id": "A", "turn_id": "T",
                    "reason": "interrupted", "text": "fragment\udcff"}
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("INSERT INTO events(at,kind,actor,task_id,detail) "
                         "VALUES(4,'unverified_peer_reply','a','z',?)", (json.dumps(evidence),))
        reply = self.cli("page", "events", "--reverse", "--limit", "1")
        self.assertEqual(reply.returncode, 0, reply.stderr)
        self.assertEqual(json.loads(reply.stdout)["items"][0]["detail"], evidence)


    def test_exclusive_lock_timeout_after_first_page_requires_a_clean_restart(self):
        from unittest.mock import patch

        original = board.connect

        def impatient(path, mode):
            db = original(path, mode)
            self.assertEqual(mode, "ro")
            db.execute("PRAGMA busy_timeout=20")
            return db

        expected = self.call("status")["events"]
        with patch.object(board, "connect", impatient), closing(board.read_pages(self.db, "events", limit=1)) as pages:
            self.assertTrue(next(pages)["more"])
            with closing(sqlite3.connect(self.db, timeout=0)) as writer, writer:
                writer.execute("BEGIN EXCLUSIVE")
                with self.assertRaises(board.BoardError) as error:
                    next(pages)
                self.assertEqual(error.exception.code, "page_database")
                self.assertIsNone(next(pages, None))
        self.assertEqual([row for p in board.read_pages(self.db, "events") for row in p["items"]], expected)

    def test_delete_and_reuse_unseen_id_below_same_cutoff_invalidates_even_with_same_count(self):
        for i in range(3):
            self.tell(body=str(i))
        with closing(board.read_pages(self.db, "inbox", actor="b", limit=1)) as pages:
            self.assertEqual(next(pages)["cutoff"], 3)
            with closing(sqlite3.connect(self.db, timeout=0)) as writer, writer:
                writer.execute("DELETE FROM messages WHERE id=2")
                writer.execute("INSERT INTO messages(id,sender,recipient,kind,body,task_id,sent_at) "
                               "VALUES (2,'a','b','review','replacement','a',12)")
            with self.assertRaises(board.BoardError) as error:
                next(pages)
            self.assertEqual(error.exception.code, "page_invalidated")
        self.assertEqual([r["body"] for r in board.read_page(self.db, "inbox", actor="b")["items"]],
                         ["0", "replacement", "2"])

    def test_encoded_pages_are_byte_exact_including_escapes_and_sparse_end(self):
        self.tell(body=' "items": [], \\uDFFF\n\x00 🧪 中文 ' * 7100)
        self.tell(task="z1", body="do not select")
        self.tell(body='雪' * 151000)
        with closing(sqlite3.connect(self.db)) as db, db:
            for detail in (r'{"a":"\\udfff","b":"\uD83D\uDE00","n":-0.0}', r'{"text":"\udfff"}'):
                db.execute("INSERT INTO events(at,kind,detail) VALUES (1,'unverified_peer_reply',?)", (detail,))
            db.execute("ALTER TABLE messages ADD COLUMN token TEXT DEFAULT 'hide-lease'")
        self.call("claim", "--task", "z", "--actor", "a")
        for view, options in (("inbox", dict(actor="b", task="z", unread=True)),
                              ("snapshot", {}), ("events", {"task": "missing"})):
            for reverse in (False, True):
                kwargs = dict(options, reverse=reverse, limit=3)
                expected = [json.dumps(item) for item in board.read_pages(self.db, view, **kwargs)]
                lines = list(board.read_page_lines(self.db, view, **kwargs))
                self.assertEqual(lines, expected)
                self.assertNotIn("hide-lease", "".join(lines))
                self.assertTrue(all(line.isascii() and "\n" not in line for line in lines))
                self.assertFalse(json.loads(lines[-1])["more"])
                if view == "inbox":
                    self.assertEqual(len(lines), 2)
                    self.assertEqual(sum(len(json.loads(x)["items"]) for x in lines), 2)

    def test_streaming_budget_and_cli_reuse_the_same_encoding_of_evidence(self):
        import io
        from unittest.mock import patch

        marker = "single encoding of the entire record"
        self.tell(body=marker)
        self.tell(body=marker + " second")
        before = list(board.read_pages(self.db, "inbox", actor="b"))
        metrics = []
        encode = json.JSONEncoder.encode

        def count(encoder, value):
            text = encode(encoder, value)
            metrics.append(text.count(marker))
            return text

        output = io.StringIO()
        with patch.object(json.JSONEncoder, "encode", count), patch.object(sys, "stdout", output):
            self.assertEqual(board.main(["--db", str(self.db), "page", "inbox", "--actor", "b", "--stream"]), 0)
        self.assertEqual(output.getvalue(), "".join(json.dumps(page) + "\n" for page in before))
        self.assertEqual(sum(metrics), 2)

    def test_encoded_reader_fails_closed_on_change_or_malformed_public_data(self):
        with closing(board.read_page_lines(self.db, "events", limit=1)) as lines:
            self.assertTrue(json.loads(next(lines))["more"])
            self.tell()
            with self.assertRaises(board.BoardError) as error:
                next(lines)
            self.assertEqual(error.exception.code, "page_invalidated")
        for invalid in (r'{"\uDFFF":1}', r'{"a":{"nested":"\ud800"}}',
                        r'{"\u0074oken":"x"}', '{"n":-1e999}', '{"x":1,"x":2}'):
            with closing(sqlite3.connect(self.db)) as db, db:
                db.execute("UPDATE events SET detail=? WHERE id=2", (invalid,))
            with self.assertRaises(board.BoardError) as error:
                list(board.read_page_lines(self.db, "events"))
            self.assertEqual(error.exception.code, "page_corrupt")

    def test_ordinary_event_details_are_checked_without_a_second_serialization(self):
        from unittest.mock import patch
        calls = []
        encode = json.JSONEncoder.encode

        def count(encoder, value):
            text = encode(encoder, value)
            calls.append(text.count("test-evidence"))
            return text

        with closing(sqlite3.connect(self.db)) as db, db:
            db.executemany("INSERT INTO events(at,kind,detail) VALUES(1,'note',?)",
                           [(json.dumps({"body": ["test-evidence", i, "原文"]}, ensure_ascii=False),)
                            for i in range(20)])
        expected = self.call("status")["events"]
        with patch.object(json.JSONEncoder, "encode", count):
            rows = [item for p in board.read_pages(self.db, "events", limit=8) for item in p["items"]]
        self.assertEqual(rows, expected)
        self.assertLessEqual(sum(calls), 20)

    def test_dense_ranges_have_constant_sql_parameter_cost_even_with_key_holes(self):
        from unittest.mock import patch
        with closing(sqlite3.connect(self.db)) as db, db:
            db.executemany("INSERT INTO messages(id,sender,recipient,kind,body,task_id,sent_at) "
                           "VALUES (?,'a',?,'review',?,'z',2)",
                           [(i*3, "b" if i % 4 else "c", str(i)) for i in range(1, 611)])
        original = board.connect
        expected = self.call("inbox", "--actor", "b")["messages"]

        def small_budget(path, mode):
            db = original(path, mode)
            db.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 8)
            return db

        with patch.object(board, "connect", small_budget):
            for reverse in (False, True):
                frames = board.read_pages(self.db, "inbox", actor="b", limit=256, reverse=reverse)
                self.assertEqual([row for page in frames for row in page["items"]],
                                 expected[::-1] if reverse else expected)
