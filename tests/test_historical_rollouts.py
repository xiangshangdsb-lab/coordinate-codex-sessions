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
