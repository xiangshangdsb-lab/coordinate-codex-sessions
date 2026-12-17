"""Desktop SQLite pin protection during sealed session cleanup."""

import json
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_cleanup_store as fixture


class SQLitePinTests(unittest.TestCase):
    def setUp(self):
        self.f = f = fixture.CleanupStoreTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.db = f.home / ".codex-global-state.sqlite"
        with fixture.database(self.db) as conn:
            conn.execute("CREATE TABLE settings(scope TEXT NOT NULL,key TEXT NOT NULL,"
                         "value TEXT NOT NULL,PRIMARY KEY(scope,key)) WITHOUT ROWID")
        self.put([])

    def put(self, ids, scope="global", key="pinned-thread-ids"):
        with fixture.database(self.db) as conn:
            conn.execute("INSERT OR REPLACE INTO settings VALUES(?,?,?)",
                         (scope, key, json.dumps(ids)))

    def held(self, result):
        f = self.f
        self.assertEqual(result["status"], "pending")
        f.cli.assert_not_called()
        f.command.assert_called_once()
        with fixture.database(f.state) as conn:
            self.assertEqual({row[0] for row in conn.execute("SELECT id FROM threads")}, set(f.paths))
        self.assertEqual(f.rows(), {("local", tid, str(f.workspace), "same title") for tid in f.paths})
        for path in f.paths.values():
            self.assertTrue(path.is_file())

    def test_unpin_and_finish_with_unrelated_and_stale_ids(self):
        f = self.f
        self.held(f.start(lambda: self.put([f.root])))
        self.put([f.sibling, str(uuid4())])
        before = self.db.read_bytes()
        for _ in range(2):
            self.assertEqual(f.invoke("finish")["status"], "complete")
        f.command.assert_called_once()
        f.cli.assert_called_once()
        self.assertFalse(f.paths[f.root].exists())
        self.assertTrue(f.paths[f.sibling].is_file())
        self.assertEqual(f.rows(), {("local", f.sibling, str(f.workspace), "same title")})
        self.assertEqual(self.db.read_bytes(), before)

    def test_uppercase_global_pin(self):
        self.held(self.f.start(lambda: self.put([self.f.root.upper()])))

    def test_non_global_order_alone_protects(self):
        self.held(self.f.start(lambda: self.put(
            [self.f.root], "local", "app-server-pinned-thread-order-v1")))

    def test_pinned_descendant_holds_even_unpinned_branch(self):
        f = self.f

        def prepare():
            child = f.add_thread(parent=f.root)
            f.link(child)
            f.link(f.add_thread(parent=f.root))
            self.put([child])

        f.cli.side_effect = f.remove_leaf
        self.held(f.start(prepare))

    def test_pin_committed_at_final_grant(self):
        f = self.f
        save = fixture.store._save
        grants = []

        def pin(path, value):
            save(path, value)
            if path.name == f"delete-{f.root}.json":
                self.put([f.root])
                grants.append(path)

        with patch.object(fixture.store, "_save", side_effect=pin):
            result = f.start()
        self.assertTrue(grants)
        self.held(result)
        self.assertFalse(grants[0].exists())

    def test_invalid_pin_list_member(self):
        self.held(self.f.start(lambda: self.put([self.f.sibling, 7])))

    def test_corrupt_database(self):
        self.held(self.f.start(lambda: self.db.write_bytes(b"invalid sqlite")))

    def test_missing_database_on_finish_cannot_fall_back_to_empty_json(self):
        f = self.f
        self.held(f.start(lambda: self.put([f.root])))
        self.db.unlink()
        self.held(f.invoke("finish"))
        self.assertFalse(self.db.exists())

    def test_unrelated_pins_allow_cleanup(self):
        f = self.f
        self.assertEqual(f.start(lambda: self.put([f.sibling, str(uuid4())]))["status"], "complete")
        f.cli.assert_called_once()
        self.assertTrue(f.paths[f.sibling].is_file())
