"""Transactional checks for Desktop test metadata using isolated stores."""

import json
import sqlite3
import unittest
from unittest.mock import patch

import test_desktop_recents as desktop
from test_cleanup_store import database


class MetadataRaces(unittest.TestCase):
    def setUp(self):
        self.ui = desktop.DesktopRecents()
        self.addCleanup(self.ui.doCleanups)
        self.ui.setUp()
        self.c = self.ui.case
        self.store = self.c.home / ".codex-global-state.sqlite"
        self.owner = "c" * 64
        self.atoms = "electron-owner-atoms:" + self.owner
        with database(self.store) as db:
            db.executescript("""
                PRAGMA user_version=1;
                CREATE TABLE settings(scope TEXT NOT NULL, key TEXT NOT NULL,
                    value TEXT NOT NULL, PRIMARY KEY(scope, key)) WITHOUT ROWID;
            """)
            db.execute("INSERT INTO settings VALUES ('global','electron-renderer-content-owner',?)",
                       (json.dumps(self.owner),))
            db.execute("INSERT INTO settings VALUES ('global','pinned-thread-ids','[]')")

    def seed(self):
        c = self.c
        host = "local:" + str(c.home)
        self.prefix = "electron-owner-value:app-server-migrated-pinned-thread-ids-by-host:"
        with database(self.store) as db:
            db.execute("INSERT INTO settings VALUES (?,?,?)",
                       ("global", self.prefix + self.owner, json.dumps({host: [c.root, c.sibling]})))
            db.execute("INSERT INTO settings VALUES (?,?,?)", (self.atoms, "thread-descriptions-v1",
                       json.dumps({c.root: "delete this entry", c.sibling: "keep"})))
        self.previous = self.rows()

    def rows(self):
        with database(self.store) as db:
            return dict(((s, k), v) for s, k, v in db.execute("SELECT * FROM settings"))

    def interrupt_after_write(self, hook):
        original = sqlite3.connect
        changes = []

        class Monitor(sqlite3.Connection):
            def execute(connection, *args, **kwargs):
                before = connection.total_changes
                cursor = super().execute(*args, **kwargs)
                if connection.total_changes > before and not changes:
                    changes.append(True)
                    hook()
                return cursor

        def connect(path, *args, **kwargs):
            if str(path).startswith(self.store.as_uri() + "?mode=rw"):
                kwargs["factory"] = Monitor
            return original(path, *args, **kwargs)

        with patch.object(sqlite3, "connect", side_effect=connect):
            code, result = self.ui.start(prepare=self.seed)
        self.assertEqual(changes, [True])
        self.assertEqual((code, result["metadata"]["status"]), (1, "pending"))
        self.assertEqual(self.rows(), self.previous)
        self.c.cli.assert_called_once()
        self.c.command.assert_called_once()

    def test_interrupted_write_rolls_back_all_rows_and_original_finish_can_recover(self):
        def interrupt():
            raise sqlite3.OperationalError("simulated interruption after first settings update")

        self.interrupt_after_write(interrupt)
        code, result = self.ui.invoke("finish")
        self.assertEqual((code, result["metadata"]["status"]), (0, "checked"))
        self.assertFalse(any(self.c.root in value for value in self.rows().values()))
        self.c.cli.assert_called_once()
        self.c.command.assert_called_once()

    def test_new_activity_in_another_database_during_write_forces_rollback(self):
        def attach():
            self.c.link(self.c.sibling)
        self.interrupt_after_write(attach)
        with database(self.c.state) as db:
            self.assertEqual(db.execute("SELECT parent_thread_id, child_thread_id FROM thread_spawn_edges").fetchall(),
                             [(self.c.root, self.c.sibling)])

    def test_new_working_chat_description_during_refresh_is_preserved(self):
        def observe(_):
            if self.ui.refresh.call_count == 3:
                with database(self.store) as db:
                    db.execute("UPDATE settings SET value=? WHERE scope=? AND key='thread-descriptions-v1'",
                               (json.dumps({self.c.root: "old", self.c.sibling: "edited during verification"}),
                                self.atoms))
            return {"refreshed": True, "remaining": []}

        self.ui.refresh.side_effect = observe
        code, result = self.ui.start(prepare=self.seed)
        self.assertEqual(json.loads(self.rows()[self.atoms, "thread-descriptions-v1"]),
                         {self.c.sibling: "edited during verification"})
        self.assertEqual((code, result["metadata"]["status"]), (0, "checked"))

    def test_invalidated_deletion_intent_after_refresh_does_not_authorize_metadata(self):
        def observe(_):
            if self.ui.refresh.call_count == 3:
                intent = self.c.run_dir / f"delete-{self.c.root}.json"
                intent.write_text(json.dumps("0" * 64), encoding="utf-8")
            return {"refreshed": True, "remaining": []}

        self.ui.refresh.side_effect = observe
        code, result = self.ui.start(prepare=self.seed)
        self.assertEqual(code, 1)
        self.assertEqual(self.rows(), self.previous)
        self.c.cli.assert_called_once()
        self.assertNotEqual(result.get("metadata", {}).get("status"), "checked")

    def test_legacy_run_without_owner_must_not_claim_current_account(self):
        def prepare():
            self.seed()
            path = self.c.run_dir / "run.json"
            data = json.loads(path.read_bytes())
            data.pop("desktop_metadata_owner", None)
            path.write_text(json.dumps(data), encoding="utf-8")

        code, result = self.ui.start(prepare=prepare)
        self.assertEqual((code, self.rows()), (1, self.previous))
        self.assertEqual(result["metadata"]["status"], "pending")
        self.c.cli.assert_called_once()

    def test_compact_descriptions_preserve_non_target_bytes_and_order(self):
        def prepare():
            self.seed()
            self.keep = {self.c.sibling: "普通记录 🎟️ " + self.c.root, "7" * 8 + "-0000-0000-0000-" + "1" * 12: "line\n2"}
            packed = json.dumps({self.c.root: "remove", **self.keep}, ensure_ascii=False, separators=(",", ":"))
            with desktop.fixtures.database(self.store) as db:
                db.execute("UPDATE settings SET value=? WHERE scope=?", (packed, self.atoms))

        code, result = self.ui.start(prepare=prepare)
        self.assertEqual((code, result["metadata"]["status"]), (0, "checked"))
        self.assertEqual(self.rows()[self.atoms, "thread-descriptions-v1"],
                         json.dumps(self.keep, ensure_ascii=False, separators=(",", ":")))

    def test_uppercase_id_in_foreign_description_namespace_blocks_all_writes(self):
        def prepare():
            self.seed()
            with database(self.store) as db:
                db.execute("INSERT INTO settings VALUES (?, 'thread-descriptions-v1', ?)",
                           ("electron-owner-atoms:" + "a" * 64, json.dumps({self.c.root.upper(): "foreign"})))
            self.previous = self.rows()

        code, result = self.ui.start(prepare=prepare)
        self.assertEqual((code, result["metadata"]["status"]), (1, "pending"))
        self.assertEqual(self.rows(), self.previous)

    def test_pending_report_gives_safe_reason_and_never_contains_cache_values(self):
        def prepare():
            self.seed()
            with database(self.store) as db:
                db.execute("UPDATE settings SET value=? WHERE scope=?",
                           (json.dumps({self.c.root: {"invalid": "private-description"}}), self.atoms))
            self.previous = self.rows()

        code, result = self.ui.start(prepare=prepare)
        self.assertEqual((code, result["metadata"]["status"]), (1, "pending"))
        self.assertTrue(result["metadata"].get("reason"))
        self.assertNotIn("private-description", json.dumps(result))
        self.assertNotIn(self.owner, json.dumps(result))
        self.assertEqual(self.rows(), self.previous)

    def test_unrelated_payloads_are_not_loaded_as_history(self):
        def prepare():
            self.seed()
            with database(self.store) as db:
                db.execute("INSERT INTO settings VALUES ('other','large-unrelated-cache',?)", (b"opaque",))
            self.previous = self.rows()

        code, result = self.ui.start(prepare=prepare)
        self.assertEqual((code, result["metadata"]["status"]), (0, "checked"))
        self.assertEqual(self.rows()["other", "large-unrelated-cache"], b"opaque")
        self.assertFalse(any(self.c.root in str(raw) for raw in self.rows().values()))
