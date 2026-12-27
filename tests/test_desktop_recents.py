"""Exercise the Desktop handoff with sealed, disposable local stores only."""

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "tests")]

import test_cleanup as launcher
import test_cleanup_store as fixtures
from peer_rpc import PeerRPC


class DesktopRecents(unittest.TestCase):
    def setUp(self):
        # Use the same real SQLite / transcript fixtures as the deletion tests.
        self.case = fixtures.CleanupStoreTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.stack = self.case.stack
        self.stack.enter_context(patch.object(launcher, "_desktop_host", return_value=True, create=True))
        self.sidebar = self.stack.enter_context(patch.object(launcher, "_sidebar", create=True))
        self.sidebar.return_value = {"removed": [], "remaining": []}

        self.refresh = self.stack.enter_context(patch.object(launcher, "_refresh_sidebar", create=True))
        self.refresh.return_value = {"refreshed": True, "remaining": []}

    def start(self, *, tagged=True, pinned=False, prepare=None, second_pinned=False):
        c = self.case

        def launch(command, workspace, env):
            c.root, c.sibling = c.add_thread(), c.add_thread(active=True)
            self.tag = f"[CT:{c.root}] "
            self.title = (self.tag if tagged else "") + "Title test"
            with patch.dict(os.environ, env):
                rpc = PeerRPC(workspace, team_members=True)
                receipt = {"thread": {"id": c.root, "sessionId": c.root, "ephemeral": False}}
                with patch.object(rpc, "_request", side_effect=[receipt, {}]) as send:
                    self.assertEqual(rpc.start_root(title="Title test"), c.root)
                    self.requested = send.call_args.args[1]["name"]
                if second_pinned:
                    other = c.add_thread()
                    prefix = launcher.record_created(workspace, other)
                    title = prefix + "separate test"
                    c.set_titles(other, title, title)
                    with fixtures.database(c.state) as db:
                        db.execute("UPDATE threads SET is_pinned=1 WHERE id=?", (other,))
                    (c.home / "thread-writer-locks" / f"{other}.lock").touch()
            with fixtures.database(c.state) as db:
                db.execute("UPDATE threads SET name=?, is_pinned=? WHERE id=?", (self.title, pinned, c.root))
            with fixtures.database(c.catalog) as db:
                db.execute("UPDATE local_thread_catalog SET display_title=? WHERE thread_id=?", (self.title, c.root))
            if prepare:
                prepare()
            return {"status": "passed", "exit_code": 0}

        c.command.side_effect = launch
        return self.invoke("run", "--workspace", str(c.workspace), "--", "fixture-test")

    def unused(self, *, change=None, confirm=None, tagged=True, missing=False):
        c = self.case

        def prepare():
            path = c.paths[c.root]
            self.meta, self.activity = path.read_bytes().splitlines(keepends=True)[:2]
            path.write_bytes(self.meta)
            c.set_titles(c.sibling, "Title test", "Title test")
            self.sibling_bytes = c.paths[c.sibling].read_bytes()
            with fixtures.database(c.state) as db:
                db.executescript("""
                    ALTER TABLE threads ADD COLUMN has_user_event INTEGER DEFAULT 0;
                    ALTER TABLE threads ADD COLUMN first_user_message TEXT DEFAULT '';
                    ALTER TABLE threads ADD COLUMN archived INTEGER DEFAULT 0;
                """)
                if not missing:
                    db.execute("ALTER TABLE threads ADD COLUMN tokens_used INTEGER DEFAULT 0")
            if change:
                change()

        self.proof = self.stack.enter_context(patch.object(
            fixtures.store, "_confirm_unused", create=True, return_value=None, side_effect=confirm))
        return self.start(prepare=prepare, tagged=tagged)

    def test_unused_root_deleted_once_after_host_confirmation(self):
        c = self.case
        order = []

        def delete(args, **kwargs):
            order.append("delete")
            return c.delete_source(args, **kwargs)

        c.cli.side_effect = delete
        code, result = self.unused(confirm=lambda *args: order.append("confirm"))
        self.assertEqual((code, result["cleanup"]["status"]), (0, "complete"), result)
        self.assertEqual(order, ["confirm", "delete"])
        exe, workspace, thread, title = self.proof.call_args.args
        self.assertEqual((Path(exe), Path(workspace), thread, title),
                         (Path(os.environ["COORDINATE_CODEX_BIN"]), c.workspace, c.root, self.title))
        self.assertEqual(result["recents"]["status"], "checked")
        self.sidebar.assert_called_once_with({c.root: self.title})
        for _ in range(2):
            code, result = self.invoke("finish")
            self.assertEqual((code, result["cleanup"]["status"], result["recents"]["status"]),
                             (0, "complete", "checked"))
        c.command.assert_called_once()
        c.cli.assert_called_once()
        self.assertFalse(c.paths[c.root].exists())
        self.assertEqual(c.paths[c.sibling].read_bytes(), self.sibling_bytes)
        self.assertEqual(c.rows(), {("local", c.sibling, str(c.workspace), "Title test")})

        with fixtures.database(c.state) as db:
            self.assertEqual(db.execute("SELECT name FROM threads WHERE id=?", (c.sibling,)).fetchone(),
                             ("Title test",))

    def held_unused(self, **options):
        c = self.case
        code, result = self.unused(**options)
        self.assertEqual((code, result["cleanup"]["status"]), (1, "pending"), result)
        self.assertTrue(c.paths[c.root].is_file())
        c.cli.assert_not_called()
        self.sidebar.assert_not_called()
        if "confirm" in options:
            self.proof.assert_called_once()

    def title_only(self, *, wrong=False):
        c = self.case
        with fixtures.database(c.state) as db:
            db.execute("ALTER TABLE threads RENAME COLUMN name TO title")
            if wrong:
                db.execute("UPDATE threads SET title=? WHERE id=?", (f"[CT:{uuid4()}] Title test", c.root))

    def test_unused_title_only(self):
        code, result = self.unused(change=self.title_only)
        self.assertEqual((code, result["cleanup"]["status"]), (0, "complete"), result)
        self.case.cli.assert_called_once()
        self.sidebar.assert_called_once_with({self.case.root: self.title})

    def test_unused_title_only_wrong_uuid(self):
        self.held_unused(change=lambda: self.title_only(wrong=True))
        self.proof.assert_not_called()

    def test_unused_non_desktop(self):
        with patch.object(launcher, "_desktop_host", return_value=False):
            self.held_unused()
        self.proof.assert_not_called()

    def test_unused_finish_without_intent(self):
        c = self.case
        code, result = self.unused()
        self.assertEqual((code, result["cleanup"]["status"]), (0, "complete"), result)
        self.assertFalse(c.paths[c.root].exists())
        (c.run_dir / f"delete-{c.root}.json").unlink()
        code, result = self.invoke("finish")
        self.assertEqual((code, result["cleanup"]["status"]), (1, "pending"), result)
        self.assertIn("without a matching deletion attempt", result["cleanup"]["results"][c.root]["reason"])
        c.cli.assert_called_once()
        self.sidebar.assert_called_once()

    def test_unused_host_refusal(self):
        self.held_unused(confirm=fixtures.store.Hold("host disagrees"))

    def test_unused_activity_after_query(self):
        def append(*args):
            with self.case.paths[self.case.root].open("ab") as stream:
                stream.write(self.activity)
        self.held_unused(confirm=append)

    def test_unused_pin_after_query(self):
        def pin(*args):
            with fixtures.database(self.case.state) as db:
                db.execute("UPDATE threads SET is_pinned=1 WHERE id=?", (self.case.root,))
        self.held_unused(confirm=pin)

    def test_unused_duplicate_metadata(self):
        self.held_unused(change=lambda: self.case.paths[self.case.root].write_bytes(self.meta * 2))

    def test_unused_extra_event(self):
        def extra():
            event = dict(json.loads(self.meta), type="turn_context", payload={})
            self.case.paths[self.case.root].write_bytes(self.meta + json.dumps(event).encode() + b"\n")
        self.held_unused(change=extra)

    def test_unused_missing_counter(self):
        self.held_unused(missing=True)

    def held_state(self, field, value):
        def change():
            with fixtures.database(self.case.state) as db:
                db.execute(f"UPDATE threads SET {field}=? WHERE id=?", (value, self.case.root))
        self.held_unused(change=change)

    def test_unused_nonzero_tokens(self):
        self.held_state("tokens_used", 1)

    def test_unused_user_event(self):
        self.held_state("has_user_event", 1)

    def test_unused_first_message(self):
        self.held_state("first_user_message", "hello")

    def test_unused_archived(self):
        self.held_state("archived", 1)

    def test_unused_wrong_marker(self):
        def mismatch():
            title = f"[CT:{uuid4()}] Title test"
            self.case.set_titles(self.case.root, title, title)
        self.held_unused(change=mismatch)

    def test_unused_truncated_marker(self):
        def truncate():
            title = f"[CT:{self.case.root[:-1]}] Title test"
            self.case.set_titles(self.case.root, title, title)
        self.held_unused(change=truncate)

    def test_unused_untagged(self):
        self.held_unused(tagged=False)

    def test_unused_with_child(self):
        self.held_unused(change=lambda: self.case.link(self.case.add_thread(parent=self.case.root)))

    def invoke(self, *args):
        action, *rest = args
        with redirect_stdout(io.StringIO()) as out:
            code = launcher.main([action, "--run-dir", str(self.case.run_dir), *rest])
        outcome = json.loads(out.getvalue())
        self.assertEqual(outcome["test"], {"status": "passed", "exit_code": 0})
        return code, outcome

    def _run_with_writer_marker(self, event=None, *, desktop=True):
        c = self.case
        add_thread = c.add_thread
        elapsed = 0.0
        sleeps = []
        markers = []

        def create(*args, **kwargs):
            thread = add_thread(*args, **kwargs)
            if not markers:
                marker = c.home / "thread-writer-locks" / f"{thread}.lock"
                marker.touch()
                markers.append(marker)
            return thread

        def advance(seconds):
            nonlocal elapsed
            sleeps.append(seconds)
            self.assertLessEqual(len(sleeps), 128, "writer polling did not terminate")
            self.assertGreater(seconds, 0)
            previous = elapsed
            elapsed += seconds
            if event is not None:
                event(previous, elapsed, markers[0])

        c.owners.return_value = {"status": "no_owner_reported", "pids": []}
        with patch.object(c, "add_thread", side_effect=create), \
                patch.object(launcher, "_desktop_host", return_value=desktop), \
                patch.multiple(fixtures.store.time, monotonic=lambda: elapsed, sleep=advance):
            code, result = self.start()
        # The launcher converts exceptions during cleanup to pending receipts.
        self.assertLessEqual(len(sleeps), 128)
        self.assertTrue(all(seconds > 0 for seconds in sleeps))
        self.assertEqual(markers[0].name, f"{c.root}.lock")
        return code, result, elapsed, markers[0]

    def test_desktop_run_recovers_writer_released_at_nine_seconds_once(self):
        c = self.case

        def release(previous, now, marker):
            if previous < 9 <= now:
                c.cli.assert_not_called()
                marker.unlink()

        self.sidebar.side_effect = lambda titles: {"removed": [c.root], "remaining": []}
        code, result, elapsed, marker = self._run_with_writer_marker(release)
        self.assertGreaterEqual(elapsed, 9)
        self.assertLessEqual(elapsed, 18)
        self.assertFalse(marker.exists())
        self.assertEqual((code, result["cleanup"]["status"]), (0, "complete"), result)
        self.assertEqual(result["recents"]["status"], "checked")
        self.assertEqual(result["recents"]["removed"], [c.root])
        self.sidebar.assert_called_once_with({c.root: self.title})
        self.assertFalse(c.paths[c.root].exists())
        self.assertTrue(c.paths[c.sibling].is_file())
        self.assertEqual(c.rows(), {("local", c.sibling, str(c.workspace), "same title")})
        self.sidebar.side_effect = None
        for _ in range(2):
            code, result = self.invoke("finish")
            self.assertEqual((code, result["cleanup"]["status"]), (0, "complete"))
            self.assertEqual(result["recents"]["status"], "checked")
        c.command.assert_called_once()
        c.cli.assert_called_once()
        self.assertEqual(c.cli.call_args.args[0][1:], ["delete", "--force", c.root])

    def test_desktop_new_pin_after_six_seconds_blocks_writer_cleanup(self):
        c = self.case

        def pin(previous, now, marker):
            if previous < 7 <= now:
                with fixtures.database(c.state) as db:
                    db.execute("UPDATE threads SET is_pinned=1 WHERE id=?", (c.root,))
                marker.unlink()

        code, result, elapsed, marker = self._run_with_writer_marker(pin)
        self.assertGreaterEqual(elapsed, 7)
        self.assertFalse(marker.exists())
        self.assertEqual((code, result["cleanup"]["status"]), (1, "pending"))
        self.assertIn("pinned", result["cleanup"]["results"][c.root]["reason"])
        self.assertTrue(c.paths[c.root].is_file())
        c.cli.assert_not_called()
        self.sidebar.assert_not_called()

    def test_desktop_new_owner_after_six_seconds_stops_writer_wait(self):
        c = self.case
        owner = {"status": "owner_reported", "pids": [1234]}
        observed = []

        def acquire(previous, now, marker):
            if previous < 7 <= now:
                observed.append(now)
                c.owners.return_value = owner

        code, result, elapsed, marker = self._run_with_writer_marker(acquire)
        self.assertEqual(observed, [elapsed], "cleanup must stop waiting when the owner appears")
        self.assertEqual((code, result["cleanup"]["status"]), (1, "pending"))
        self.assertEqual(result["cleanup"]["results"][c.root]["lock_owners"], owner)
        self.assertTrue(marker.is_file())
        self.assertTrue(c.paths[c.root].is_file())
        c.cli.assert_not_called()
        self.sidebar.assert_not_called()

    def _idle_leaf(self, scenario):
        c = self.case
        elapsed = 0.0
        events = []

        def prepare():
            c.child = c.add_thread(parent=c.root)
            c.link(c.child)
            c.lock = c.home / "thread-writer-locks" / f"{c.child}.lock"
            c.lock.touch()
            self.original = c.paths[c.child]
            self.archive = c.home / "archived_sessions" / self.original.name
            self.before = {key: path.read_bytes() for key, path in c.paths.items()}

        def advance(seconds):
            nonlocal elapsed
            self.assertGreater(seconds, 0)
            elapsed += seconds
            self.assertLessEqual(elapsed, 18)
            self.assertEqual(c.lock.read_bytes(), b"")
            if elapsed == 18 and scenario == "replacement":
                # The old inode is still held under a different name.
                c.lock.rename(c.lock.with_suffix(".old"))
                c.lock.touch()

        def confirm(executable, workspace, thread_id, parent, turn_id):
            events.append(("confirm", elapsed, Path(executable), Path(workspace), thread_id, parent, turn_id,
                           c.lock.read_bytes()))
            if scenario == "pin":
                with fixtures.database(c.state) as db:
                    db.execute("UPDATE threads SET is_pinned=1 WHERE id=?", (c.child,))
            elif scenario == "child":
                child = c.add_thread(parent=c.child)
                c.link(child, parent=c.child)
                self.before[child] = c.paths[child].read_bytes()
            elif scenario == "owner":
                c.owners.return_value = {"status": "owner_reported", "pids": [1234]}
            elif scenario == "linked":
                os.link(c.lock, c.lock.with_suffix(".alias"))
            elif scenario == "changed":
                c.lock.rename(c.lock.with_suffix(".before"))
                c.lock.touch()

        def cli(args, **kwargs):
            events.append(tuple(args[1:]))
            if args[1:] != ["archive", c.child]:
                return c.remove_leaf(args, **kwargs)
            self.assertEqual(c.lock.read_bytes(), b"")
            if scenario != "no_move":
                self.original.rename(self.archive)
                c.paths[c.child] = self.archive
                with fixtures.database(c.state) as db:
                    db.execute("UPDATE threads SET rollout_path=? WHERE id=?", (str(self.archive), c.child))
            c.lock.unlink()
            return fixtures.subprocess.CompletedProcess(args, int(scenario == "error"), stdout=b"", stderr=b"")

        c.cli.side_effect = cli
        self.stack.enter_context(patch.object(fixtures.store, "_windows_leaf_recovery", create=True, return_value=True))
        self.stack.enter_context(patch.object(fixtures.store, "_confirm_idle_leaf", create=True, side_effect=confirm))
        self.stack.enter_context(patch.multiple(fixtures.store.time, monotonic=lambda: elapsed, sleep=advance))
        code, result = self.start(prepare=prepare, second_pinned=scenario == "other")
        turn = json.loads(self.before[c.child].splitlines()[-1])["payload"]["turn_id"]
        expected = [("confirm", 18.0, Path(os.environ["COORDINATE_CODEX_BIN"]), c.workspace,
                     c.child, c.root, turn, b"")]
        if scenario in ("success", "error", "no_move"):
            expected.append(("archive", c.child))
        if scenario in ("replacement", "other"):
            expected = []
        self.assertEqual(elapsed, 18.0)
        self.assertEqual(events[:1], expected[:1], result)
        if scenario == "success":
            expected.extend([("delete", "--force", c.child), ("delete", "--force", c.root)])
            self.assertEqual((code, result["cleanup"]["status"]), (0, "complete"), result)
            self.assertEqual(events, expected)
            for _ in range(2):
                code, result = self.invoke("finish")
                self.assertEqual((code, result["cleanup"]["status"]), (0, "complete"), result)
            for path in (self.original, self.archive, c.paths[c.root], c.lock):
                self.assertFalse(path.exists())
            self.assertEqual(c.rows(), {("local", c.sibling, str(c.workspace), "same title")})
            remaining = {c.sibling}
        else:
            self.assertEqual((code, result["cleanup"]["status"]), (1, "pending"), result)
            if scenario in ("no_move", "error"):
                for _ in range(2):
                    code, result = self.invoke("finish")
                    self.assertEqual((code, result["cleanup"]["status"]), (1, "pending"), result)
            self.sidebar.assert_not_called()
            self.assertEqual(c.lock.exists(), scenario in ("pin", "child", "owner", "replacement", "changed", "linked", "other"))
            remaining = set(self.before)
            self.assertEqual({row[1] for row in c.rows()}, remaining)
        self.assertEqual(events, expected)
        c.command.assert_called_once()
        with fixtures.database(c.state) as db:
            self.assertEqual(dict(db.execute("SELECT id, rollout_path FROM threads")),
                             {key: str(c.paths[key]) for key in remaining})
        for key in remaining:
            self.assertEqual(c.paths[key].read_bytes(), self.before[key])

    def test_idle_leaf_archive_then_delete_once(self):
        self._idle_leaf("success")

    def test_idle_leaf_swapped_while_waiting_blocks_archive(self):
        self._idle_leaf("replacement")

    def test_idle_leaf_with_second_pinned_tree_retains_both(self):
        self._idle_leaf("other")

    def test_idle_leaf_new_hardlink_blocks_archive(self):
        self._idle_leaf("linked")

    def test_idle_leaf_swapped_during_host_read_blocks_archive(self):
        self._idle_leaf("changed")

    def test_idle_leaf_new_pin_blocks_archive(self):
        self._idle_leaf("pin")

    def test_idle_leaf_new_descendant_blocks_archive(self):
        self._idle_leaf("child")

    def test_idle_leaf_new_owner_blocks_archive(self):
        self._idle_leaf("owner")

    def test_idle_leaf_failed_archive_blocks_delete_even_after_move(self):
        self._idle_leaf("error")

    def test_idle_leaf_archive_without_move_blocks_delete(self):
        self._idle_leaf("no_move")

    def _late_release(self, *, pinned=False, retained=False):
        c = self.case
        clock = [0.0]
        removed = []

        def launch(command, workspace, env):
            with patch.dict(os.environ, env):
                c.root, c.sibling = c.add_thread(), c.add_thread()
                for root in (c.root, c.sibling):
                    launcher.record_created(workspace, root)
                    title = f"[CT:{root}] Test"
                    with fixtures.database(c.state) as db:
                        db.execute("UPDATE threads SET name=? WHERE id=?", (title, root))
                    with fixtures.database(c.catalog) as db:
                        db.execute("UPDATE local_thread_catalog SET display_title=? WHERE thread_id=?", (title, root))
            c.lock = c.home / "thread-writer-locks" / f"{c.root}.lock"
            c.lock.touch()
            return {"status": "passed", "exit_code": 0}

        def delete(args, **options):
            root = args[-1]
            removed.append(root)
            if root == c.sibling and not retained:
                c.lock.unlink()  # The fixture's writer releases its own marker.
                if pinned:
                    with fixtures.database(c.state) as db:
                        db.execute("UPDATE threads SET is_pinned=1 WHERE id=?", (c.root,))
            with patch.object(c, "root", root):
                return c.delete_source(args, **options)

        def advance(seconds):
            clock[0] += seconds
            self.assertLessEqual(clock[0], 18.0)

        c.command.side_effect = launch
        c.cli.side_effect = delete
        c.owners.return_value = {"status": "no_owner_reported", "pids": []}
        with patch.multiple(fixtures.store.time, monotonic=lambda: clock[0], sleep=advance):
            code, result = self.invoke("run", "--workspace", str(c.workspace), "--", "fixture")
        self.assertLessEqual(clock[0], 18.0)
        c.command.assert_called_once()
        if pinned or retained:
            self.assertEqual((code, result["cleanup"]["status"]), (1, "pending"))
            self.assertEqual(removed, [c.sibling])
            self.assertTrue(c.paths[c.root].is_file())
            self.assertEqual(c.lock.exists(), retained)
            if pinned:
                self.assertIn("pinned", result["cleanup"]["results"][c.root]["reason"].lower())
            self.sidebar.assert_not_called()
        else:
            self.assertEqual((code, result["cleanup"]["status"]), (0, "complete"))
            self.assertEqual(result["recents"]["status"], "checked")
            self.assertNotIn("reason", result["cleanup"]["results"][c.root])
            self.assertEqual(removed, [c.sibling, c.root])
            self.assertEqual(self.invoke("finish")[0], 0)
            self.assertEqual(removed, [c.sibling, c.root])
            c.command.assert_called_once()

    def test_late_writer_release_while_a_sibling_is_cleaned(self):
        self._late_release()

    def test_late_release_still_observes_a_new_pin(self):
        self._late_release(pinned=True)

    def test_sibling_cleanup_cannot_clear_a_persistent_marker(self):
        self._late_release(retained=True)

    def test_desktop_persistent_markers_share_one_eighteen_second_budget(self):
        c = self.case
        elapsed = 0.0
        sleeps = []
        markers = {}

        def launch(command, workspace, env):
            with patch.dict(os.environ, env):
                for _ in range(2):
                    root = c.add_thread()
                    launcher.record_created(workspace, root)
                    markers[root] = c.home / "thread-writer-locks" / f"{root}.lock"
                    markers[root].touch()
            return {"status": "passed", "exit_code": 0}

        def advance(seconds):
            nonlocal elapsed
            sleeps.append(seconds)
            elapsed += seconds
            self.assertLessEqual(len(sleeps), 128, "writer polling did not terminate")
            self.assertGreater(seconds, 0)
            self.assertLessEqual(elapsed, 18, "each root received a separate wait budget")

        c.command.side_effect = launch
        c.owners.return_value = {"status": "no_owner_reported", "pids": []}
        with patch.multiple(fixtures.store.time, monotonic=lambda: elapsed, sleep=advance):
            code, result = self.invoke("run", "--workspace", str(c.workspace), "--", "fixture-test")
        self.assertLessEqual(len(sleeps), 128)
        self.assertTrue(all(seconds > 0 for seconds in sleeps))
        self.assertAlmostEqual(elapsed, 18.0)
        self.assertEqual((code, result["cleanup"]["status"]), (1, "pending"))
        self.assertEqual(set(result["cleanup"]["results"]), set(markers))
        for root, marker in markers.items():
            target = result["cleanup"]["results"][root]
            self.assertEqual(target["status"], "pending")
            self.assertEqual(target["lock_owners"], c.owners.return_value)
            self.assertTrue(marker.is_file())
            self.assertTrue(c.paths[root].is_file())
        c.cli.assert_not_called()
        self.sidebar.assert_not_called()

    def test_non_desktop_run_keeps_six_second_writer_budget(self):
        code, result, elapsed, marker = self._run_with_writer_marker(desktop=False)
        self.assertAlmostEqual(elapsed, 6.0)
        self.assertEqual((code, result["cleanup"]["status"]), (1, "pending"))
        self.assertTrue(marker.is_file())
        self.assertTrue(self.case.paths[self.case.root].is_file())
        self.case.cli.assert_not_called()
        self.sidebar.assert_not_called()

    def test_only_tagged_registered_roots_after_confirmed_deletion(self):
        c = self.case

        def inspect(titles):
            self.assertEqual(titles, {c.root: self.title})
            self.assertFalse(c.paths[c.root].exists())
            self.assertTrue(c.paths[c.sibling].is_file())
            self.assertEqual(c.rows(), {("local", c.sibling, str(c.workspace), "same title")})
            return {"removed": [c.root], "remaining": []}

        self.sidebar.side_effect = inspect
        code, result = self.start()
        self.assertEqual(self.requested, self.title)
        self.sidebar.assert_called_once()
        self.assertEqual((code, result["cleanup"]["status"]), (0, "complete"))
        self.assertEqual(result["recents"]["status"], "checked")
        self.assertEqual(result["recents"]["removed"], [c.root])

    def test_stale_cache_rechecked_without_repeating_the_test_or_delete(self):
        c = self.case
        self.sidebar.side_effect = lambda titles: {"removed": [], "remaining": [c.root]}
        code, result = self.start()
        self.assertEqual((code, result["cleanup"]["status"]), (1, "complete"))
        self.assertEqual(result["recents"]["status"], "pending")
        self.sidebar.side_effect = None
        code, result = self.invoke("finish")
        self.assertEqual((code, result["recents"]["status"]), (0, "checked"))
        self.assertEqual(self.sidebar.call_count, 2)
        c.cli.assert_called_once()
        c.command.assert_called_once()

    def test_unavailable_ui_cannot_report_an_observed_cleanup(self):
        self.sidebar.side_effect = OSError("UI not available")
        _, result = self.start()
        self.assertEqual(result["cleanup"]["status"], "complete")
        self.assertEqual(result.get("recents", {}).get("status"), "unverified")

    def test_unrelated_returned_ids_cannot_report_success(self):
        self.sidebar.return_value = {"removed": [str(uuid4())], "remaining": []}
        _, result = self.start()
        self.assertEqual(result.get("recents", {}).get("status"), "unverified")

    def test_untagged_title_never_selects_a_sidebar_row(self):
        _, result = self.start(tagged=False)
        self.sidebar.assert_not_called()
        self.assertEqual(result["cleanup"]["status"], "complete")
        self.assertEqual(result.get("recents", {}).get("status"), "unverified")

    def test_copied_marker_on_a_different_thread_blocks_the_ui_action(self):
        c = self.case

        def copied(args, **kwargs):
            result = c.delete_source(args, **kwargs)
            with fixtures.database(c.state) as db:
                db.execute("UPDATE threads SET name=? WHERE id=?", (self.title, c.sibling))
            return result

        c.cli.side_effect = copied
        _, result = self.start()
        self.assertEqual(result["cleanup"]["status"], "complete")
        self.assertEqual(result.get("recents", {}).get("status"), "unverified")
        self.sidebar.assert_not_called()
        self.assertTrue(c.paths[c.sibling].exists())

    def test_remote_copy_of_deleted_id_is_never_selected(self):
        c = self.case

        def remote_copy(args, **kwargs):
            result = c.delete_source(args, **kwargs)
            c.add_catalog(c.root, host="remote", title=self.title)
            return result

        c.cli.side_effect = remote_copy
        _, result = self.start()
        self.assertEqual(result["cleanup"]["status"], "complete")
        self.assertEqual(result.get("recents", {}).get("status"), "unverified")
        self.sidebar.assert_not_called()
        self.assertIn(("remote", c.root, str(c.workspace), self.title), c.rows())

    def test_case_variant_marker_on_another_host_prevents_archive(self):
        c = self.case

        def remote_copy(args, **kwargs):
            result = c.delete_source(args, **kwargs)
            c.add_catalog(c.sibling, host="remote", title="alias " + self.tag.upper())
            return result

        c.cli.side_effect = remote_copy
        _, result = self.start()
        self.assertEqual(result["cleanup"]["status"], "complete")
        self.assertEqual(result.get("recents", {}).get("status"), "unverified")
        self.sidebar.assert_not_called()

    def test_pending_backend_never_invokes_a_sidebar_action(self):
        code, result = self.start(pinned=True)
        self.assertEqual((code, result["cleanup"]["status"]), (1, "pending"))
        self.sidebar.assert_not_called()
        self.case.cli.assert_not_called()
