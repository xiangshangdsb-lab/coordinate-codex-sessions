"""Boundaries on replay of history explicitly removed by an older batch."""

import json
import os
import shutil
import sqlite3
import unittest
from unittest.mock import patch

import test_metadata_writeback as writeback
from test_cleanup_store import database, link_test_directory


class ReplayScope(unittest.TestCase):
    def setUp(self):
        self.fx = f = writeback.MetadataWriteback()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.cache = f.c.home / ".codex-team-test-history"

    def test_replacement_database_does_not_inherit_old_permissions(self):
        f = self.fx
        f.previous()
        other = f.db.with_suffix(".saved")
        f.db.rename(other)
        shutil.copyfile(other, f.db)
        code, result = f.ui.start(prepare=f.replay)
        self.assertEqual((code, result["metadata"]["status"]), (0, "checked"))
        self.assertIn(f.old, f.get(f.desc))
        self.assertEqual(f.get(f.projects)[f.local]["pendingThreadAssignmentIds"], [f.old, f.other])

    def test_removed_body_cannot_grant_a_different_host_authority(self):
        f = self.fx
        f.previous()
        def moved():
            f.replay()
            f.put(f.pin_key, {"remote:test": [f.old], f.local: [f.old]})
        code, result = f.ui.start(prepare=moved)
        self.assertEqual((code, result["metadata"]["status"]), (1, "pending"))
        self.assertEqual(f.get(f.pin_key), {"remote:test": [f.old], f.local: [f.old]})
        self.assertIn(f.old, f.get(f.desc))

    def test_reappearing_rollout_blocks_replay(self):
        f = self.fx
        f.previous()
        path = f.c.paths[f.old]
        path.write_bytes(b"new activity")
        code, result = f.ui.start(prepare=f.replay)
        self.assertEqual((code, result["metadata"]["status"]), (1, "pending"))
        self.assertEqual(path.read_bytes(), b"new activity")
        self.assertIn(f.old, f.get(f.desc))

    def test_no_new_credential_from_rolled_back_write(self):
        f = self.fx
        original = sqlite3.connect
        touched = []

        class Failure(sqlite3.Connection):
            def execute(self, *args, **kwargs):
                n = self.total_changes
                cursor = super().execute(*args, **kwargs)
                if self.total_changes > n:
                    touched.append(True)
                    raise sqlite3.OperationalError("after update")
                return cursor

        def connect(path, *args, **kwargs):
            if str(path).startswith(f.db.as_uri() + "?mode=rw"):
                kwargs["factory"] = Failure
            return original(path, *args, **kwargs)

        with patch.object(sqlite3, "connect", side_effect=connect):
            code, result = f.ui.start(prepare=lambda: f.entries([f.c.root]))
        self.assertTrue(touched)
        self.assertEqual((code, result["metadata"]["status"]), (1, "pending"))
        failed = f.c.root
        f.c.run_dir = f.c.run_dir.with_name("another")
        code, result = f.ui.start(prepare=lambda: f.entries([failed, f.c.root]))
        self.assertEqual((code, result["metadata"]["status"]), (0, "checked"))
        self.assertEqual(f.get(f.projects)[f.local]["pendingThreadAssignmentIds"], [failed])

    def test_linked_cache_cannot_write_or_authorize_cleanup(self):
        f = self.fx
        target = f.c.workspace / "outside"
        target.mkdir()
        link_test_directory(target, self.cache)
        code, result = f.ui.start(prepare=lambda: f.entries([f.c.root]))
        self.assertEqual((code, result["metadata"]["status"]), (1, "pending"))
        self.assertEqual(list(target.iterdir()), [])
        self.assertIn(f.c.root, f.get(f.projects)[f.local]["pendingThreadAssignmentIds"])

    def test_cache_corruption_cannot_authorize_or_overwrite_history(self):
        f = self.fx
        f.previous()
        cache, = self.cache.glob("*.json")
        bad = json.dumps({"proofs": [f.old]}).encode()
        cache.write_bytes(bad)
        code, result = f.ui.start(prepare=f.replay)
        self.assertEqual((code, result["metadata"]["status"]), (1, "pending"))
        self.assertEqual(cache.read_bytes(), bad)
        self.assertIn(f.old, f.get(f.desc))

    def test_missing_or_unknown_process_proof_is_not_equivalent(self):
        f = self.fx
        f.previous()
        f.ui.refresh.side_effect = lambda titles: {"refreshed": True, "remaining": []}
        code, result = f.ui.start(prepare=f.replay)
        self.assertEqual((code, result["metadata"]["status"]), (0, "checked"))
        self.assertIn(f.old, f.get(f.desc))
        self.assertNotIn(f.c.root, f.get(f.projects)[f.local]["pendingThreadAssignmentIds"])

    def test_unprotected_preexisting_directory_does_not_issue_replay_proofs(self):
        self.cache.mkdir()
        if os.name != "nt":
            self.cache.chmod(0o777)
        code, result = self.fx.ui.start(prepare=lambda: self.fx.entries([self.fx.c.root]))
        self.assertEqual((code, result["metadata"]["status"]), (1, "pending"))
        self.assertFalse(list(self.cache.glob("*.json")))
        self.assertIn(self.fx.c.root, self.fx.get(self.fx.projects)[self.fx.local]["pendingThreadAssignmentIds"])

    def test_auxiliary_thread_row_vetoes_even_if_main_row_is_missing(self):
        f = self.fx
        f.previous()
        with database(f.c.state) as db:
            db.execute("CREATE TABLE thread_dynamic_tools(thread_id TEXT, name TEXT)")
            db.execute("INSERT INTO thread_dynamic_tools VALUES (?, 'protected tool')", (f.old,))
        code, result = f.ui.start(prepare=f.replay)
        self.assertEqual((code, result["metadata"]["status"]), (1, "pending"))
        self.assertIn(f.old, f.get(f.desc))
        self.assertIn(f.old, f.get(f.projects)[f.local]["pendingThreadAssignmentIds"])

    def test_existing_conversation_history_outside_state_table_vetoes(self):
        f = self.fx
        f.previous()
        with database(f.c.home / "thread_history_1.sqlite") as db:
            db.execute("CREATE TABLE thread_turns(thread_id TEXT)")
            db.execute("INSERT INTO thread_turns VALUES (?)", (f.old,))
        code, result = f.ui.start(prepare=f.replay)
        self.assertEqual((code, result["metadata"]["status"]), (1, "pending"))
        self.assertIn(f.old, f.get(f.desc))

    def test_other_thread_linked_to_a_previously_removed_parent_vetoes(self):
        f = self.fx
        f.previous()
        with database(f.c.state) as db:
            db.execute("ALTER TABLE threads ADD COLUMN attached_thread_parent_id TEXT")
            db.execute("UPDATE threads SET attached_thread_parent_id=? WHERE id=?", (f.old, f.other))
        code, result = f.ui.start(prepare=f.replay)
        self.assertEqual((code, result["metadata"]["status"]), (1, "pending"))
        self.assertIn(f.old, f.get(f.desc))
