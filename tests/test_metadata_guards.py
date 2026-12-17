"""Exercise Desktop metadata vetoes using only disposable preferences."""

import json
import unittest

import test_desktop_recents as desktop

database = desktop.fixtures.database
OWNER = "a" * 64
OTHER = "b" * 64
CURRENT = "electron-renderer-content-owner"
PROJECTS = "electron-owner-value:app-server-projects-migration-by-host:"
MIGRATED = "electron-owner-value:app-server-migrated-pinned-thread-ids-by-host:"
ATOMS = "electron-owner-atoms:"


class MetadataGuards(unittest.TestCase):
    def setUp(self):
        self.ui = desktop.DesktopRecents()
        self.addCleanup(self.ui.doCleanups)
        self.ui.setUp()
        self.c = self.ui.case
        self.path = self.c.home / ".codex-global-state.sqlite"
        self.host = "local:" + str(self.c.home)
        with database(self.path) as db:
            db.executescript("""
                PRAGMA user_version=1;
                CREATE TABLE settings(scope TEXT NOT NULL,key TEXT NOT NULL,value TEXT NOT NULL,
                    PRIMARY KEY(scope,key)) WITHOUT ROWID;
                INSERT INTO settings VALUES ('global','pinned-thread-ids','[]'),
                    ('global','sentinel','"untouched"');
            """)
            db.execute("INSERT INTO settings VALUES ('global',?,?)", (CURRENT, json.dumps(OWNER)))

    def snapshot(self):
        with database(self.path) as db:
            return db.execute("SELECT * FROM settings ORDER BY scope,key").fetchall()

    def populate(self, fault=None):
        root, sibling = self.c.root, self.c.sibling
        project = dict(version=1, projectsMigrated=True, threadAssignmentsMigrated=False,
                       pendingThreadAssignmentIds=[root, sibling])
        hosts = {self.host: [sibling, root]}
        if fault == "remote":
            hosts["ssh:fixture"] = [root]
        descriptions = json.dumps({root: "history", sibling: "keep"})
        if fault == "shape":
            descriptions = json.dumps({root: {"text": "history"}, sibling: "keep"})
        if fault == "duplicate":
            descriptions = '{"%s":"first",' % root + descriptions[1:]
        with database(self.path) as db:
            db.executemany("INSERT OR REPLACE INTO settings VALUES (?,?,?)", [
                ("global", PROJECTS + OWNER, json.dumps({self.host: project})),
                ("global", MIGRATED + OWNER, json.dumps(hosts)),
                (ATOMS + OWNER, "thread-descriptions-v1", descriptions),
            ])
            if fault == "foreign":
                db.execute("INSERT INTO settings VALUES (?,?,?)",
                           (ATOMS + OTHER, "thread-descriptions-v1", json.dumps({root: "foreign"})))
            if fault == "trigger":
                db.execute("""CREATE TRIGGER collateral AFTER UPDATE ON settings
                    WHEN NEW.key != 'sentinel' BEGIN
                    UPDATE settings SET value='null' WHERE key='sentinel'; END""")
        self.initial = self.expected = self.snapshot()

    def blocked(self, outcome, *, verified=True):
        code, result = outcome
        self.c.command.assert_called_once()
        self.c.cli.assert_called_once()
        self.assertEqual(self.c.cli.call_args.args[0][1:], ["delete", "--force", self.c.root])
        self.assertEqual(self.snapshot(), self.expected)
        self.assertTrue(self.c.paths[self.c.sibling].is_file())
        self.assertNotEqual(code, 0)
        if verified:
            self.assertEqual(result["cleanup"]["status"], "complete")
            self.assertEqual(result["recents"]["status"], "checked")
            self.assertEqual(self.ui.refresh.call_count, 3)
            self.assertEqual(result.get("metadata", {}).get("status"), "pending", result)
        elif "metadata" in result:
            self.assertEqual(result["metadata"]["status"], "pending")

    def conflict(self, fault):
        self.blocked(self.ui.start(prepare=lambda: self.populate(fault)))

    def test_unknown_description_shape(self):
        self.conflict("shape")

    def test_duplicate_description_key(self):
        self.conflict("duplicate")

    def test_trigger_cannot_change_sentinel(self):
        self.conflict("trigger")

    def test_same_id_on_remote_host(self):
        self.conflict("remote")

    def test_same_id_in_other_account(self):
        self.conflict("foreign")

    def during_refresh(self, index, key, value):
        seen = []

        def observe(titles):
            seen.append(self.snapshot())
            if len(seen) == index:
                with database(self.path) as db:
                    db.execute("UPDATE settings SET value=? WHERE scope='global' AND key=?",
                               (json.dumps(value()), key))
                self.expected = self.snapshot()
            return {"refreshed": True, "remaining": []}

        self.ui.refresh.side_effect = observe
        outcome = self.ui.start(prepare=self.populate)
        self.assertGreaterEqual(len(seen), index)
        self.assertEqual(seen[:index], [self.initial] * index)
        self.assertNotEqual(self.expected, self.initial)
        return outcome

    def test_owner_changes_after_first_refresh(self):
        self.blocked(self.during_refresh(1, CURRENT, lambda: OTHER))

    def test_pin_appears_on_last_refresh(self):
        outcome = self.during_refresh(3, "pinned-thread-ids", lambda: [self.c.root])
        self.blocked(outcome, verified=False)

    def test_third_refresh_fails(self):
        good = {"refreshed": True, "remaining": []}
        self.ui.refresh.side_effect = [good, good, OSError("view lost")]
        outcome = self.ui.start(prepare=self.populate)
        self.assertEqual(self.ui.refresh.call_count, 3)
        self.assertNotEqual(outcome[1]["recents"]["status"], "checked")
        self.blocked(outcome, verified=False)

    def test_replay_after_deletion_receipt_revoked(self):
        code, result = self.ui.start(prepare=self.populate)
        self.assertEqual((code, result["recents"]["status"]), (0, "checked"))
        with self.subTest(stage="initial cleanup"):
            self.assertNotIn(self.c.root, str(self.snapshot()))
            self.assertEqual(result.get("metadata", {}).get("status"), "checked")
        self.populate()
        (self.c.run_dir / f"delete-{self.c.root}.json").unlink()
        outcome = self.ui.invoke("finish")
        self.blocked(outcome, verified=False)
