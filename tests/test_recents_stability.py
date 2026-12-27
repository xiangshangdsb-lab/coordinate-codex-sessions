"""Offline Desktop refresh observations after sealed cleanup."""

import json
import unittest
from unittest.mock import call, patch

import test_desktop_recents as desktop


def diagnostics(result):
    return {stage: {k: v for k, v in (result.get(stage) or {}).items()
                    if k in ("status", "reason", "result_write_error", "refreshes", "stable_checks")}
            for stage in ("cleanup", "metadata", "recents")}


class RecentsStability(unittest.TestCase):
    def setUp(self):
        self.ui = desktop.DesktopRecents()
        self.addCleanup(self.ui.doCleanups)
        self.ui.setUp()
        self.c = self.ui.case
        self.ui.stack.enter_context(patch.object(desktop.launcher.time, "sleep"))
        self.events = []
        self.ui.sidebar.side_effect = self.sidebar
        self.ui.refresh.side_effect = self.refresh
        self.visible = set()

    def sidebar(self, titles):
        self.events.append("sidebar")
        return {"removed": [self.c.root] if self.ui.sidebar.call_count > 1 else [], "remaining": []}

    def refresh(self, titles):
        self.events.append("refresh")
        n = self.ui.refresh.call_count
        if n > 6:
            raise RuntimeError("refresh limit exceeded")
        return {"refreshed": True, "remaining": [self.c.root] if n in self.visible else []}

    def check_calls(self, observations, actions):
        expected = call({self.c.root: self.ui.title})
        self.assertEqual(self.ui.refresh.call_args_list, [expected] * observations)
        self.assertEqual(self.ui.sidebar.call_args_list, [expected] * actions)
        self.c.command.assert_called_once()
        self.c.cli.assert_called_once()
        self.assertTrue(self.c.paths[self.c.sibling].is_file())

    def receipt(self, outcome, status, observations, stable):
        code, result = outcome
        report = result["recents"]
        self.assertEqual((code, result["cleanup"]["status"], report["status"]),
                         (int(status == "pending"), "complete", status), diagnostics(result))
        for key, value in (("refreshes", observations), ("stable_checks", stable)):
            self.assertIs(type(report.get(key)), int, report)
            self.assertEqual(report[key], value)
        return report

    def test_second_refresh_reappearance_restarts_three_clear_checks(self):
        self.visible = {2}
        outcome = self.ui.start()
        self.check_calls(5, 2)
        self.assertEqual(self.events, ["sidebar", "refresh", "refresh", "sidebar"] + ["refresh"] * 3)
        report = self.receipt(outcome, "checked", 5, 3)
        self.assertEqual(report["reappeared"], [self.c.root])
        self.assertEqual(report["removed"], [self.c.root])
        self.assertEqual(report["remaining"], [])
        self.visible.clear()
        for _ in range(2):
            self.ui.refresh.reset_mock()
            self.ui.sidebar.reset_mock()
            self.receipt(self.ui.invoke("finish"), "checked", 3, 3)
            self.check_calls(3, 1)

    def test_persistent_reappearance_exhausts_six_refreshes(self):
        self.visible = set(range(1, 7))
        outcome = self.ui.start()
        self.assertEqual(self.ui.refresh.call_count, 6)
        self.assertIn(self.ui.sidebar.call_count, (6, 7))
        self.check_calls(6, self.ui.sidebar.call_count)
        self.assertEqual(self.events[:12], ["sidebar", "refresh"] * 6)
        report = self.receipt(outcome, "pending", 6, 0)
        self.assertEqual(report["reappeared"], [self.c.root])
        self.assertEqual(report["removed"], [self.c.root])

    def rejected(self):
        _, result = self.ui.start()
        self.check_calls(1, 1)
        self.assertEqual(result["cleanup"]["status"], "complete")
        self.assertIn(result["recents"]["status"], ("pending", "unverified"))

    def test_refresh_exception(self):
        self.ui.refresh.side_effect = OSError("offline refresh failed")
        self.rejected()

    def test_missing_refresh_proof(self):
        self.ui.refresh.side_effect = lambda titles: {"remaining": []}
        self.rejected()

    def test_negative_refresh_proof(self):
        self.ui.refresh.side_effect = lambda titles: {"refreshed": False, "remaining": []}
        self.rejected()

    def test_foreign_id(self):
        self.ui.refresh.side_effect = lambda titles: {"refreshed": True, "remaining": [self.c.sibling]}
        self.rejected()

    def test_remote_copy_before_repair(self):
        def observe(titles):
            self.c.add_catalog(self.c.root, host="remote", title=self.ui.title)
            return {"refreshed": True, "remaining": [self.c.root]}

        self.ui.refresh.side_effect = observe
        self.rejected()
        self.assertIn(("remote", self.c.root, str(self.c.workspace), self.ui.title), self.c.rows())

    def test_seal_changed_before_repair(self):
        path = self.c.run_dir / "seal.json"

        def observe(titles):
            seal = json.loads(path.read_text(encoding="utf-8"))
            seal["roots"] = [self.c.sibling]
            path.write_text(json.dumps(seal), encoding="utf-8")
            return {"refreshed": True, "remaining": [self.c.root]}

        self.ui.refresh.side_effect = observe
        self.rejected()
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["roots"], [self.c.sibling])

    def test_initial_remaining_stays_pending_without_refresh(self):
        self.ui.sidebar.side_effect = lambda titles: {"removed": [], "remaining": [self.c.root]}
        report = self.receipt(self.ui.start(), "pending", 0, 0)
        self.check_calls(0, 1)
        self.assertEqual(report["remaining"], [self.c.root])
        self.assertEqual(report["reappeared"], [])

    def test_final_clear_refresh_with_new_pin_is_not_a_pass(self):
        def observe(titles):
            if self.ui.refresh.call_count == 3:
                path = self.c.home / ".codex-global-state.json"
                path.write_text(json.dumps({"pinned-thread-ids": [self.c.root]}), encoding="utf-8")
            return {"refreshed": True, "remaining": []}

        self.ui.refresh.side_effect = observe
        _, outcome = self.ui.start()
        self.check_calls(3, 1)
        self.assertNotEqual(outcome["recents"]["status"], "checked")

    def test_reappearing_lock_prevents_archive(self):
        def observe(titles):
            self.marker = self.c.home / "thread-writer-locks" / (self.c.root + ".lock")
            self.marker.touch()
            return {"refreshed": True, "remaining": [self.c.root]}

        self.ui.refresh.side_effect = observe
        self.rejected()
        self.assertTrue(self.marker.is_file())

    def test_active_descendant_edge_prevents_archive(self):
        def observe(titles):
            self.c.link(self.c.sibling)
            return {"refreshed": True, "remaining": [self.c.root]}

        self.ui.refresh.side_effect = observe
        self.rejected()
        with desktop.fixtures.database(self.c.state) as db:
            self.assertEqual(db.execute("SELECT * FROM thread_spawn_edges").fetchall(),
                             [(self.c.root, self.c.sibling, "running")])

    def test_matching_local_catalog_reinserted_after_clear_scan_restarts_checks(self):
        def observe(titles):
            if self.ui.refresh.call_count == 3:
                self.c.add_catalog(self.c.root, title=self.ui.title)
            return {"refreshed": True, "remaining": []}

        self.ui.refresh.side_effect = observe
        report = self.receipt(self.ui.start(), "checked", 6, 3)
        self.check_calls(6, 1)
        self.assertEqual(report["catalog_repairs"], [self.c.root])
        self.assertEqual(self.c.rows(), {("local", self.c.sibling, str(self.c.workspace), "same title")})

    def test_remote_conflict_during_local_reinsert_blocks_both_actions(self):
        def observe(titles):
            for host in ("local", "remote"):
                self.c.add_catalog(self.c.root, host=host, title=self.ui.title)
            return {"refreshed": True, "remaining": [self.c.root]}

        self.ui.refresh.side_effect = observe
        self.rejected()
        for host in ("local", "remote"):
            self.assertIn((host, self.c.root, str(self.c.workspace), self.ui.title), self.c.rows())

    def test_invalid_duplicate_observation_cannot_trigger_repair(self):
        self.ui.refresh.side_effect = lambda titles: {"refreshed": True, "remaining": [self.c.root] * 2}
        self.rejected()

    def test_reappeared_while_protected_preserves_last_observation(self):
        self.visible = {1}
        self.ui.sidebar.side_effect = lambda titles: {
            "removed": [], "remaining": [self.c.root] if self.ui.sidebar.call_count == 2 else []}
        report = self.receipt(self.ui.start(), "pending", 1, 0)
        self.check_calls(1, 2)
        self.assertEqual(report["reappeared"], [self.c.root])
        self.assertEqual(report["remaining"], [self.c.root])

    def test_remote_uuid_racing_local_repair_is_detected_before_delete(self):
        self.race_during_repair(copied=False)

    def test_copied_marker_racing_local_repair_is_detected_before_delete(self):
        self.race_during_repair(copied=True)

    def race_during_repair(self, *, copied):
        store = desktop.fixtures.store
        real_repair = store._repair_catalog
        other = []

        def inject(*args, **kwargs):
            # A second connection commits in the gap before BEGIN IMMEDIATE.
            if self.ui.refresh.called and not other:
                key = self.c.sibling if copied else self.c.root
                self.c.add_catalog(key, host="remote", title=self.ui.title if copied else "remote")
                other.append(key)
            return real_repair(*args, **kwargs)

        def observe(titles):
            self.c.add_catalog(self.c.root, title=self.ui.title)
            return {"refreshed": True, "remaining": [self.c.root]}

        self.ui.refresh.side_effect = observe
        with patch.object(store, "_repair_catalog", side_effect=inject):
            self.rejected()
        self.assertEqual(other, [self.c.sibling if copied else self.c.root])
        self.assertIn(("local", self.c.root, str(self.c.workspace), self.ui.title), self.c.rows())
        self.assertIn(("remote", other[0], str(self.c.workspace), self.ui.title if copied else "remote"),
                      self.c.rows())

    def test_catalog_reinserted_between_backend_and_first_scan(self):
        backend = desktop.launcher.clean_registered

        def reinsert(*args, **kwargs):
            done = backend(*args, **kwargs)
            self.c.add_catalog(self.c.root, title=self.ui.title)
            return done

        with patch.object(desktop.launcher, "clean_registered", side_effect=reinsert) as clean:
            outcome = self.ui.start()
        clean.assert_called_once()
        self.check_calls(3, 1)
        report = self.receipt(outcome, "checked", 3, 3)
        self.assertEqual(report["catalog_repairs"], [self.c.root])
        self.assertEqual(self.c.rows(), {("local", self.c.sibling, str(self.c.workspace), "same title")})

    def test_failed_refresh_is_not_counted_as_verified(self):
        good = {"refreshed": True, "remaining": []}
        self.ui.refresh.side_effect = [good, desktop.launcher.subprocess.CalledProcessError(1, "helper"),
                                       good, good, good]
        outcome = self.ui.start()
        self.check_calls(5, 1)
        report = self.receipt(outcome, "checked", 4, 3)
        self.assertEqual(report["refresh_attempts"], 5)

    def test_invalid_final_refresh_cannot_return_a_successful_exit(self):
        good = {"refreshed": True, "remaining": []}
        self.ui.refresh.side_effect = [good, good, {"refreshed": 1, "remaining": []}]
        code, result = self.ui.start()
        self.check_calls(3, 1)
        self.assertEqual((code, result["test"]["exit_code"], result["cleanup"]["status"]),
                         (1, 0, "complete"))
        report = result["recents"]
        self.assertEqual(report["status"], "unverified")
        self.assertEqual((report["refresh_attempts"], report["refreshes"], report["stable_checks"]),
                         (3, 2, 0))

    def test_repeated_residual_after_last_refresh_is_pending(self):
        self.visible = {3, 6}
        outcome = self.ui.start()
        self.check_calls(6, 3)
        report = self.receipt(outcome, "pending", 6, 0)
        self.assertTrue(report["reason"])
        self.assertEqual(report["removed"], [self.c.root])
        self.assertEqual(report["reappeared"], [self.c.root])
        self.assertEqual(report["remaining"], [])

    def exercise_concurrent_write(self, mode):
        # Use a separate real WAL writer after the first snapshot read. The writer
        # must not block on the process that is about to hand off to Desktop.
        c = self.c
        with desktop.fixtures.database(c.state) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        pin_check = desktop.launcher.check_preference_pins
        changes = []

        def write_and_check(home, targets, verified):
            pin_check(home, targets, verified)
            if self.ui.refresh.call_count != 1 or (changes and mode != "busy"):
                return
            if len(changes) > 6:
                raise AssertionError("retry must be bounded")
            with desktop.fixtures.database(c.state) as db:
                name = self.ui.title if mode == "conflict" else f"working {len(changes)}"
                db.execute("UPDATE threads SET name=? WHERE id=?", (name, c.sibling))
            changes.append(name)

        self.visible = {1}
        with patch.object(desktop.launcher, "check_preference_pins", side_effect=write_and_check):
            outcome = self.ui.start()
        self.assertTrue(changes)
        self.assertLessEqual(len(changes), 6)
        with desktop.fixtures.database(c.state) as db:
            self.assertEqual(db.execute("SELECT name FROM threads WHERE id=?", (c.sibling,)).fetchone(),
                             (changes[-1],))
        return outcome

    def test_unrelated_wal_commit_gets_a_fresh_snapshot(self):
        result = self.exercise_concurrent_write("unrelated")
        self.check_calls(4, 2)
        self.receipt(result, "checked", 4, 3)

    def test_changed_identity_in_new_snapshot_blocks_repair(self):
        _, result = self.exercise_concurrent_write("conflict")
        self.check_calls(1, 1)
        self.assertIn("marker", result["recents"]["reason"])
        self.assertEqual(result["recents"]["status"], "pending")

    def test_continuously_changing_database_stops_without_archive(self):
        _, result = self.exercise_concurrent_write("busy")
        self.check_calls(1, 1)
        self.assertEqual(result["recents"]["status"], "pending")
        self.assertIn("database changed", result["recents"]["reason"])

    def test_folded_project_limits_claim_to_recents_across_all_observations(self):
        good = {"refreshed": True, "remaining": []}
        self.ui.refresh.side_effect = [good, dict(good, scope="recents"), good]
        report = self.receipt(self.ui.start(), "checked", 3, 3)
        self.check_calls(3, 1)
        self.assertEqual(report["scope"], "recents")

    def test_initial_limited_view_cannot_be_promoted_to_a_full_sidebar(self):
        self.ui.sidebar.side_effect = lambda titles: {"removed": [], "remaining": [], "scope": "recents"}
        result = self.ui.start()
        self.check_calls(3, 1)
        self.assertEqual(self.receipt(result, "checked", 3, 3)["scope"], "recents")

    def test_unrecognized_refresh_scope_is_not_evidence(self):
        self.ui.refresh.side_effect = lambda titles: {"refreshed": True, "remaining": [], "scope": "unknown"}
        self.rejected()

    def test_replacing_catalog_with_same_contents_during_refresh_stops_action(self):
        def observe(titles):
            path = self.c.catalog
            original = path.with_suffix(".old")
            path.rename(original)
            path.write_bytes(original.read_bytes())
            return {"refreshed": True, "remaining": [self.c.root]}

        self.ui.refresh.side_effect = observe
        self.rejected()
        self.assertTrue(self.c.catalog.with_suffix(".old").is_file())
        self.assertTrue(self.c.catalog.is_file())

    def test_during_refresh_changed_ancestor_never_receives_archive(self):
        def observe(titles):
            self.c.link(self.c.root, parent=self.c.sibling)
            return {"refreshed": True, "remaining": [self.c.root]}

        self.ui.refresh.side_effect = observe
        self.rejected()
        with desktop.fixtures.database(self.c.state) as db:
            self.assertEqual(db.execute("SELECT * FROM thread_spawn_edges").fetchall(),
                             [(self.c.sibling, self.c.root, "running")])

    def test_source_observed_during_refresh_revokes_later_catalog_repair(self):
        c = self.c

        def observe(titles):
            with desktop.fixtures.database(c.state) as db:
                db.execute("INSERT INTO threads VALUES(?,?,?,?,?,1)",
                           (c.root, str(c.workspace), str(c.paths[c.root]), self.ui.title, 0))
            c.add_catalog(c.root, title=self.ui.title)
            return {"refreshed": True, "remaining": [c.root]}

        self.ui.refresh.side_effect = observe
        self.rejected()
        with desktop.fixtures.database(c.state) as db:
            self.assertEqual(db.execute("DELETE FROM threads WHERE id=?", (c.root,)).rowcount, 1)
        self.ui.refresh.side_effect = None
        for _ in range(2):
            code, result = self.ui.invoke("finish")
            self.assertEqual((code, result["cleanup"]["status"]), (1, "pending"))
            self.assertIn(("local", c.root, str(c.workspace), self.ui.title), c.rows())
            self.check_calls(1, 1)

    def test_issued_but_unsettled_archive_requires_refresh_before_retry(self):
        self.visible = {1}

        def send(titles):
            self.events.append("sidebar")
            if self.ui.sidebar.call_count == 1:
                return {"removed": [], "remaining": [self.c.root], "retryable": [self.c.root]}
            return {"removed": [self.c.root], "remaining": []}

        self.ui.sidebar.side_effect = send
        result = self.ui.start()
        self.check_calls(4, 2)
        report = self.receipt(result, "checked", 4, 3)
        self.assertEqual(report["removed"], [self.c.root])
        self.assertEqual(self.events, ["sidebar", "refresh", "sidebar"] + ["refresh"] * 3)

    def test_unsettled_archive_clears_on_its_own_without_another_invocation(self):
        self.ui.sidebar.side_effect = lambda titles: {
            "removed": [], "remaining": [self.c.root], "retryable": [self.c.root]}
        self.receipt(self.ui.start(), "checked", 3, 3)
        self.check_calls(3, 1)

    def test_retryable_must_correspond_to_an_actual_visible_target(self):
        self.ui.sidebar.side_effect = lambda titles: {
            "removed": [], "remaining": [], "retryable": [self.c.root]}
        _, result = self.ui.start()
        self.check_calls(0, 1)
        self.assertEqual(result["recents"]["status"], "unverified")

    def launch_pair(self, conflict):
        c = self.c
        deliveries = []
        titles = {}

        def create(command, workspace, env):
            with patch.dict(desktop.os.environ, env):
                for _ in range(2):
                    key = c.add_thread()
                    titles[key] = desktop.launcher.record_created(workspace, key) + "Same role"
                    c.set_titles(key, titles[key], titles[key])
                c.sibling = c.add_thread(active=True)
            return {"status": "passed", "exit_code": 0}

        def desktop_queue(batch):
            # The Desktop action can coalesce simultaneous clicks. Each remaining
            # root needs a new observation and authorization after its predecessor.
            ids = sorted(batch)
            deliveries.append(batch)
            if conflict and len(deliveries) == 1:
                other = sorted(titles)[1]
                c.add_catalog(other, host="remote", title=titles[other])
            return {"removed": ids[:1], "remaining": ids[1:]}

        c.command.side_effect = create
        c.cli.side_effect = c.remove_leaf
        self.ui.sidebar.side_effect = desktop_queue
        self.ui.refresh.side_effect = None
        outcome = self.ui.invoke("run", "--workspace", str(c.workspace), "--", "fixture")
        ordered = sorted(titles)
        self.assertEqual(deliveries, [{i: titles[i]} for i in ordered[:1 if conflict else 2]])
        self.assertEqual([event.args[0][-1] for event in c.cli.call_args_list], ordered)
        c.command.assert_called_once()
        self.assertTrue(c.paths[c.sibling].is_file())
        return outcome, titles

    def test_per_root_serial_archive_and_whole_batch_refresh(self):
        outcome, titles = self.launch_pair(False)
        report = self.receipt(outcome, "checked", 3, 3)
        self.assertEqual(report["removed"], sorted(titles))
        self.assertEqual(self.ui.refresh.call_args_list, [call(titles)] * 3)

    def test_conflict_between_roots_stops_second_archive(self):
        outcome, titles = self.launch_pair(True)
        self.assertNotEqual(outcome[1]["recents"]["status"], "checked")
        self.ui.refresh.assert_not_called()
        other = sorted(titles)[1]
        self.assertIn(("remote", other, str(self.c.workspace), titles[other]), self.c.rows())
