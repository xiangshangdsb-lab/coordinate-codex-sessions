"""Late client writeback across separate disposable Desktop runs."""

import json
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_desktop_recents as desktop
from test_cleanup_store import database


class MetadataWriteback(unittest.TestCase):
    def setUp(self):
        self.ui = desktop.DesktopRecents()
        self.addCleanup(self.ui.doCleanups)
        self.ui.setUp()
        self.c = self.ui.case
        self.ui.stack.enter_context(patch.object(desktop.launcher.time, "sleep"))
        self.db = self.c.home / ".codex-global-state.sqlite"
        self.local = "local:" + str(self.c.home)
        self.owner = "e" * 64
        self.instance = "101/133601234567890123"
        self.prefix = "electron-owner-value:app-server-"
        self.owner_key = ("global", "electron-renderer-content-owner")
        with database(self.db) as db:
            db.executescript("""
                PRAGMA user_version=1;
                CREATE TABLE settings(scope TEXT NOT NULL,key TEXT NOT NULL,value TEXT NOT NULL,
                    PRIMARY KEY(scope,key)) WITHOUT ROWID;
            """)
        self.put(self.owner_key, self.owner)
        self.put(("global", "pinned-thread-ids"), [])
        self.pin_key = ("global", self.prefix + "migrated-pinned-thread-ids-by-host:" + self.owner)
        self.projects = ("global", self.prefix + "projects-migration-by-host:" + self.owner)
        self.desc = ("electron-owner-atoms:" + self.owner, "thread-descriptions-v1")
        self.ui.refresh.side_effect = self.refresh

    def refresh(self, titles):
        return {"refreshed": True, "remaining": [], "instance": self.instance}

    def put(self, key, value):
        with database(self.db) as db:
            db.execute("INSERT OR REPLACE INTO settings VALUES(?,?,?)", (*key, json.dumps(value)))

    def get(self, key):
        with database(self.db) as db:
            return json.loads(db.execute("SELECT value FROM settings WHERE scope=? AND key=?", key).fetchone()[0])

    def entries(self, ids):
        self.put(self.projects, {self.local: dict(version=1, projectsMigrated=True,
                 threadAssignmentsMigrated=False, pendingThreadAssignmentIds=ids)})

    def previous(self, *, pins=True, descriptions=True):
        def create():
            self.old, self.other = self.c.root, self.c.sibling
            self.entries([self.other, self.old])
            if pins:
                self.put(self.pin_key, {self.local: [self.old]})
            if descriptions:
                self.put(self.desc, {self.old: "deleted description", self.other: "untouched"})

        code, result = self.ui.start(prepare=create)
        self.assertEqual((code, result["recents"]["status"]), (0, "checked"))
        self.assertEqual(result["metadata"]["status"], "checked")
        self.assertEqual(self.get(self.projects)[self.local]["pendingThreadAssignmentIds"], [self.other])
        self.assertFalse(self.c.paths[self.old].exists())
        self.c.run_dir = self.c.run_dir.with_name("next")
        self.ui.refresh.reset_mock()
        self.ui.sidebar.reset_mock()

    def replay(self):
        self.entries([self.old, self.c.root, self.other])
        self.put(self.pin_key, {self.local: [self.old, self.other]})
        self.put(self.desc, {self.old: "deleted description", self.other: "still working"})

    def test_fresh_run_reconciles_only_previously_removed_entries(self):
        self.previous()
        cache = self.c.home / ".codex-team-test-history"
        records = list(cache.glob("*.json"))
        self.assertEqual(len(records), 1)
        raw = records[0].read_bytes()
        for data in (self.old, self.other, self.owner, "deleted description", "untouched"):
            self.assertNotIn(data.encode(), raw)
        code, result = self.ui.start(prepare=self.replay)
        self.assertEqual((code, result["metadata"]["status"]), (0, "checked"))
        self.assertEqual(self.get(self.projects)[self.local]["pendingThreadAssignmentIds"], [self.other])
        self.assertEqual(self.get(self.pin_key), {self.local: [self.other]})
        self.assertEqual(self.get(self.desc), {self.other: "still working"})
        self.assertEqual(result["metadata"]["replayed"],
                         {"project_assignments": 1, "migrated_pins": 1, "descriptions": 1})
        self.assertEqual([call.args[0][-1] for call in self.c.cli.call_args_list], [self.old, self.c.root])
        self.assertTrue(all(self.old not in call.args[0] for call in self.ui.sidebar.call_args_list))

    def test_new_description_and_never_removed_pin_are_not_covered(self):
        self.previous(pins=False)

        def changed():
            self.replay()
            self.put(self.desc, {self.old: "different content"})

        self.assertEqual(self.ui.start(prepare=changed)[0], 0)
        self.assertEqual(self.get(self.desc), {self.old: "different content"})
        self.assertEqual(self.get(self.pin_key), {self.local: [self.old, self.other]})
        self.assertEqual(self.get(self.projects)[self.local]["pendingThreadAssignmentIds"], [self.other])

    def test_process_restart_has_no_authority_over_previous_history(self):
        self.previous()
        self.instance = "101/133601234567890124"
        self.assertEqual(self.ui.start(prepare=self.replay)[0], 0)
        self.assertEqual(self.get(self.projects)[self.local]["pendingThreadAssignmentIds"], [self.old, self.other])
        self.assertIn(self.old, self.get(self.desc))

    def test_copied_preferences_under_different_owner_dont_match(self):
        self.previous()
        new_owner = "b" * 64
        self.put(self.owner_key, new_owner)
        foreign = ("electron-owner-atoms:" + new_owner, "thread-descriptions-v1")
        self.put(foreign, {self.old: "deleted description"})
        self.assertEqual(self.ui.start()[0], 0)
        self.assertEqual(self.get(foreign), {self.old: "deleted description"})

    def test_retained_proof_never_covers_a_new_source(self):
        self.previous()

        def revived():
            self.replay()
            with database(self.c.state) as db:
                db.execute("INSERT INTO threads VALUES(?,?,?,?,?,?)",
                           (self.old, str(self.c.workspace), str(self.c.paths[self.old]), "active work", 0, 0))

        code, result = self.ui.start(prepare=revived)
        self.assertEqual((code, result["metadata"]["status"]), (1, "pending"))
        self.assertIn(self.old, self.get(self.desc))
        self.assertIn(self.old, self.get(self.pin_key)[self.local])
        with database(self.c.state) as db:
            self.assertEqual(db.execute("SELECT name FROM threads WHERE id=?", (self.old,)).fetchone(),
                             ("active work",))

    def test_pinned_or_remote_or_busy_history_is_never_reclaimed(self):
        self.previous()
        self.put(("global", "pinned-thread-ids"), [self.old])
        code, result = self.ui.start(prepare=self.replay)
        self.assertEqual((code, result["metadata"]["status"]), (1, "pending"))
        self.put(("global", "pinned-thread-ids"), [])
        lock = self.c.home / "thread-writer-locks" / (self.old + ".lock")
        lock.touch()
        self.assertEqual(self.ui.invoke("finish")[0], 1)
        self.assertIn(self.old, self.get(self.desc))
        lock.unlink()
        self.c.add_catalog(self.old, host="remote")
        self.assertEqual(self.ui.invoke("finish")[0], 1)
        self.assertIn(self.old, self.get(self.desc))
        self.assertEqual(self.c.cli.call_count, 2)

    def test_no_generic_orphan_collection(self):
        old = str(uuid4())
        self.put(self.desc, {old: "orphan"})
        self.assertEqual(self.ui.start()[0], 0)
        self.assertEqual(self.get(self.desc), {old: "orphan"})

    def test_refreshes_from_different_clients_never_authorize_a_write(self):
        def refresh(titles):
            if self.ui.refresh.call_count == 3:
                self.instance = "202/133601234567890125"
            return self.refresh(titles)
        self.ui.refresh.side_effect = refresh
        code, result = self.ui.start(prepare=lambda: self.entries([self.c.root]))
        self.assertNotEqual(code, 0)
        self.assertNotEqual(result["recents"]["status"], "checked")
        self.assertEqual(self.get(self.projects)[self.local]["pendingThreadAssignmentIds"], [self.c.root])
