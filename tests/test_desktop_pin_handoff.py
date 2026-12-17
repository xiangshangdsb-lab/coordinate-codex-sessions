"""Regression checks for changing Desktop pin sources at the cleanup boundary."""

import json
import unittest
from unittest.mock import patch

import test_desktop_recents as desktop


class DesktopPinHandoff(unittest.TestCase):
    def setUp(self):
        self.ui = desktop.DesktopRecents()
        self.addCleanup(self.ui.doCleanups)
        self.ui.setUp()
        self.case = self.ui.case
        self.path = self.case.home / ".codex-global-state.sqlite"

    def make_preferences(self, values=()):
        with desktop.fixtures.database(self.path) as db:
            db.execute("CREATE TABLE settings(scope TEXT NOT NULL, key TEXT NOT NULL, "
                       "value TEXT NOT NULL, PRIMARY KEY(scope,key)) WITHOUT ROWID")
            db.execute("INSERT INTO settings VALUES ('global','pinned-thread-ids',?)",
                       (json.dumps(values),))

    def test_preferences_replaced_during_work_must_not_authorize_first_delete(self):
        self.make_preferences()
        original = self.path.with_suffix(".original")

        def replace_after_creation():
            self.path.rename(original)
            self.make_preferences()

        code, result = self.ui.start(prepare=replace_after_creation)
        self.assertEqual((code, result["cleanup"]["status"]), (1, "pending"))
        self.case.cli.assert_not_called()
        self.ui.sidebar.assert_not_called()
        self.assertTrue(self.case.paths[self.case.root].is_file())
        self.path.unlink()
        original.rename(self.path)
        code, result = self.ui.invoke("finish")
        self.assertEqual((code, result["recents"]["status"]), (0, "checked"))
        self.case.cli.assert_called_once()
        self.case.command.assert_called_once()

    def test_orphaned_sqlite_sidecar_is_not_proof_of_no_pins(self):
        sidecar = self.path.with_name(self.path.name + "-wal")
        code, result = self.ui.start(prepare=lambda: sidecar.write_bytes(b"missing primary"))
        self.assertEqual((code, result["cleanup"]["status"]), (1, "pending"))
        self.case.cli.assert_not_called()
        self.assertTrue(self.case.paths[self.case.root].is_file())
        self.assertEqual(sidecar.read_bytes(), b"missing primary")
        self.assertFalse(self.path.exists())

    def test_pin_committed_after_final_owner_probe_prevents_dispatch(self):
        self.make_preferences()
        c = self.case
        seen = []

        def on_owners(paths):
            if (c.run_dir / f"delete-{c.root}.json").exists() and not seen:
                with desktop.fixtures.database(self.path) as db:
                    db.execute("UPDATE settings SET value=?", (json.dumps([c.root]),))
                seen.append(True)
            return {"status": "no_owner_reported", "pids": []}

        c.owners.side_effect = on_owners
        code, result = self.ui.start()
        self.assertEqual(seen, [True])
        self.assertEqual((code, result["cleanup"]["status"]), (1, "pending"))
        c.cli.assert_not_called()
        self.assertTrue(c.paths[c.root].is_file())
        self.assertFalse((c.run_dir / f"delete-{c.root}.json").exists())

    def test_database_swap_during_repair_rolls_back_and_does_not_reauthorize(self):
        self.make_preferences()
        c = self.case
        store = desktop.fixtures.store
        original_repair = store._repair_catalog
        saved = self.path.with_suffix(".original")
        touched = []

        def replace(*args, **kwargs):
            if not touched:
                self.path.rename(saved)
                self.make_preferences()
                touched.append(True)
            return original_repair(*args, **kwargs)

        with patch.object(store, "_repair_catalog", side_effect=replace):
            code, result = self.ui.start()
        self.assertEqual(touched, [True])
        self.assertEqual((code, result["cleanup"]["status"]), (1, "pending"))
        row = ("local", c.root, str(c.workspace), self.ui.title)
        self.assertIn(row, c.rows())
        self.assertEqual(self.ui.invoke("finish")[1]["cleanup"]["status"], "pending")
        self.assertIn(row, c.rows())
        self.path.unlink()
        saved.rename(self.path)
        code, result = self.ui.invoke("finish")
        self.assertEqual((code, result["recents"]["status"]), (0, "checked"))
        self.assertNotIn(row, c.rows())
        c.cli.assert_called_once()
        c.command.assert_called_once()

    def test_legacy_pin_is_not_overridden_by_sqlite(self):
        self.make_preferences()
        c = self.case
        legacy = c.home / ".codex-global-state.json"
        code, result = self.ui.start(prepare=lambda: legacy.write_text(
            json.dumps({"pinned-thread-ids": [c.root]}), encoding="utf-8"))
        self.assertEqual((code, result["cleanup"]["status"]), (1, "pending"))
        self.assertTrue(c.paths[c.root].is_file())
        c.cli.assert_not_called()

    def test_unknown_settings_table_cannot_override_pin_checks(self):
        with desktop.fixtures.database(self.path) as db:
            db.execute("CREATE TABLE settings(key TEXT, data TEXT)")
        code, result = self.ui.start()
        self.assertEqual((code, result["cleanup"]["status"]), (1, "pending"))
        self.case.cli.assert_not_called()
        self.assertTrue(self.case.paths[self.case.root].is_file())

    def test_sqlite_pin_added_before_repair_preserves_the_catalog_until_unpin(self):
        self.make_preferences()
        c = self.case
        store = desktop.fixtures.store
        repair = store._repair_catalog
        attempts = []

        def pin_before_write(*args, **kwargs):
            with desktop.fixtures.database(self.path) as db:
                db.execute("UPDATE settings SET value=?", (json.dumps([c.root]),))
            attempts.append(True)
            return repair(*args, **kwargs)

        with patch.object(store, "_repair_catalog", side_effect=pin_before_write):
            code, result = self.ui.start()
        self.assertEqual(attempts, [True])
        self.assertEqual((code, result["cleanup"]["status"]), (1, "pending"))
        self.assertIn(("local", c.root, str(c.workspace), self.ui.title), c.rows())
        c.cli.assert_called_once()
        self.assertFalse(c.paths[c.root].exists())
        with desktop.fixtures.database(self.path) as db:
            db.execute("UPDATE settings SET value='[]'")
        self.assertEqual(self.ui.invoke("finish")[1]["recents"]["status"], "checked")
        c.command.assert_called_once()
        c.cli.assert_called_once()

    def test_database_swap_during_first_checkpoint_cannot_reset_initial_identity(self):
        self.make_preferences()
        saved = self.path.with_suffix(".original")
        c = self.case
        store = desktop.fixtures.store
        save = store._save
        changed = []

        def swap(path, value):
            save(path, value)
            if path.name == "session-store.json" and not changed:
                self.path.rename(saved)
                self.make_preferences()
                changed.append(True)

        with patch.object(store, "_save", side_effect=swap):
            code, result = self.ui.start()
        self.assertEqual(changed, [True])
        self.assertEqual((code, result["cleanup"]["status"]), (1, "pending"))
        c.cli.assert_not_called()
        self.assertTrue(c.paths[c.root].is_file())
        self.path.unlink()
        saved.rename(self.path)
        self.assertEqual(self.ui.invoke("finish")[1]["recents"]["status"], "checked")
        c.command.assert_called_once()
        c.cli.assert_called_once()

    def test_order_alone_cannot_authorize_after_loss_of_the_last_pin_source(self):
        self.make_preferences()
        c = self.case
        legacy = c.home / ".codex-global-state.json"
        changed = []

        def prepare():
            with desktop.fixtures.database(c.state) as db:
                db.execute("ALTER TABLE threads RENAME COLUMN is_pinned TO unknown_flag")
            with desktop.fixtures.database(self.path) as db:
                db.execute("UPDATE settings SET key='app-server-pinned-thread-order-v1'")

        def drop_at_last_owner_check(paths):
            if not changed and (c.run_dir / f"delete-{c.root}.json").exists():
                legacy.unlink()
                changed.append(True)
            return {"status": "no_owner_reported", "pids": []}

        c.owners.side_effect = drop_at_last_owner_check
        code, result = self.ui.start(prepare=prepare)
        self.assertEqual(changed, [True])
        self.assertEqual((code, result["cleanup"]["status"]), (1, "pending"))
        c.cli.assert_not_called()
        self.assertTrue(c.paths[c.root].is_file())
        self.assertFalse((c.run_dir / f"delete-{c.root}.json").exists())

    def test_new_sqlite_pin_while_decoding_wal_snapshot_stops_dispatch(self):
        c = self.case
        self.make_preferences()
        with desktop.fixtures.database(self.path) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        decode = json.loads
        observed = []
        armed = []

        def prepare():
            self.original_list = json.dumps([c.sibling])
            with desktop.fixtures.database(self.path) as db:
                db.execute("UPDATE settings SET value=?", (self.original_list,))

        def arm(paths):
            if (c.run_dir / f"delete-{c.root}.json").exists():
                armed.append(True)
            return {"status": "no_owner_reported", "pids": []}

        def decode_at_commit(value, *args, **kwargs):
            if armed and not observed and value == self.original_list:
                with desktop.fixtures.database(self.path) as db:
                    db.execute("UPDATE settings SET value=?", (json.dumps([c.root]),))
                observed.append(True)
            return decode(value, *args, **kwargs)

        c.owners.side_effect = arm
        with patch.object(json, "loads", side_effect=decode_at_commit):
            code, result = self.ui.start(prepare=prepare)
        self.assertEqual(observed, [True])
        self.assertEqual((code, result["cleanup"]["status"]), (1, "pending"))
        c.cli.assert_not_called()
        self.assertTrue(c.paths[c.root].is_file())

    def test_last_preference_read_cannot_hide_new_source_activity(self):
        self.make_preferences()
        c = self.case
        store = desktop.fixtures.store
        check = store.check_preference_pins
        changed = []
        armed = []

        def last_owner(paths):
            if (c.run_dir / f"delete-{c.root}.json").exists():
                armed.append(True)
            return {"status": "no_owner_reported", "pids": []}

        def update_after_pin_check(*args, **kwargs):
            check(*args, **kwargs)
            if armed and not changed:
                with desktop.fixtures.database(c.state) as db:
                    db.execute("UPDATE threads SET name='new work' WHERE id=?", (c.root,))
                changed.append(True)

        c.owners.side_effect = last_owner
        with patch.object(store, "check_preference_pins", side_effect=update_after_pin_check):
            code, result = self.ui.start()
        self.assertEqual(changed, [True])
        self.assertEqual((code, result["cleanup"]["status"]), (1, "pending"))
        c.cli.assert_not_called()
        self.assertTrue(c.paths[c.root].is_file())

    def test_missing_start_record_must_not_let_a_replacement_rebind(self):
        self.make_preferences()
        c = self.case
        store = desktop.fixtures.store
        save = store._save
        swapped = []

        def swap(path, value):
            save(path, value)
            if path.name == "session-store.json" and not swapped:
                (c.run_dir / "run.json").rename(c.run_dir / "original.json")
                self.path.rename(self.path.with_suffix(".original"))
                self.make_preferences()
                swapped.append(True)

        with patch.object(store, "_save", side_effect=swap):
            code, result = self.ui.start()
        self.assertEqual(swapped, [True])
        self.assertEqual((code, result["cleanup"]["status"]), (1, "pending"))
        c.cli.assert_not_called()
        self.assertTrue(c.paths[c.root].is_file())

    def test_account_only_pin_list_is_not_global_clearance(self):
        self.make_preferences()
        c = self.case

        def prepare():
            with desktop.fixtures.database(c.state) as db:
                db.execute("ALTER TABLE threads RENAME COLUMN is_pinned TO unknown_flag")
            (c.home / ".codex-global-state.json").unlink()
            with desktop.fixtures.database(self.path) as db:
                db.execute("UPDATE settings SET scope='other-account'")

        code, result = self.ui.start(prepare=prepare)
        self.assertEqual((code, result["cleanup"]["status"]), (1, "pending"))
        c.cli.assert_not_called()
        self.assertTrue(c.paths[c.root].is_file())
