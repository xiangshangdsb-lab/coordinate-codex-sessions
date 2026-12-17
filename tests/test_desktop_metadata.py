"""Offline history cleanup through the sealed Desktop launcher."""

import json
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_desktop_recents as desktop
from test_cleanup_store import database


OWNER = "a" * 64
PINS = ("global", "pinned-thread-ids")


class DesktopMetadata(unittest.TestCase):
    def setUp(self):
        self.ui = desktop.DesktopRecents()
        self.addCleanup(self.ui.doCleanups)
        self.ui.setUp()
        self.c = self.ui.case
        self.ui.stack.enter_context(patch.object(desktop.launcher.time, "sleep"))
        self.path = self.c.home / ".codex-global-state.sqlite"
        self.local = "local:" + str(self.c.home)
        self.other = str(uuid4())
        with database(self.path) as db:
            db.executescript("""
                PRAGMA user_version=1;
                CREATE TABLE settings(scope TEXT NOT NULL,key TEXT NOT NULL,
                    value TEXT NOT NULL,PRIMARY KEY(scope,key)) WITHOUT ROWID;
            """)
        self.base = {("global", "electron-renderer-content-owner"): OWNER, PINS: []}
        self.write(self.base)

    def write(self, rows):
        with database(self.path) as db:
            db.executemany("INSERT OR REPLACE INTO settings VALUES(?,?,?)", [
                (scope, key, json.dumps(value)) for (scope, key), value in rows.items()
            ])

    def read(self):
        with database(self.path) as db:
            return {(scope, key): json.loads(value) for scope, key, value in
                    db.execute("SELECT scope,key,value FROM settings")}

    def history(self, owner, include):
        root, sibling = self.c.root, self.c.sibling
        keep = [self.other, sibling]
        ids = [self.other, root, sibling] if include else keep
        descriptions = {sibling: "mentions " + root, self.other: "keep"}
        if include:
            descriptions[root] = "disposable"
        flags = {"version": 1, "projectsMigrated": True, "threadAssignmentsMigrated": False}
        prefix = "electron-owner-value:app-server-"
        return {
            ("global", prefix + "projects-migration-by-host:" + owner): {
                self.local: dict(flags, pendingThreadAssignmentIds=ids),
                "remote:fixture": dict(flags, pendingThreadAssignmentIds=keep),
            },
            ("global", prefix + "migrated-pinned-thread-ids-by-host:" + owner): {
                self.local: ids, "remote:fixture": keep,
            },
            ("electron-owner-atoms:" + owner, "thread-descriptions-v1"): descriptions,
        }

    def prepare(self, *, include=True, pinned=False):
        self.expected = {**self.base, **self.history("b" * 64, False),
                         **self.history(OWNER, False)}
        self.write({**self.expected, **self.history(OWNER, include),
                    PINS: [self.c.root] if pinned else []})
        self.original = self.path.read_bytes()

    def checked(self, outcome):
        code, result = outcome
        self.assertEqual((code, result["cleanup"]["status"]), (0, "complete"), result)
        report = result["recents"]
        self.assertEqual((report["status"], report["stable_checks"]), ("checked", 3))
        self.c.command.assert_called_once()
        self.c.cli.assert_called_once()
        self.assertEqual(self.read(), self.expected)
        self.assertEqual(result.get("metadata", {}).get("status"), "checked", result)

    def test_exact_local_references_and_idle_finish(self):
        observed = []

        def refresh(titles):
            observed.append(self.path.read_bytes() == self.original)
            return {"refreshed": True, "remaining": []}

        self.ui.refresh.side_effect = refresh
        outcome = self.ui.start(prepare=self.prepare)
        self.assertEqual(observed, [True] * 3)
        self.ui.refresh.side_effect = None
        self.checked(outcome)
        self.ui.sidebar.assert_called_once()
        clean = self.path.read_bytes()
        self.ui.sidebar.reset_mock()
        self.ui.refresh.reset_mock()
        self.checked(self.ui.invoke("finish"))
        self.assertEqual(self.path.read_bytes(), clean)
        self.assertEqual(self.ui.refresh.call_count, 3)
        self.ui.sidebar.assert_called_once()

    def test_finish_removes_client_writeback(self):
        code, result = self.ui.start(prepare=lambda: self.prepare(include=False))
        self.assertEqual((code, result["recents"]["status"]), (0, "checked"), result)
        self.assertEqual(self.read(), self.expected)
        self.write(self.history(OWNER, True))
        self.assertNotEqual(self.read(), self.expected)
        self.checked(self.ui.invoke("finish"))

    def test_current_pin_protects_all_history(self):
        code, result = self.ui.start(prepare=lambda: self.prepare(pinned=True))
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertEqual((code, result["cleanup"]["status"]), (1, "pending"), result)
        self.assertNotEqual(result.get("metadata", {}).get("status"), "checked")
        self.assertTrue(self.c.paths[self.c.root].is_file())
        self.c.cli.assert_not_called()
        self.ui.sidebar.assert_not_called()

    def test_unrelated_migrations_are_untouched(self):
        code, result = self.ui.start(prepare=lambda: self.prepare(include=False))
        self.assertEqual((code, result["cleanup"]["status"]), (0, "complete"), result)
        self.assertEqual(result["recents"]["status"], "checked")
        self.assertEqual(self.path.read_bytes(), self.original)
        self.c.cli.assert_called_once()

    def test_non_desktop_leaves_history_alone(self):
        with patch.object(desktop.launcher, "_desktop_host", return_value=False):
            code, result = self.ui.start(prepare=self.prepare)
        self.assertEqual((code, result["cleanup"]["status"]), (0, "complete"), result)
        self.assertEqual(self.path.read_bytes(), self.original)
        self.ui.sidebar.assert_not_called()
        self.ui.refresh.assert_not_called()
        self.c.cli.assert_called_once()
