"""Exercise sealed test cleanup against disposable state and Desktop catalogs."""

from contextlib import closing, contextmanager, ExitStack, redirect_stdout
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import test_cleanup as launcher
import test_session_store as store


@contextmanager
def database(path):
    with closing(sqlite3.connect(path)) as db, db:
        yield db


def link_test_directory(target, link):
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


class IdleLeafProofTests(unittest.TestCase):
    def test_host_must_agree_on_complete_idle_history(self):
        from unittest.mock import call

        tid, parent, first, middle, last, other = (str(uuid4()) for _ in range(6))
        with TemporaryDirectory() as tmp, patch("peer_rpc.PeerRPC") as peer:
            workspace = Path(tmp).resolve()
            rpc = peer.return_value.__enter__.return_value
            read = call._request("thread/read", {"threadId": tid, "includeTurns": True})
            listing = call._request("thread/turns/list", {"threadId": tid, "limit": 100})

            def completed(*ids):
                return [{"id": value, "status": "completed"} for value in ids]

            def check(valid=False, *, history=None, data=None, cursor=None, error=None, **fields):
                thread = dict(id=tid, parentThreadId=parent, cwd=str(workspace), ephemeral=False,
                              status={"type": "notLoaded"}, turns=completed(first, middle, last))
                thread.update(fields)
                if history is not None:
                    thread["turns"] = history
                page = {"data": completed(last, middle, first) if data is None else data,
                        "nextCursor": cursor}
                if error == "missing cursor":
                    del page["nextCursor"]
                if error == "missing data":
                    del page["data"]
                rpc.reset_mock()
                rpc._request.side_effect = [
                    RuntimeError("read failed") if error == "read" else {"thread": thread},
                    RuntimeError("list failed") if error == "list" else page,
                ]
                with self.subTest(thread=thread, page=page, error=error):
                    args = (workspace / "fake.exe", workspace, tid, parent, last)
                    if valid:
                        store._confirm_idle_leaf(*args)
                        self.assertEqual(rpc.mock_calls, [read, listing])
                    else:
                        with self.assertRaises(store.Hold):
                            store._confirm_idle_leaf(*args)
                        self.assertIn(rpc.mock_calls, ([read], [read, listing]))

            check(valid=True)
            for error in ("read", "list", "missing data", "missing cursor"):
                check(error=error)
            check(cursor="more")
            check(id=other)
            check(parentThreadId=other)
            check(cwd=str(workspace / "other"))
            check(status={"type": "active"})
            check(ephemeral=True)
            check(history=[], data=[])
            check(data=completed(last, middle))
            check(history=completed(middle, last))
            check(data=completed(last, first, middle))
            check(data=completed(last, other, first))
            check(history=completed(first, first, last), data=completed(last, first, first))
            check(history=completed(first, middle, other), data=completed(other, middle, first))
            for status in ("inProgress", "failed", "interrupted"):
                bad = completed(first, middle, last)
                bad[1]["status"] = status
                check(history=bad)
                check(data=bad[::-1])
                check(history=bad, data=bad[::-1])


class StoreRootTests(unittest.TestCase):
    def test_configured_archive_root_allows_only_the_root_junction(self):
        with TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            actual = home / "archive-volume"
            actual.mkdir()
            archive = home / "archived_sessions"
            link_test_directory(actual, archive)
            tid = str(uuid4())
            name = f"rollout-2026-01-01T01-02-03-{tid}.jsonl"
            self.assertEqual(store._paths(home, archive / name, tid)[0], actual / name)
            self.assertIn(actual / name, store._paths(home, home / "sessions" / name, tid))
            external = home / "outside"
            external.mkdir()
            link_test_directory(external, actual / "nested")
            with self.assertRaises(store.Hold):
                store._paths(home, archive / "nested" / name, tid)


class CleanupStoreTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        base = Path(self.stack.enter_context(TemporaryDirectory())).resolve()
        self.home, self.workspace, self.run_dir = base / "home", base / "project", base / "receipts"
        for path in (self.workspace, self.home / "sessions", self.home / "archived_sessions",
                     self.home / "thread-writer-locks", self.home / "sqlite"):
            path.mkdir(parents=True)
        self.state = self.home / "state_5.sqlite"
        self.catalog = self.home / "sqlite" / "codex.db"
        with database(self.state) as db:
            db.executescript("""
                CREATE TABLE threads (id TEXT PRIMARY KEY, cwd TEXT, rollout_path TEXT,
                    name TEXT, created_at INTEGER, is_pinned INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE thread_spawn_edges (parent_thread_id TEXT, child_thread_id TEXT, status TEXT);
            """)
        with database(self.catalog) as db:
            db.executescript("""
                CREATE TABLE local_thread_catalog (host_id TEXT, thread_id TEXT, cwd TEXT, display_title TEXT,
                    PRIMARY KEY(host_id, thread_id));
                CREATE TABLE local_thread_catalog_scan_checkpoints (host_id TEXT, checkpoint TEXT, failed_at TEXT);
                CREATE TABLE local_thread_catalog_scan_entries (host_id TEXT, thread_id TEXT, removed INTEGER);
            """)
        (self.home / ".codex-global-state.json").write_text('{"pinned-thread-ids":[]}', encoding="utf-8")
        cli = base / ("codex.exe" if os.name == "nt" else "codex")
        cli.touch(mode=0o700)
        self.stack.enter_context(patch.dict(os.environ, {
            "CODEX_HOME": str(self.home), "CODEX_SQLITE_HOME": str(self.home),
            "CODEX_THREAD_ID": "", "COORDINATE_CODEX_BIN": str(cli),
        }))
        self.stack.enter_context(patch("shutil.which", return_value=str(cli)))
        self.command = self.stack.enter_context(patch.object(launcher, "_run_command"))
        self.cli = self.stack.enter_context(patch.object(store.subprocess, "run", side_effect=self.delete_source))
        self.owners = self.stack.enter_context(patch.object(store, "_owners", return_value={
            "status": "no_owner_reported", "pids": [],
        }))
        self.paths = {}
        # Use one clock for the sealed interval and transcript timestamps.
        self.now = time.time()
        self.stack.enter_context(patch.object(launcher.time, "time", side_effect=self.tick))

    def tick(self):
        self.now += 0.01
        return self.now

    def add_thread(self, *, parent=None, active=False, catalog=True):
        thread, turn = str(uuid4()), str(uuid4())
        now = datetime.fromtimestamp(time.time(), timezone.utc)
        source = {"subagent": {"thread_spawn": {"parent_thread_id": parent, "depth": 1}}} if parent else "cli"
        path = self.home / "sessions" / f"rollout-{now:%Y-%m-%dT%H-%M-%S}-{thread}.jsonl"
        self.paths[thread] = path
        events = [("session_meta", {"id": thread, "cwd": str(self.workspace), "source": source,
                                    "timestamp": now.isoformat()}),
                  ("event_msg", {"type": "task_started", "turn_id": turn})]
        if not active:
            events.append(("event_msg", {"type": "task_complete", "turn_id": turn}))
        with path.open("w", encoding="utf-8") as stream:
            for kind, payload in events:
                stream.write(json.dumps({"timestamp": now.isoformat(), "type": kind, "payload": payload}) + "\n")
        with database(self.state) as db:
            db.execute("INSERT INTO threads(id,cwd,rollout_path,name,created_at) VALUES(?,?,?,'same title',?)",
                       (thread, str(self.workspace), str(path), int(now.timestamp())))
        if catalog:
            self.add_catalog(thread)
        return thread

    def link(self, child, *, parent=None):
        with database(self.state) as db:
            db.execute("INSERT INTO thread_spawn_edges VALUES(?,?,'running')", (parent or self.root, child))

    def add_catalog(self, thread, host="local", title="same title"):
        with database(self.catalog) as db:
            db.execute("INSERT INTO local_thread_catalog(host_id,thread_id,cwd,display_title) VALUES(?,?,?,?)",
                       (host, thread, str(self.workspace), title))

    def set_local_title(self, thread, title):
        with database(self.catalog) as db:
            db.execute("UPDATE local_thread_catalog SET display_title=? WHERE host_id='local' AND thread_id=?",
                       (title, thread))

    def set_titles(self, thread, name, display_title):
        with database(self.state) as db:
            db.execute("UPDATE threads SET name=? WHERE id=?", (name, thread))
        self.set_local_title(thread, display_title)

    def rows(self):
        with database(self.catalog) as db:
            return set(db.execute("SELECT host_id,thread_id,cwd,display_title FROM local_thread_catalog"))

    def remove_source(self):
        self.paths[self.root].unlink()
        with database(self.state) as db:
            db.execute("DELETE FROM threads WHERE id=?", (self.root,))

    def delete_source(self, args, **kwargs):
        self.assertEqual(args[1:], ["delete", "--force", self.root])
        self.assertEqual(Path(kwargs["env"]["CODEX_HOME"]), self.home)
        self.remove_source()
        return subprocess.CompletedProcess(args, 0, stdout=b"", stderr=b"")

    def invoke(self, action, *args):
        with redirect_stdout(io.StringIO()) as output:
            code = launcher.main([action, "--run-dir", str(self.run_dir), *args])
        receipt = json.loads(output.getvalue())
        self.assertEqual(receipt["test"], {"status": "passed", "exit_code": 0})
        cleanup = receipt["cleanup"]
        self.assertEqual(code, 0 if cleanup["status"] == "complete" else 1)
        return cleanup

    def start(self, prepare=None):
        def harness(command, workspace, env):
            self.root = self.add_thread()
            self.sibling = self.add_thread(active=True)
            self.lock = self.home / "thread-writer-locks" / f"{self.root}.lock"
            with patch.dict(os.environ, env):
                launcher.record_created(workspace, self.root)
            if prepare:
                prepare()
            return {"status": "passed", "exit_code": 0}

        self.command.side_effect = harness
        return self.invoke("run", "--workspace", str(self.workspace), "--", "fixture-test")

    def test_completed_finish_rechecks_exact_local_projection(self):
        def prepare():
            self.add_catalog(self.root, host="remote")
            self.sibling_bytes = self.paths[self.sibling].read_bytes()

        self.assertEqual(self.start(prepare)["status"], "complete")
        expected = {("remote", self.root, str(self.workspace), "same title"),
                    ("local", self.sibling, str(self.workspace), "same title")}
        self.assertEqual(self.rows(), expected)
        self.add_catalog(self.root)
        for _ in range(2):
            self.assertEqual(self.invoke("finish")["status"], "complete")
            self.assertEqual(self.rows(), expected)
        self.cli.assert_called_once()
        self.command.assert_called_once()
        with database(self.state) as db:
            self.assertEqual(db.execute("SELECT id FROM threads").fetchall(), [(self.sibling,)])
        self.assertEqual(self.paths[self.sibling].read_bytes(), self.sibling_bytes)

    def remove_leaf(self, args, **kwargs):
        thread = args[-1]
        with database(self.state) as db:
            self.assertIsNone(db.execute(
                "SELECT 1 FROM thread_spawn_edges WHERE parent_thread_id=?", (thread,)
            ).fetchone())
            db.execute("DELETE FROM thread_spawn_edges WHERE child_thread_id=?", (thread,))
            db.execute("DELETE FROM threads WHERE id=?", (thread,))
        self.paths[thread].unlink()
        return subprocess.CompletedProcess(args, 0, stdout=b"", stderr=b"")

    def test_catalog_reappearing_during_parent_retry_is_rechecked_without_another_delete(self):
        def prepare():
            self.child = self.add_thread(parent=self.root)
            self.link(self.child)

        def remove(args, **kwargs):
            response = self.remove_leaf(args, **kwargs)
            if args[-1] == self.child:
                self.lock.touch()
            return response

        def refresh(paths):
            if self.lock in paths:
                self.lock.unlink()
                self.add_catalog(self.child)
            return self.owners.return_value

        self.cli.side_effect = remove
        self.owners.side_effect = refresh
        with patch.object(store.time, "sleep") as pause:
            outcome = self.start(prepare)
        pause.assert_called_once()
        self.assertEqual(outcome["status"], "complete", outcome)
        self.assertFalse(outcome["results"][self.child]["catalog"]["present"])
        self.assertTrue(outcome["results"][self.child]["catalog"]["repaired"])
        self.assertEqual(self.rows(), {("local", self.sibling, str(self.workspace), "same title")})
        self.assertEqual(self.invoke("finish")["status"], "complete")
        self.assertEqual([call.args[0][-1] for call in self.cli.call_args_list], [self.child, self.root])

    def test_child_pinned_during_parent_cleanup_stays_pending_until_released(self):
        preferences = self.home / ".codex-global-state.json"

        def prepare():
            self.child = self.add_thread(parent=self.root)
            self.link(self.child)

        def refresh_during_delete(args, **kwargs):
            if args[-1] == self.root:
                self.add_catalog(self.child)
                preferences.write_text(json.dumps({"pinned-thread-ids": [self.child]}), encoding="utf-8")
            return self.remove_leaf(args, **kwargs)

        self.cli.side_effect = refresh_during_delete
        outcome = self.start(prepare)
        self.assertEqual(outcome["status"], "pending")
        self.assertIn("pinned", outcome["results"][self.child]["reason"])
        self.assertIn(("local", self.child, str(self.workspace), "same title"), self.rows())
        self.assertEqual(self.invoke("finish")["status"], "pending")
        preferences.write_text('{"pinned-thread-ids":[]}', encoding="utf-8")
        self.assertEqual(self.invoke("finish")["status"], "complete")
        self.assertEqual(self.rows(), {("local", self.sibling, str(self.workspace), "same title")})
        self.assertEqual([call.args[0][-1] for call in self.cli.call_args_list], [self.child, self.root])

    def test_late_ancestor_owner_is_reported_on_the_ancestor(self):
        def prepare():
            self.child = self.add_thread(parent=self.root)
            self.link(self.child)

        resolve_cli = store._delete_cli

        def lock_parent(workspace, env):
            self.lock.touch()
            return resolve_cli(workspace, env)

        owner = {"status": "owner_reported", "pids": [13131]}
        self.owners.side_effect = lambda paths: owner if self.lock in paths else self.owners.return_value
        with patch.object(store, "_delete_cli", side_effect=lock_parent), patch.object(store.time, "sleep") as pause:
            outcome = self.start(prepare)
        results = outcome["results"]
        self.assertEqual(outcome["status"], "pending")
        self.assertEqual(results[self.root]["lock_owners"], owner)
        self.assertEqual(results[self.root]["existing_lock_markers"], [str(self.lock)])
        self.assertIn(self.root, results[self.child]["reason"])
        self.cli.assert_not_called()
        pause.assert_not_called()

    def test_pinned_child_blocks_marker_wait_without_using_another_roots_budget(self):
        def harness(command, workspace, env):
            # Receipts are processed in UUID order. Put the blocked root first.
            self.root, self.other = sorted((self.add_thread(), self.add_thread()))
            self.child = self.add_thread(parent=self.root)
            self.link(self.child)
            with patch.dict(os.environ, env):
                for root in (self.root, self.other):
                    launcher.record_created(workspace, root)
            with database(self.state) as db:
                db.execute("UPDATE threads SET is_pinned=1 WHERE id=?", (self.child,))
            self.lock = self.home / "thread-writer-locks" / f"{self.root}.lock"
            self.other_lock = self.lock.with_name(f"{self.other}.lock")
            self.lock.touch()
            self.other_lock.touch()
            return {"status": "passed", "exit_code": 0}

        def release_other(paths):
            if self.other_lock in paths:
                self.other_lock.unlink()
            return self.owners.return_value

        self.command.side_effect = harness
        self.cli.side_effect = self.remove_leaf
        self.owners.side_effect = release_other
        with patch.object(store.time, "sleep") as pause:
            outcome = self.invoke("run", "--workspace", str(self.workspace), "--", "fixture-test")
        self.assertEqual(outcome["status"], "pending")
        self.assertIn("pinned", outcome["results"][self.child].get("reason", ""))
        self.assertEqual(outcome["results"][self.other]["status"], "complete")
        self.assertTrue(self.lock.exists())
        pause.assert_called_once()
        self.assertEqual([call.args[0][-1] for call in self.cli.call_args_list], [self.other])

    def test_preflight_records_original_observations_separately_from_final_results(self):
        outcome = self.start()
        snapshot = json.loads((self.run_dir / "session-store.json").read_text(encoding="utf-8"))
        self.assertEqual(snapshot["last_result"], outcome)
        before = snapshot["preflight"][self.root]
        self.assertTrue(before["catalog"]["present"])
        self.assertNotIn("cli_exit_code", before)
        self.assertFalse(outcome["results"][self.root]["catalog"]["present"])

    def test_multilevel_tree_is_removed_leaf_first_and_finish_does_not_delete_twice(self):
        def prepare():
            child = self.add_thread(parent=self.root)
            grandchild = self.add_thread(parent=child)
            self.link(child)
            self.link(grandchild, parent=child)
            self.order = [grandchild, child, self.root]
            self.add_catalog(grandchild, host="remote")

        self.cli.side_effect = self.remove_leaf
        self.assertEqual(self.start(prepare)["status"], "complete")
        self.assertEqual(self.invoke("finish")["status"], "complete")
        self.assertEqual(self.invoke("finish")["status"], "complete")
        self.assertEqual([call.args[0][-1] for call in self.cli.call_args_list], self.order)
        self.command.assert_called_once()
        self.assertEqual(self.rows(), {("remote", self.order[0], str(self.workspace), "same title"),
                                       ("local", self.sibling, str(self.workspace), "same title")})
        self.assertTrue(self.paths[self.sibling].is_file())

    def test_long_titles_allow_tree_cleanup_and_reappearing_local_projection(self):
        root_name = "会话清理交接记录" * 11
        child_name = "child cleanup receipt " * 4 + "review"
        root_display = root_name[:79] + "…"
        child_display = child_name[:79] + "…"

        def prepare():
            self.child = self.add_thread(parent=self.root)
            self.link(self.child)
            self.set_titles(self.root, root_name, root_display)
            self.set_titles(self.child, child_name, child_display)
            self.add_catalog(self.child, host="remote", title=child_display)

        self.cli.side_effect = self.remove_leaf
        outcome = self.start(prepare)
        self.assertEqual(outcome["status"], "complete", outcome)
        survivors = {("remote", self.child, str(self.workspace), child_display),
                     ("local", self.sibling, str(self.workspace), "same title")}
        self.assertEqual(self.rows(), survivors)
        with database(self.state) as db:
            self.assertEqual(db.execute("SELECT id FROM threads").fetchall(), [(self.sibling,)])
        self.add_catalog(self.child, title=child_display)
        for _ in range(2):
            outcome = self.invoke("finish")
            self.assertEqual(outcome["status"], "complete", outcome)
            self.assertEqual(self.rows(), survivors)
        self.assertEqual([call.args[0][1:] for call in self.cli.call_args_list],
                         [["delete", "--force", self.child], ["delete", "--force", self.root]])
        self.command.assert_called_once()

    def test_unverified_long_title_projections_block_deletion_and_orphan_repair(self):
        name = "0123456789" * 9

        def check_projections(source_present):
            for display in (name[:79], name[:78] + "…", name[:80] + "…", name[:79] + "...",
                            name[:78] + "X…", "renamed chat"):
                with self.subTest(display=display, source_present=source_present):
                    self.set_local_title(self.root, display)
                    outcome = self.invoke("finish")
                    self.assertEqual(outcome["status"], "pending", outcome)
                    self.assertIn("title", outcome["results"][self.root]["reason"])
                    self.assertEqual(self.paths[self.root].is_file(), source_present)
                    self.assertIn(("local", self.root, str(self.workspace), display), self.rows())

        self.freeze_after_failed_delete(lambda: self.set_titles(self.root, name, name))
        self.cli.side_effect = self.delete_source
        check_projections(source_present=True)
        self.cli.assert_not_called()
        self.set_local_title(self.root, name)
        outcome = self.invoke("finish")
        self.assertEqual(outcome["status"], "complete", outcome)
        self.add_catalog(self.root)
        check_projections(source_present=False)
        self.cli.assert_called_once()

    def test_eighty_character_name_requires_the_full_catalog_title(self):
        name = "0123456789" * 8
        display = name[:79] + "…"
        outcome = self.start(lambda: self.set_titles(self.root, name, display))
        self.assertEqual(outcome["status"], "pending", outcome)
        self.assertIn("title", outcome["results"][self.root]["reason"])
        self.assertIn(("local", self.root, str(self.workspace), display), self.rows())
        self.cli.assert_not_called()

    def test_renamed_source_with_same_desktop_preview_stays_pending(self):
        name = "0123456789" * 9
        self.freeze_after_failed_delete(lambda: self.set_titles(self.root, name, name))
        self.cli.side_effect = self.delete_source
        display = name[:79] + "…"
        self.set_titles(self.root, name + " revised", display)
        outcome = self.invoke("finish")
        self.assertEqual(outcome["status"], "pending", outcome)
        self.assertIn("title", outcome["results"][self.root]["reason"])
        self.assertTrue(self.paths[self.root].is_file())
        self.assertIn(("local", self.root, str(self.workspace), display), self.rows())
        self.cli.assert_not_called()

    def test_old_sqlite_catalog_without_table_list_still_checks_foreign_keys_and_triggers(self):
        class Legacy(sqlite3.Connection):
            def execute(self, sql, *args):
                if "table_list" in sql.lower():
                    raise sqlite3.OperationalError("no such table: pragma_table_list")
                return super().execute(sql, *args)

        connect = sqlite3.connect

        def legacy(*args, **kwargs):
            return connect(*args, factory=Legacy, **kwargs)

        with patch.object(sqlite3, "sqlite_version_info", (3, 35, 5)), patch.object(sqlite3, "connect", legacy):
            with database(self.catalog) as db:
                db.executescript("""
                    CREATE TABLE saved(host, thread, FOREIGN KEY(host,thread)
                        REFERENCES local_thread_catalog(host_id,thread_id) ON DELETE CASCADE);
                    CREATE TRIGGER clear_all AFTER DELETE ON local_thread_catalog
                        BEGIN DELETE FROM local_thread_catalog; END;
                """)
            self.assertEqual(self.start()["status"], "pending")
            self.assertEqual(len(self.rows()), 2, "unsafe catalog edit")
            with database(self.catalog) as db:
                db.execute("DROP TRIGGER clear_all")
            self.assertEqual(self.invoke("finish")["status"], "pending")
            self.assertEqual(len(self.rows()), 2, "unsafe catalog edit")
            with database(self.catalog) as db:
                db.execute("DROP TABLE saved")
            self.assertEqual(self.invoke("finish")["status"], "complete")
            self.assertEqual(self.rows(), {("local", self.sibling, str(self.workspace), "same title")})
            self.cli.assert_called_once()
            self.command.assert_called_once()

    def test_existing_catalog_disappears_then_returns_on_retry(self):
        moved = self.catalog.with_suffix(".moved")
        outcome = self.start(lambda: self.catalog.rename(moved))
        self.assertEqual(outcome["status"], "pending")
        self.assertIn("database unavailable", outcome["results"][self.root]["reason"])
        self.cli.assert_not_called()
        moved.rename(self.catalog)
        self.assertEqual(self.invoke("finish")["status"], "complete")
        self.command.assert_called_once()

    def test_unreadable_or_unknown_catalog_stays_pending(self):
        def unknown_table():
            with database(self.catalog) as db:
                db.execute("ALTER TABLE local_thread_catalog RENAME TO unknown_catalog")

        for damage in (lambda: self.catalog.write_bytes(b"not a SQLite database"), unknown_table):
            with self.subTest(damage=damage):
                previous = self.catalog.read_bytes()
                outcome = self.start(damage)
                self.assertEqual(outcome["status"], "pending")
                self.assertTrue(self.paths[self.root].is_file())
                self.cli.assert_not_called()
                self.catalog.write_bytes(previous)
                self.run_dir = self.run_dir.with_name(self.run_dir.name + "-next")

    def start_cli_only(self, *, pin_evidence=True, prepare=None):
        def harness(command, workspace, env):
            self.home = Path(env["CODEX_HOME"])
            self.assertEqual(self.home, self.run_dir / "cli-home")
            self.assertEqual(Path(env["CODEX_SQLITE_HOME"]), self.home)
            self.assertEqual(list(self.home.iterdir()), [])
            (self.home / "sessions").mkdir()
            self.state = self.home / "state_5.sqlite"
            self.catalog = self.home / "sqlite" / "codex.db"
            with database(self.state) as db:
                db.executescript("""
                    CREATE TABLE threads (id TEXT PRIMARY KEY, cwd TEXT, rollout_path TEXT,
                        name TEXT, created_at INTEGER);
                    CREATE TABLE thread_spawn_edges (parent_thread_id TEXT, child_thread_id TEXT, status TEXT);
                """)
                if pin_evidence is not False:
                    definition = "INTEGER NOT NULL DEFAULT 0" if pin_evidence else "INTEGER"
                    db.execute(f"ALTER TABLE threads ADD COLUMN is_pinned {definition}")
            self.root = self.add_thread(catalog=False)
            self.sibling = self.add_thread(catalog=False)
            with patch.dict(os.environ, env):
                launcher.record_created(workspace, self.root)
            if prepare:
                prepare()
            return {"status": "passed", "exit_code": 0}

        self.command.side_effect = harness
        return self.invoke("run", "--workspace", str(self.workspace), "--cli-only", "--", "fixture-test")

    def test_fresh_bound_cli_home_completes_without_a_desktop_catalog(self):
        outcome = self.start_cli_only()
        self.assertEqual(outcome["status"], "complete")
        self.assertEqual(outcome["results"][self.root]["catalog"], {"status": "not_applicable"})
        self.assertEqual(self.invoke("finish")["status"], "complete")
        self.assertTrue(self.paths[self.sibling].is_file())
        self.cli.assert_called_once()
        self.command.assert_called_once()

    def test_cli_only_without_supported_pin_evidence_stays_pending(self):
        outcome = self.start_cli_only(pin_evidence=False)
        self.assertEqual(outcome["status"], "pending")
        self.assertIn("no supported local pin state", outcome["results"][self.root]["reason"])
        self.assertTrue(self.paths[self.root].is_file())
        self.cli.assert_not_called()

    def test_cli_only_with_unknown_pin_flag_stays_pending(self):
        outcome = self.start_cli_only(pin_evidence=None)
        self.assertEqual(outcome["status"], "pending")
        self.assertIn("no supported local pin state", outcome["results"][self.root]["reason"])
        self.assertTrue(self.paths[self.root].is_file())
        self.cli.assert_not_called()

    def test_desktop_finish_requires_pin_evidence_after_the_source_is_gone(self):
        with database(self.state) as db:
            db.execute("ALTER TABLE threads DROP COLUMN is_pinned")
        (self.home / ".codex-global-state.json").unlink()
        with database(self.catalog) as db:
            db.execute("ALTER TABLE local_thread_catalog ADD COLUMN is_pinned INTEGER DEFAULT 0")

        self.assertEqual(self.start()["status"], "complete")
        self.assertEqual(self.invoke("finish")["status"], "complete")
        with database(self.catalog) as db:
            db.execute("ALTER TABLE local_thread_catalog DROP COLUMN is_pinned")
        outcome = self.invoke("finish")
        self.assertEqual(outcome["status"], "pending")
        self.assertIn("no supported local pin state", outcome["results"][self.root]["reason"])
        self.cli.assert_called_once()

    def test_cli_only_never_downgrades_a_catalog_it_already_observed(self):
        def add_unreadable_catalog():
            self.catalog.parent.mkdir()
            self.catalog.write_bytes(b"not a SQLite database")

        self.assertEqual(self.start_cli_only(prepare=add_unreadable_catalog)["status"], "pending")
        self.catalog.unlink()
        outcome = self.invoke("finish")
        self.assertEqual(outcome["status"], "pending")
        self.assertIn("database unavailable", outcome["results"][self.root]["reason"])
        self.cli.assert_not_called()

    def test_generic_delete_error_reports_writer_owner_then_retries_after_release(self):
        def busy(args, **kwargs):
            self.held = self.stack.enter_context(self.lock.open("wb"))
            return subprocess.CompletedProcess(args, 1, stdout=b"", stderr=b"failed to delete session")

        def owners(paths):
            if self.lock.exists() and self.lock in map(Path, paths):
                return {"status": "owner_reported", "pids": [1234]}
            return {"status": "no_owner_reported", "pids": []}

        self.owners.side_effect = owners
        self.cli.side_effect = busy
        result = self.start()
        self.assertEqual(result["status"], "pending")
        self.assertIn(1234, result["results"][self.root]["lock_owners"]["pids"])
        self.assertEqual(self.invoke("finish")["status"], "pending")
        self.cli.assert_called_once()
        self.assertTrue(self.lock.exists())
        self.held.close()
        self.lock.unlink()  # Simulate release by the fixture's writer.
        self.cli.side_effect = self.delete_source
        self.assertEqual(self.invoke("finish")["status"], "complete")
        self.command.assert_called_once()

    def test_run_completes_after_an_unowned_writer_marker_is_released(self):
        released = False

        def release_observed_marker(paths):
            nonlocal released
            if not released and self.lock in map(Path, paths):
                # Preflight has observed the marker. Simulate the writer releasing it.
                self.cli.assert_not_called()
                self.lock.unlink()
                released = True
            return self.owners.return_value

        self.owners.side_effect = release_observed_marker
        outcome = self.start(lambda: self.lock.touch())

        self.assertTrue(released, "preflight did not observe the writer marker")
        self.command.assert_called_once()
        self.assertEqual(outcome["status"], "complete", outcome)
        self.cli.assert_called_once()
        self.assertFalse(self.paths[self.root].exists())
        self.assertEqual(self.rows(), {("local", self.sibling, str(self.workspace), "same title")})

    def test_run_waits_for_unowned_writer_marker_released_after_two_seconds(self):
        self._check_marker_release(2.0)

    def test_run_waits_for_unowned_writer_marker_released_after_four_and_a_half_seconds(self):
        self._check_marker_release(4.5)

    def _check_marker_release(self, release_after):
        elapsed = 0.0

        def advance(seconds):
            nonlocal elapsed
            if elapsed < release_after <= elapsed + seconds:
                self.cli.assert_not_called()
                self.lock.unlink()  # The fixture's writer releases its marker.
            elapsed += seconds

        self.owners.side_effect = [self.owners.return_value] * 64
        with patch.multiple(store.time, monotonic=lambda: elapsed, sleep=advance):
            outcome = self.start(lambda: self.lock.touch())
        self.assertGreaterEqual(elapsed, release_after, "cleanup returned before the fixture released its marker")
        self.assertEqual(outcome["status"], "complete", outcome)
        self.assertFalse(self.lock.exists())
        self.assertFalse(self.paths[self.root].exists())
        self.assertEqual(self.rows(), {("local", self.sibling, str(self.workspace), "same title")})
        self.assertEqual(self.invoke("finish")["status"], "complete")
        self.cli.assert_called_once()
        self.command.assert_called_once()

    def test_owner_appearing_during_marker_wait_stops_cleanup(self):
        owner = {"status": "owner_reported", "pids": [1234]}
        elapsed = 0.0

        def advance(seconds):
            nonlocal elapsed
            self.assertLess(elapsed, 4.5, "cleanup kept waiting after the owner appeared")
            elapsed += seconds
            if elapsed >= 4.5:
                self.owners.return_value = owner

        with patch.multiple(store.time, monotonic=lambda: elapsed, sleep=advance):
            outcome = self.start(lambda: self.lock.touch())
        self.assertEqual(outcome["status"], "pending")
        self.assertEqual(outcome["results"][self.root]["lock_owners"], owner)
        self.cli.assert_not_called()
        self.assertTrue(self.lock.exists())
        self.assertTrue(self.paths[self.root].is_file())

    def test_persistent_unowned_writer_marker_reaches_pending_without_deleting(self):
        # Limit successful owner probes so a runaway polling loop fails the test.
        self.owners.side_effect = [self.owners.return_value] * 64
        started = time.monotonic()
        outcome = self.start(lambda: self.lock.write_bytes(b"fixture writer"))
        self.assertLess(time.monotonic() - started, 10)
        probes = sum(self.lock in call.args[0] for call in self.owners.call_args_list)
        self.assertGreater(probes, 1)
        self.assertLessEqual(probes, 64)
        self.assertEqual(outcome["status"], "pending")
        self.assertEqual(outcome["results"][self.root]["existing_lock_markers"], [str(self.lock)])
        self.cli.assert_not_called()
        self.command.assert_called_once()
        self.assertEqual(self.lock.read_bytes(), b"fixture writer")
        self.assertTrue(self.paths[self.root].is_file())
        with database(self.state) as db:
            self.assertCountEqual(db.execute("SELECT id FROM threads"), [(thread,) for thread in self.paths])
        self.assertIn(("local", self.root, str(self.workspace), "same title"), self.rows())

    def test_new_child_at_writer_release_stays_outside_the_frozen_tree(self):
        def prepare():
            # The child already has a terminal transcript inside the sealed interval.
            self.child = self.add_thread(parent=self.root)
            self.lock.touch()
            self.original_rows = self.rows()

        def link_child_and_release(paths):
            if self.lock in paths:
                self.link(self.child)
                self.lock.unlink()
            return self.owners.return_value

        self.owners.side_effect = link_child_and_release
        outcome = self.start(prepare)
        self.assertEqual(outcome["status"], "pending")
        self.assertIn("child outside the frozen ownership tree", outcome["results"][self.root]["reason"])
        self.cli.assert_not_called()
        self.command.assert_called_once()
        self.assertFalse(self.lock.exists())
        self.assertEqual(self.rows(), self.original_rows)
        with database(self.state) as db:
            self.assertCountEqual(db.execute("SELECT id FROM threads"), [(thread,) for thread in self.paths])
            edges = db.execute("SELECT parent_thread_id, child_thread_id FROM thread_spawn_edges").fetchall()
            self.assertEqual(edges, [(self.root, self.child)])
        for thread in (self.root, self.child):
            self.assertTrue(self.paths[thread].is_file())

    def test_remaining_writer_lock_alone_prevents_complete(self):
        def delete_except_lock(args, **kwargs):
            result = self.delete_source(args, **kwargs)
            with database(self.catalog) as db:
                db.execute("DELETE FROM local_thread_catalog WHERE host_id='local' AND thread_id=?", (self.root,))
            self.stack.enter_context(self.lock.open("wb"))
            return result

        self.cli.side_effect = delete_except_lock
        self.assertEqual(self.start()["status"], "pending")
        self.cli.assert_called_once()
        self.assertTrue(self.lock.is_file())

    def test_matching_catalog_without_source_proof_is_preserved(self):
        self.assertEqual(self.start(self.remove_source)["status"], "pending")
        self.cli.assert_not_called()
        self.assertIn(("local", self.root, str(self.workspace), "same title"), self.rows())

    def test_orphan_with_another_cwd_is_preserved(self):
        other = str(self.workspace.parent)

        def changed_projection(args, **kwargs):
            result = self.delete_source(args, **kwargs)
            with database(self.catalog) as db:
                db.execute("UPDATE local_thread_catalog SET cwd=? WHERE host_id='local' AND thread_id=?",
                           (other, self.root))
            return result

        self.cli.side_effect = changed_projection
        self.assertEqual(self.start()["status"], "pending")
        self.cli.assert_called_once()
        self.assertIn(("local", self.root, other, "same title"), self.rows())

    def test_reappearing_source_revokes_disk_grant_across_interruption(self):
        self.assertEqual(self.start()["status"], "complete")
        self.add_catalog(self.root)
        intent = self.run_dir / f"delete-{self.root}.json"
        self.assertTrue(intent.exists())
        check = store._absent_source
        def revive(state, thread, tree, resources, result, grant):
            with database(self.state) as db:
                db.execute("INSERT INTO threads(id,cwd,rollout_path,name,created_at,is_pinned) "
                           "VALUES(?,?,?,?,?,1)",
                           (self.root,str(self.workspace),str(self.paths[self.root]),"same title",0))
            try:
                check(state, thread, tree, resources, result, grant)
            finally:
                with database(self.state) as db:
                    db.execute("DELETE FROM threads WHERE id=?", (self.root,))
                raise KeyboardInterrupt
        with patch.object(store, "_absent_source", side_effect=revive):
            self.assertEqual(self.invoke("finish")["status"], "pending")
        self.assertFalse(intent.exists())
        self.assertEqual(self.invoke("finish")["status"], "pending")
        self.assertIn(("local", self.root, str(self.workspace), "same title"), self.rows())

    def test_recovery_reappearance_during_absence_check_does_not_redelete(self):
        def capture():
            with database(self.state) as db:
                self.original = db.execute("SELECT * FROM threads WHERE id=?", (self.root,)).fetchone()
            self.log = self.paths[self.root].read_bytes()

        def interrupt(args, **kwargs):
            self.delete_source(args, **kwargs)
            raise KeyboardInterrupt

        self.cli.side_effect = interrupt
        self.assertEqual(self.start(capture)["status"], "pending")
        absent = store._absent_source

        def reappear(*args, **kwargs):
            with database(self.state) as db:
                db.execute("INSERT INTO threads VALUES(?,?,?,?,?,?)", self.original)
            self.paths[self.root].write_bytes(self.log)
            return absent(*args, **kwargs)

        with patch.object(store, "_absent_source", reappear):
            self.assertEqual(self.invoke("finish")["status"], "pending")
        self.cli.side_effect = self.delete_source
        self.assertEqual(self.invoke("finish")["status"], "pending")
        self.assertEqual(self.cli.call_count, 1)
        self.assertEqual(self.paths[self.root].read_bytes(), self.log)

    def test_locked_intent_after_failed_launch_cannot_authorize_cleanup(self):
        unlink = Path.unlink

        def busy(path, *args, **kwargs):
            if path.name == f"delete-{self.root}.json" and path.exists():
                raise PermissionError("intent locked")
            return unlink(path, *args, **kwargs)

        def failed(*args, **kwargs):
            self.remove_source()
            raise FileNotFoundError("not launched")

        self.cli.side_effect = failed
        with patch.object(Path, "unlink", busy):
            self.assertEqual(self.start()["status"], "pending")
        self.assertEqual(self.invoke("finish")["status"], "pending")
        self.assertEqual(self.cli.call_count, 1)
        self.assertIn(("local", self.root, str(self.workspace), "same title"), self.rows())


    def test_successful_delete_followed_by_same_turn_reappearance_is_not_retried(self):
        def delete_and_restore(args, **kwargs):
            with database(self.state) as db:
                row = db.execute("SELECT * FROM threads WHERE id=?", (self.root,)).fetchone()
            self.before = self.paths[self.root].read_bytes()
            result = self.delete_source(args, **kwargs)
            self.paths[self.root].write_bytes(self.before)
            with database(self.state) as db:
                db.execute("INSERT INTO threads VALUES(?,?,?,?,?,?)", row)
            return result

        self.cli.side_effect = delete_and_restore
        self.assertEqual(self.start()["status"], "pending")
        self.cli.side_effect = self.delete_source
        for _ in range(2):
            self.assertEqual(self.invoke("finish")["status"], "pending")
            self.assertEqual(self.paths[self.root].read_bytes(), self.before)
        self.cli.assert_called_once()
        self.command.assert_called_once()

    def test_transcript_alone_reappearing_invalidates_catalog_repair(self):
        def save():
            self.before = self.paths[self.root].read_bytes()

        self.assertEqual(self.start(save)["status"], "complete")
        self.paths[self.root].write_bytes(self.before)
        self.add_catalog(self.root)
        self.assertEqual(self.invoke("finish")["status"], "pending")
        self.paths[self.root].unlink()
        for _ in range(2):
            self.assertEqual(self.invoke("finish")["status"], "pending")
            self.assertIn(("local", self.root, str(self.workspace), "same title"), self.rows())
        self.cli.assert_called_once()
        self.command.assert_called_once()

    def test_legacy_catalog_only_title_is_not_authority_for_shorter_orphan(self):
        title = "Q" * 95
        self.assertEqual(self.start(lambda: self.set_titles(self.root, title, title))["status"], "complete")
        store_path = self.run_dir / "session-store.json"
        record = json.loads(store_path.read_bytes())
        tree = record["trees"][self.root]
        # Legacy receipts could fill 'title' from the catalog without a source name.
        tree[self.root] = {k: tree[self.root][k] for k in
                           ("parent", "paths", "evidence", "title", "confirmed_absent")}
        store_path.write_text(json.dumps(record), encoding="utf-8")
        self.add_catalog(self.root, title=title[:79] + "…")
        self.assertEqual(self.invoke("finish")["status"], "pending")
        self.assertIn(("local", self.root, str(self.workspace), title[:79] + "…"), self.rows())
        self.cli.assert_called_once()

    def test_failed_process_creation_cannot_authorize_an_orphan_repair(self):
        def no_cli(*args, **kwargs):
            self.remove_source()  # An independent actor removed it while creation failed.
            raise FileNotFoundError("CLI disappeared")

        self.cli.side_effect = no_cli
        self.assertEqual(self.start()["status"], "pending")
        self.assertFalse((self.run_dir / f"delete-{self.root}.json").exists())
        self.assertEqual(self.invoke("finish")["status"], "pending")
        self.assertIn(("local", self.root, str(self.workspace), "same title"), self.rows())
        self.cli.assert_called_once()

    def test_confirmed_child_cannot_be_deleted_again_after_parent_interrupt(self):
        def prepare():
            self.child = self.add_thread(parent=self.root)
            self.link(self.child)
            self.child_bytes = self.paths[self.child].read_bytes()
            with database(self.state) as db:
                self.child_row = db.execute("SELECT * FROM threads WHERE id=?", (self.child,)).fetchone()

        def interrupt(args, **kwargs):
            if args[-1] == self.root:
                raise KeyboardInterrupt
            return self.remove_leaf(args, **kwargs)

        self.cli.side_effect = interrupt
        self.assertEqual(self.start(prepare)["status"], "pending")
        self.assertFalse(self.paths[self.child].exists())
        self.paths[self.child].write_bytes(self.child_bytes)
        with database(self.state) as db:
            db.execute("INSERT INTO threads VALUES(?,?,?,?,?,?)", self.child_row)
        self.link(self.child)
        self.cli.side_effect = self.remove_leaf
        self.cli.reset_mock()
        self.assertEqual(self.invoke("finish")["status"], "pending")
        self.assertEqual(self.cli.call_count, 0)
        self.assertTrue(self.paths[self.child].exists())
        self.assertTrue(self.paths[self.root].exists())

    def test_ambiguous_or_uppercase_pin_in_preferences_stops_dispatch(self):
        save = store._save
        settings = self.home / ".codex-global-state.json"

        def pin(path, obj):
            save(path, obj)
            if path.name == f"delete-{self.root}.json":
                settings.write_text(json.dumps({"pinned-thread-ids": [self.root.upper()]}), encoding="utf-8")

        with patch.object(store, "_save", side_effect=pin):
            self.assertEqual(self.start()["status"], "pending")
        self.assertEqual(self.cli.call_count, 0)
        settings.write_text('{"pinned-thread-ids":["' + self.root + '"],"pinned-thread-ids":[]}', encoding="utf-8")
        self.assertEqual(self.invoke("finish")["status"], "pending")
        self.assertEqual(self.cli.call_count, 0)
        self.assertTrue(self.paths[self.root].exists())

    def test_single_target_rescan_during_final_checkpoint(self):
        save = store._save
        injected = False

        def rescan(path, data):
            nonlocal injected
            if path.name == "session-store.json" and not injected:
                if data["trees"][self.root].get(self.root, {}).get("confirmed_absent"):
                    injected = True
                    self.add_catalog(self.root)
            save(path, data)

        def remove_all(args, **kwargs):
            result = self.delete_source(args, **kwargs)
            with database(self.catalog) as db:
                db.execute("DELETE FROM local_thread_catalog WHERE thread_id=?", (self.root,))
            return result

        self.cli.side_effect = remove_all
        with patch.object(store, "_save", rescan):
            outcome = self.start()
        self.assertTrue(injected)
        self.assertEqual(outcome["status"], "complete")
        self.assertFalse(any(row[1] == self.root for row in self.rows()))
        self.cli.assert_called_once()

    def test_failed_revocation_checkpoint_does_not_revive_a_stale_grant(self):
        def prepare():
            with database(self.state) as db:
                self.original = db.execute("SELECT * FROM threads WHERE id=?", (self.root,)).fetchone()
            self.log = self.paths[self.root].read_bytes()

        def stop(args, **kwargs):
            self.delete_source(args, **kwargs)
            raise KeyboardInterrupt

        self.cli.side_effect = stop
        self.assertEqual(self.start(prepare)["status"], "pending")
        with database(self.state) as db:
            db.execute("INSERT INTO threads VALUES(?,?,?,?,?,?)", self.original)
        self.paths[self.root].write_bytes(self.log)
        save = store._save

        def fail_checkpoint(path, data):
            if path.name == "session-store.json" and data["trees"][self.root][self.root].get("uncertain_dispatch"):
                raise OSError("checkpoint interrupted")
            save(path, data)

        with patch.object(store, "_save", fail_checkpoint):
            self.assertEqual(self.invoke("finish")["status"], "pending")
        self.remove_source()
        self.assertEqual(self.invoke("finish")["status"], "pending")
        self.assertIn(("local", self.root, str(self.workspace), "same title"), self.rows())
        self.cli.assert_called_once()

    def test_desktop_pin_at_the_final_grant_stops_cli_and_retains_source(self):
        save = store._save
        settings = self.home / ".codex-global-state.json"

        def pinned(path, value):
            save(path, value)
            if path.name == f"delete-{self.root}.json":
                settings.write_text(json.dumps({"pinned-thread-ids": [self.root]}), encoding="utf-8")

        with patch.object(store, "_save", side_effect=pinned):
            result = self.start()
        self.assertEqual(result["status"], "pending")
        self.assertEqual(self.cli.call_count, 0)
        self.assertTrue(self.paths[self.root].exists())
        self.assertFalse((self.run_dir / f"delete-{self.root}.json").exists())
        settings.write_text('{"pinned-thread-ids":[]}', encoding="utf-8")
        self.assertEqual(self.invoke("finish")["status"], "complete")
        self.cli.assert_called_once()

    def test_pin_committed_while_flushing_grant_prevents_dispatch(self):
        save = store._save
        def pin_on_grant(path, obj):
            save(path, obj)
            if path.name == f"delete-{self.root}.json":
                with database(self.state) as db:
                    db.execute("UPDATE threads SET is_pinned=1 WHERE id=?", (self.root,))
        with database(self.state) as db:
            db.execute("PRAGMA journal_mode=WAL")
        with patch.object(store, "_save", side_effect=pin_on_grant):
            self.assertEqual(self.start()["status"], "pending")
        self.cli.assert_not_called()
        self.assertFalse((self.run_dir / f"delete-{self.root}.json").exists())
        self.assertTrue(self.paths[self.root].exists())

    def test_interrupt_after_publishing_grant_leaves_no_orphan_permission(self):
        save = store._save
        def interrupt_after_publish(path, value):
            save(path, value)
            if path.name == f"delete-{self.root}.json":
                with database(self.state) as db:
                    db.execute("UPDATE threads SET is_pinned=1 WHERE id=?", (self.root,))
                raise KeyboardInterrupt
        with patch.object(store, "_save", side_effect=interrupt_after_publish):
            self.assertEqual(self.start()["status"], "pending")
        self.cli.assert_not_called()
        self.assertFalse((self.run_dir / f"delete-{self.root}.json").exists())
        self.remove_source()
        self.assertEqual(self.invoke("finish")["status"], "pending")
        self.assertIn(("local", self.root, str(self.workspace), "same title"), self.rows())

    def test_interrupted_official_delete_can_finish_verified_orphan(self):
        def delete_then_interrupt(args, **kwargs):
            self.delete_source(args, **kwargs)
            raise KeyboardInterrupt
        self.cli.side_effect = delete_then_interrupt
        self.assertEqual(self.start()["status"], "pending")
        self.assertEqual(self.invoke("finish")["status"], "complete")
        self.cli.assert_called_once()
        self.assertNotIn(("local", self.root, str(self.workspace), "same title"), self.rows())

    def test_pinned_ancestor_at_leaf_dispatch_holds_entire_branch(self):
        def make_child():
            self.child = self.add_thread(parent=self.root)
            self.link(self.child)
        save = store._save
        def change_ancestor(path, data):
            save(path, data)
            if path.name == f"delete-{self.child}.json":
                with database(self.state) as db:
                    db.execute("UPDATE threads SET is_pinned=1 WHERE id=?", (self.root,))
        with patch.object(store, "_save", side_effect=change_ancestor):
            self.assertEqual(self.start(make_child)["status"], "pending")
        self.cli.assert_not_called()
        self.assertTrue(self.paths[self.child].exists())

    def test_pin_observed_at_dispatch_revokes_prior_orphan_proof(self):
        select_cli = store._delete_cli
        def pin_before_dispatch(*args):
            executable = select_cli(*args)
            with database(self.state) as db:
                db.execute("UPDATE threads SET is_pinned=1 WHERE id=?", (self.root,))
            return executable

        with patch.object(store, "_delete_cli", side_effect=pin_before_dispatch):
            self.assertEqual(self.start()["status"], "pending")
        self.cli.assert_not_called()
        self.remove_source()
        self.assertEqual(self.invoke("finish")["status"], "pending")
        self.assertIn(("local", self.root, str(self.workspace), "same title"), self.rows())

    def test_interrupted_first_transcript_read_cannot_recapture_smaller_tree(self):
        def make_child():
            self.child = self.add_thread(parent=self.root)
            self.link(self.child)
        with patch.object(store, "_source", side_effect=KeyboardInterrupt):
            self.assertEqual(self.start(make_child)["status"], "pending")
        frozen = json.loads((self.run_dir / "session-store.json").read_text(encoding="utf-8"))
        self.assertEqual(frozen["errors"][self.root][3], {self.root: None, self.child: self.root})
        with database(self.state) as db:
            db.execute("DELETE FROM thread_spawn_edges WHERE child_thread_id=?", (self.child,))
        self.assertEqual(self.invoke("finish")["status"], "pending")
        self.cli.assert_not_called()
        self.assertTrue(self.paths[self.child].exists())

    def test_failed_edge_scan_cannot_later_infer_a_singleton(self):
        original = store._edges
        def make_child():
            self.child = self.add_thread(parent=self.root)
            self.link(self.child)
        def unavailable(db, thread, *, parents=False):
            if thread == self.child and parents:
                raise sqlite3.OperationalError("child parent lookup unavailable")
            return original(db, thread, parents=parents)
        with patch.object(store, "_edges", side_effect=unavailable):
            self.assertEqual(self.start(make_child)["status"], "pending")
        with database(self.state) as db:
            db.execute("DELETE FROM thread_spawn_edges WHERE child_thread_id=?", (self.child,))
        self.assertEqual(self.invoke("finish")["status"], "pending")
        self.cli.assert_not_called()
        self.assertTrue(self.paths[self.child].exists())

    def test_transient_read_records_both_siblings_before_verification(self):
        def children():
            self.first, self.second = (self.add_thread(parent=self.root) for _ in range(2))
            self.link(self.first)
            self.link(self.second)

        original = store._source
        def unavailable(home, workspace, thread, *args, **kwargs):
            if thread == self.second:
                raise PermissionError("fixture file is busy")
            return original(home, workspace, thread, *args, **kwargs)

        with patch.object(store, "_source", side_effect=unavailable):
            self.assertEqual(self.start(children)["status"], "pending")
        self.cli.assert_not_called()
        frozen = json.loads((self.run_dir / "session-store.json").read_text(encoding="utf-8"))
        self.assertEqual(frozen["errors"][self.root][3],
                         {self.root: None, self.first: self.root, self.second: self.root})
        with database(self.state) as db:
            db.execute("DELETE FROM thread_spawn_edges WHERE child_thread_id=?", (self.first,))
        self.assertEqual(self.invoke("finish")["status"], "pending")
        self.cli.assert_not_called()
        self.assertTrue(self.paths[self.first].exists())

    def test_pinned_source_vanishes(self):
        def pin():
            with database(self.state) as db:
                db.execute('update threads set is_pinned=1 where id=?',(self.root,))
        self.assertEqual(self.start(pin)['status'],'pending')
        self.remove_source()
        self.assertEqual(self.invoke('finish')['status'],'pending')
        self.cli.assert_not_called()
        self.assertTrue(any(r[:2]==('local',self.root) for r in self.rows()))
    def test_last_row_clock_change(self):
        save = store._save
        def add_clock():
            with database(self.state) as db:
                db.execute("ALTER TABLE threads ADD COLUMN updated_at INTEGER")
        def update_on_flush(path, data):
            save(path, data)
            if path.name == f"delete-{self.root}.json":
                with database(self.state) as db:
                    db.execute("UPDATE threads SET updated_at=created_at+1 WHERE id=?", (self.root,))
        with patch.object(store, "_save", side_effect=update_on_flush):
            self.assertEqual(self.start(add_clock)["status"], "pending")
        self.cli.assert_not_called()

    def test_state_pin_protects_root(self):
        def pin():
            with database(self.state) as db:
                db.execute("UPDATE threads SET is_pinned=1 WHERE id=?", (self.root,))

        self.assertEqual(self.start(pin)["status"], "pending")
        self.cli.assert_not_called()
        self.assertTrue(self.paths[self.root].exists())

    def test_edge_with_wrong_rollout_parent_protects_tree(self):
        def wrong_parent():
            self.link(self.add_thread(parent=self.sibling))

        self.assertEqual(self.start(wrong_parent)["status"], "pending")
        self.cli.assert_not_called()

    def test_active_owned_child_protects_tree(self):
        def active_child():
            self.link(self.add_thread(parent=self.root, active=True))

        self.assertEqual(self.start(active_child)["status"], "pending")
        self.cli.assert_not_called()

    def freeze_after_failed_delete(self, prepare=None):
        self.cli.side_effect = None
        self.cli.return_value = subprocess.CompletedProcess([], 1, stdout=b"", stderr=b"busy")
        self.assertEqual(self.start(prepare)["status"], "pending")
        self.cli.assert_called_once()
        self.cli.reset_mock()

    def test_terminal_event_cannot_predate_its_own_start(self):
        thread = self.add_thread()
        path = self.paths[thread]
        events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        created = datetime.fromisoformat(events[0]["timestamp"]).timestamp()
        events[1]["timestamp"] = datetime.fromtimestamp(created + 1, timezone.utc).isoformat()
        path.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
        with self.assertRaisesRegex(store.Hold, "terminal event precedes"):
            store._transcript(path, thread, None, self.workspace, created - 1, created + 2)

    def test_unavailable_owner_query_holds_without_a_marker(self):
        error = {"status": "unavailable", "winerror": 5}
        self.owners.return_value = error
        result = self.start()
        self.assertEqual(result["status"], "pending")
        self.assertEqual(result["results"][self.root]["lock_owners"], error)
        self.cli.assert_not_called()
        self.assertFalse(self.lock.exists())
        self.assertTrue(self.paths[self.root].is_file())

    def test_reappearing_source_is_never_deleted_again(self):
        def remember_source():
            self.original = self.paths[self.root].read_bytes()
            with database(self.state) as db:
                self.row = db.execute("SELECT * FROM threads WHERE id=?", (self.root,)).fetchone()

        self.assertEqual(self.start(remember_source)["status"], "complete")
        self.paths[self.root].write_bytes(self.original)
        with database(self.state) as db:
            db.execute("INSERT INTO threads VALUES(?,?,?,?,?,?)", self.row)
        self.add_catalog(self.root)
        for _ in range(2):
            self.assertEqual(self.invoke("finish")["status"], "pending")
            self.assertEqual(self.paths[self.root].read_bytes(), self.original)
            self.assertIn(("local", self.root, str(self.workspace), "same title"), self.rows())
        self.cli.assert_called_once()
        self.command.assert_called_once()

    def test_alternate_state_home_holds_orphan_repair(self):
        self.assertEqual(self.start()["status"], "complete")
        self.add_catalog(self.root)
        before = self.rows()
        with patch.dict(os.environ, {"CODEX_SQLITE_HOME": str(self.workspace)}):
            self.assertEqual(self.invoke("finish")["status"], "pending")
        self.assertEqual(self.rows(), before)
        self.cli.assert_called_once()

    def test_retry_checks_state_update_clocks_and_allows_a_verified_archive_move(self):
        with database(self.state) as db:
            db.execute("ALTER TABLE threads ADD COLUMN updated_at INTEGER")
            db.execute("ALTER TABLE threads ADD COLUMN updated_at_ms INTEGER")
        self.freeze_after_failed_delete()
        seal = json.loads((self.run_dir / "seal.json").read_text(encoding="utf-8"))
        for column, scale in (("updated_at", 1), ("updated_at_ms", 1000)):
            with self.subTest(column=column):
                with database(self.state) as db:
                    db.execute(f"UPDATE threads SET {column}=? WHERE id=?",
                               (int(seal["ended"] * scale) + 1, self.root))
                self.assertEqual(self.invoke("finish")["status"], "pending")
                self.cli.assert_not_called()
                with database(self.state) as db:
                    db.execute(f"UPDATE threads SET {column}=NULL WHERE id=?", (self.root,))
        original = self.paths[self.root]
        archived = self.home / "archived_sessions" / original.name
        original.rename(archived)
        self.paths[self.root] = archived
        with database(self.state) as db:
            db.execute("UPDATE threads SET rollout_path=?, updated_at=? WHERE id=?",
                       (str(archived), int(seal["ended"]) + 1, self.root))
        with patch.object(store.time, "time", return_value=seal["ended"] + 2):
            self.assertEqual(self.invoke("finish")["status"], "pending")
            self.cli.assert_called_once()
            self.cli.reset_mock()
            with database(self.state) as db:
                db.execute("UPDATE threads SET updated_at=updated_at+1 WHERE id=?", (self.root,))
            self.cli.side_effect = self.delete_source
            self.assertEqual(self.invoke("finish")["status"], "complete")
            self.cli.assert_called_once()

    def test_incomplete_tree_cannot_drop_or_reassign_an_observed_child(self):
        def wrong_edge():
            branch = self.add_thread(parent=self.root)
            self.link(branch)
            self.child = self.add_thread(parent=self.root)
            with database(self.state) as db:
                db.execute("INSERT INTO thread_spawn_edges VALUES(?,?,'running')", (branch, self.child))

        self.assertEqual(self.start(wrong_edge)["status"], "pending")
        with database(self.state) as db:
            db.execute("DELETE FROM thread_spawn_edges WHERE child_thread_id=?", (self.child,))
        before = self.rows()
        self.assertEqual(self.invoke("finish")["status"], "pending")
        self.link(self.child)
        self.assertEqual(self.invoke("finish")["status"], "pending")
        self.cli.assert_not_called()
        self.assertEqual(self.rows(), before)

    def test_writer_lock_appearing_after_preflight_prevents_dispatch(self):
        resolve_cli = store._delete_cli

        def lock_target(workspace, env):
            self.lock.touch()
            return resolve_cli(workspace, env)

        with patch.object(store, "_delete_cli", side_effect=lock_target):
            self.assertEqual(self.start()["status"], "pending")
        self.cli.assert_not_called()
        self.assertTrue(self.lock.exists())

    def test_leaf_holds_if_its_root_gains_an_external_parent_after_preflight(self):
        def prepare():
            self.link(self.add_thread(parent=self.root))

        resolve_cli = store._delete_cli

        def reparent(workspace, env):
            with database(self.state) as db:
                db.execute("INSERT INTO thread_spawn_edges VALUES(?,?,'running')", (self.sibling, self.root))
            return resolve_cli(workspace, env)

        with patch.object(store, "_delete_cli", side_effect=reparent):
            self.assertEqual(self.start(prepare)["status"], "pending")
        self.cli.assert_not_called()

    def test_retry_refuses_child_added_to_frozen_tree(self):
        def unattached():
            self.child = self.add_thread(parent=self.root)

        self.freeze_after_failed_delete(unattached)
        before = self.rows()
        self.link(self.child)  # A terminal transcript already inside the sealed time interval.
        self.assertEqual(self.invoke("finish")["status"], "pending")
        self.cli.assert_not_called()
        self.assertEqual(self.rows(), before)

    def test_retry_preserves_root_reused_for_a_new_completed_turn(self):
        self.freeze_after_failed_delete()
        now, turn = datetime.fromtimestamp(time.time(), timezone.utc).isoformat(), str(uuid4())
        with self.paths[self.root].open("a", encoding="utf-8") as stream:
            for kind in ("task_started", "task_complete"):
                stream.write(json.dumps({"timestamp": now, "type": "event_msg",
                                         "payload": {"type": kind, "turn_id": turn}}) + "\n")
        self.assertEqual(self.invoke("finish")["status"], "pending")
        self.cli.assert_not_called()
        self.assertTrue(self.paths[self.root].is_file())


if __name__ == "__main__":
    unittest.main()
