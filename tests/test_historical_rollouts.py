"""Verify the entire supported rollout store independent of UUID timestamps."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

from test_cleanup_store import database, link_test_directory
from desktop_replay import verify_replay_sources


class HistoricalRolloutTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve() / "home"
        for folder in ("sessions", "archived_sessions", "thread-writer-locks", "sqlite"):
            (self.home / folder).mkdir(parents=True)
        with database(self.home / "state_5.sqlite") as db:
            db.execute("CREATE TABLE thread_spawn_edges(parent_thread_id TEXT,child_thread_id TEXT)")
        with database(self.home / "sqlite" / "codex.db") as db:
            db.execute("CREATE TABLE local_thread_catalog(thread_id TEXT)")
        self.thread_id = "019421bc-aa00-7000-8000-000000000001"

    def _queue_fixture(self):
        path = self.home / "queue_1.sqlite"
        with database(path) as db:
            db.executescript("""
                CREATE TABLE queued_items (
                    id TEXT PRIMARY KEY NOT NULL, thread_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL, queue_order INTEGER NOT NULL,
                    created_at_ms INTEGER NOT NULL, updated_at_ms INTEGER NOT NULL
                );
                CREATE TABLE queued_thread_revisions (
                    revision INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL UNIQUE
                );
                CREATE TRIGGER queued_items_revision_after_delete AFTER DELETE ON queued_items
                BEGIN
                    INSERT INTO queued_thread_revisions(thread_id) VALUES (OLD.thread_id);
                END;
            """)
            db.execute("INSERT INTO queued_items VALUES ('gone', ?, '{}', 0, 1, 1)", (self.thread_id,))
            db.execute("INSERT INTO queued_items VALUES ('other', ?, '{}', 0, 1, 1)", (str(uuid4()),))
            db.execute("DELETE FROM queued_items WHERE id='gone'")
        return path

    def test_consumed_queue_revision_is_not_pending_work_or_removed(self):
        path = self._queue_fixture()
        original = path.read_bytes()
        verify_replay_sources(self.home, [self.thread_id])
        self.assertEqual(path.read_bytes(), original)
        with database(path) as db:
            self.assertEqual(db.execute("SELECT thread_id FROM queued_thread_revisions").fetchall(),
                             [(self.thread_id,)])
            self.assertEqual(db.execute("SELECT id FROM queued_items").fetchall(), [("other",)])
            db.execute("INSERT INTO queued_items VALUES ('new', ?, '{}', 1, 2, 2)",
                       (self.thread_id.upper(),))
        with self.assertRaises(ValueError):
            verify_replay_sources(self.home, [self.thread_id])

    def test_revision_exception_needs_the_known_queue_and_work_table(self):
        path = self._queue_fixture()
        with database(path) as db:
            db.execute("ALTER TABLE queued_items RENAME TO retired")
        with self.assertRaises(ValueError):
            verify_replay_sources(self.home, [self.thread_id])
        with database(path) as db:
            db.execute("ALTER TABLE retired RENAME TO queued_items")
            db.execute("ALTER TABLE queued_thread_revisions ADD COLUMN payload_json TEXT")
        with self.assertRaises(ValueError):
            verify_replay_sources(self.home, [self.thread_id])

    def test_same_named_revision_table_in_a_different_store_still_blocks(self):
        with database(self.home / "state_5.sqlite") as db:
            db.execute("CREATE TABLE queued_thread_revisions (revision INTEGER PRIMARY KEY AUTOINCREMENT,"
                       " thread_id TEXT NOT NULL UNIQUE)")
            db.execute("INSERT INTO queued_thread_revisions(thread_id) VALUES (?)", (self.thread_id,))
        with self.assertRaises(ValueError):
            verify_replay_sources(self.home, [self.thread_id])

    def restored(self, folder, uid):
        where = self.home / folder / "2025" / "01" / "03"
        where.mkdir(parents=True)
        file = where / ("rollout-2025-01-03T00-00-00-" + uid + ".jsonl")
        file.write_bytes(b"unexpected activity")
        with self.assertRaises((OSError, ValueError)):
            verify_replay_sources(self.home, [uid])
        self.assertEqual(file.read_bytes(), b"unexpected activity")

    def test_earlier_uuid_restored_under_a_different_calendar_date(self):
        self.restored("sessions", self.thread_id)

    def test_uuid4_uses_a_dated_rollout_directory(self):
        self.restored("sessions", str(uuid4()))

    def test_archived_rollout_in_a_subfolder_stops_replay(self):
        self.restored("archived_sessions", self.thread_id)

    def test_nested_link_is_not_an_authorized_log_root(self):
        linked = self.home / "external"
        linked.mkdir()
        link_test_directory(linked, self.home / "sessions" / "linked")
        file = linked / ("rollout-2025-01-03T00-00-00-" + self.thread_id + ".jsonl")
        file.write_bytes(b"private")
        with self.assertRaises((OSError, ValueError)):
            verify_replay_sources(self.home, [self.thread_id])
        self.assertEqual(file.read_bytes(), b"private")

    def test_unrelated_rollout_and_a_dangling_old_link_do_not_match(self):
        linked = self.home / "missing"
        linked.mkdir()
        link_test_directory(linked, self.home / "sessions" / "old-month")
        linked.rmdir()
        other = self.home / "sessions" / "2024" / "09"
        other.mkdir(parents=True)
        unrelated = other / ("rollout-2024-09-06T00-00-00-" + str(uuid4()) + ".jsonl")
        unrelated.write_bytes(self.thread_id.encode())
        verify_replay_sources(self.home, [self.thread_id])
        self.assertEqual(unrelated.read_bytes(), self.thread_id.encode())
