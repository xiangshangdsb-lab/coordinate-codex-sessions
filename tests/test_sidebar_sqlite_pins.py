"""Offline Desktop preference changes after source deletion."""

import json
import unittest

import test_recents_stability as stability
from test_cleanup_store import database


class SidebarSQLitePins(unittest.TestCase):
    def setUp(self):
        self.fx = stability.RecentsStability()
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()
        self.ui, self.c = self.fx.ui, self.fx.c
        self.path = self.c.home / ".codex-global-state.sqlite"
        self.legacy = self.path.with_suffix(".json")
        self.old_json = self.legacy.read_bytes()

    def prepare(self):
        c = self.c
        with database(self.path) as db:
            db.execute("CREATE TABLE settings(scope TEXT NOT NULL,key TEXT NOT NULL,"
                       "value TEXT NOT NULL,PRIMARY KEY(scope,key)) WITHOUT ROWID")
            db.executemany("INSERT INTO settings VALUES(?,?,?)", [
                ("global", "pinned-thread-ids", json.dumps([c.sibling])),
                ("desktop", "app-server-pinned-thread-order-v1", json.dumps([c.sibling])),
                ("global", "electron-owner-value:app-server-projects-migration-by-host:owner",
                 json.dumps({"local:fixture": {"version": 1, "projectsMigrated": True,
                                               "threadAssignmentsMigrated": False,
                                               "pendingThreadAssignmentIds": [c.root]}})),
            ])
        self.expected = self.path.read_bytes()
        self.other = c.paths[c.sibling].read_bytes()
        self.rows = {("local", c.sibling, str(c.workspace), "same title")}
        self.state = self.other_state()

    def other_state(self):
        with database(self.c.state) as db:
            return db.execute("SELECT * FROM threads WHERE id=?", (self.c.sibling,)).fetchall()

    def preserved(self):
        c = self.c
        self.assertFalse(c.paths[c.root].exists())
        self.assertEqual(c.paths[c.sibling].read_bytes(), self.other)
        self.assertEqual(self.other_state(), self.state)
        self.assertEqual(self.legacy.read_bytes(), self.old_json)
        self.assertEqual(self.path.read_bytes() if self.path.exists() else None, self.expected)
        self.assertEqual(c.rows(), self.rows)

    def pins(self, ids):
        with database(self.path) as db:
            db.execute("UPDATE settings SET value=? WHERE scope='global' AND key='pinned-thread-ids'",
                       (json.dumps(ids),))
        self.expected = self.path.read_bytes()

    def test_unrelated_pins_and_pending_assignment_allow_finish(self):
        for action in (lambda: self.ui.start(prepare=self.prepare), lambda: self.ui.invoke("finish")):
            self.ui.refresh.reset_mock()
            self.ui.sidebar.reset_mock()
            self.fx.receipt(action(), "checked", 3, 3)
            self.fx.check_calls(3, 1)
            self.preserved()

    def race(self, change, *, clear=False):
        c = self.c
        n = 3 if clear else 1
        changed = []

        def observe(titles):
            if self.ui.refresh.call_count == n:
                self.preserved()
                if not clear:
                    c.add_catalog(c.root, title=self.ui.title)
                    self.rows.add(("local", c.root, str(c.workspace), self.ui.title))
                if change == "pin":
                    self.pins([c.sibling, c.root])
                else:
                    self.path.rename(self.path.with_suffix(".saved"))
                    if change == "replace":
                        self.path.write_bytes(self.expected)
                    else:
                        self.expected = None
                changed.append(change)
            return {"refreshed": True, "remaining": [c.root] if not clear and self.ui.refresh.call_count == n else []}

        self.ui.refresh.side_effect = observe
        code, result = self.ui.start(prepare=self.prepare)
        self.assertEqual(changed, [change], stability.diagnostics(result))
        self.preserved()
        self.fx.check_calls(n, 1)
        self.assertEqual((code, result["cleanup"]["status"]), (1, "complete"), stability.diagnostics(result))
        report = result["recents"]
        self.assertIn(report["status"], ("pending", "unverified"))
        expected = ("thread is pinned in Desktop preferences" if change == "pin"
                    else "Sidebar identity database changed between observations")
        self.assertEqual(report.get("reason"), expected, stability.diagnostics(result))
        self.assertEqual((report["refreshes"], report["stable_checks"]), (n, 0))
        self.assertEqual(report["remaining"], [] if clear else [c.root])

    def test_pin_on_last_clear_refresh_then_unpin_and_retry(self):
        self.race("pin", clear=True)
        self.pins([self.c.sibling])
        self.ui.refresh.side_effect = self.fx.refresh
        self.ui.refresh.reset_mock()
        self.ui.sidebar.reset_mock()
        self.fx.receipt(self.ui.invoke("finish"), "checked", 3, 3)
        self.fx.check_calls(3, 1)
        self.preserved()

    def test_pin_blocks_catalog_repair_and_archive(self):
        self.race("pin")

    def test_identical_replacement_blocks_catalog_repair_and_archive(self):
        self.race("replace")

    def test_disappearance_blocks_catalog_repair_and_archive(self):
        self.race("remove")
