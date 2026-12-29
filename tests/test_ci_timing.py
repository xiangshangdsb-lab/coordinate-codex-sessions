"""Observe the isolated bundle runner without weakening its 240-second or coverage gates.

Only case identifiers, durations and static phase/status labels belong in diagnostics.
A failed/aborted run must not emit a matrix result or start a later phase.
"""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import check_upgrade


class BundleTiming(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.source = self.home / "isolated"
        (self.source / "tests").mkdir(parents=True)
        for name in check_upgrade.DSH_TESTS:
            (self.source / name).touch()
        self.report = self.home / "output"
        self.log = io.StringIO()
        env = patch.dict(os.environ, GITHUB_OUTPUT=str(self.report))
        env.start()
        self.addCleanup(env.stop)

    def fixture(self, action):
        (self.source / "tests/test_peer_answers.py").write_text(
            "import sys, time, unittest\n"
            "class Case(unittest.TestCase):\n"
            "    def test_a(self): time.sleep(.01)\n"
            "    def test_b(self):\n"
            "        print('synthetic-private-output', file=sys.stderr, flush=True)\n"
            "        print('synthetic-private-output', flush=True)\n"
            f"        {action}\n", encoding="utf-8")

    def check_bundle(self, **options):
        with redirect_stdout(self.log), redirect_stderr(self.log):
            check_upgrade.bundled_tests(self.source, self.home, **options)

    def test_real_timeout_preserves_active_case_and_slowest_completed_case(self):
        self.fixture("time.sleep(30)")
        run = subprocess.run

        def short_timeout(command, **kwargs):
            # Exercise the actual subprocess kill path without spending 240s.
            self.assertEqual(kwargs["timeout"], 240)
            kwargs["timeout"] = 2
            return run(command, **kwargs)

        with patch.object(subprocess, "run", side_effect=short_timeout) as calls, \
                patch.object(check_upgrade, "PROGRESS_INTERVAL", .2):
            with self.assertRaises((AssertionError, subprocess.TimeoutExpired)) as failure:
                self.check_bundle()
        self.assertEqual(calls.call_count, 1)
        self.assertFalse(self.report.exists())
        log = self.log.getvalue() + str(failure.exception)
        self.assertIn("Bundled Python running", log)
        self.assertIn("active=test_peer_answers.Case.test_b", log)
        self.assertRegex(log, r"active=test_peer_answers.Case.test_b active_ms=\d+")
        self.assertIn("completed=1/2", log)
        self.assertRegex(log, r"test_peer_answers.Case.test_a=\d+ms")
        self.assertIn("timed out", log)
        self.assertNotIn("synthetic-private-output", log)
        self.assertNotIn(str(self.home), log)

    def test_bundled_failure_names_the_case_without_reprinting_child_output(self):
        self.fixture("self.fail('synthetic-private-output')")
        with self.assertRaises(AssertionError) as failure:
            self.check_bundle()
        log = self.log.getvalue() + str(failure.exception)
        self.assertFalse(self.report.exists())
        self.assertIn("failed=test_peer_answers.Case.test_b", log)
        self.assertIn("site=test_peer_answers.py:7", log)
        self.assertNotIn("synthetic-private-output", log)
        self.assertNotIn(str(self.home), log)

    def test_early_successful_exit_without_coverage_is_a_visible_failure(self):
        self.fixture("import os; os._exit(0)")
        with self.assertRaises((AssertionError, OSError)) as failure:
            self.check_bundle()
        log = self.log.getvalue() + str(failure.exception)
        self.assertIn("active=test_peer_answers.Case.test_b", log)
        self.assertIn("missing or invalid coverage", log)
        self.assertNotIn(str(self.home), log)
        self.assertFalse(self.report.exists())

    def more_groups(self, action="pass"):
        (self.source / "tests/test_dsh_install.py").write_text(
            "import unittest, os, pathlib, tempfile\n"
            "class Install(unittest.TestCase):\n"
            "    def test_probe(self):\n"
            "        self.assertNotIn('GITHUB_OUTPUT', os.environ)\n"
            "        self.assertEqual(pathlib.Path.home().name, 'shell')\n"
            "        self.assertEqual(pathlib.Path.home().resolve(), pathlib.Path(tempfile.gettempdir()).resolve())\n"
            "        if pathlib.Path('stop-probe').exists(): os._exit(0)\n"
            "        pathlib.Path('probe-done').touch()\n", encoding="utf-8")
        for module in ("test_dispatch_persistence", "test_schedule_progress"):
            (self.source / f"tests/{module}.py").write_text(
                "import unittest, os, time, pathlib\n"
                "class Extra(unittest.TestCase):\n"
                "    def test_d(self):\n"
                f"        {action}\n", encoding="utf-8")

    def research_fixture(self, action):
        (self.source / "tests/test_research_reliability.py").write_text(
            "import os, sys, time, unittest\n"
            "class Research(unittest.TestCase):\n"
            "    def test_c(self):\n"
            "        print('synthetic-private-output', flush=True)\n"
            f"        {action}\n", encoding="utf-8")

    def test_parallel_bundle_isolated_and_complete_before_node(self):
        # Both groups must be running with different homes for these peers to rendezvous.
        for fixture, mine, other in ((self.fixture, "main", "research"),
                                    (self.research_fixture, "research", "main")):
            fixture("import os, pathlib, tempfile; "
                    "self.assertNotIn('GITHUB_OUTPUT', os.environ); "
                    "self.assertTrue(pathlib.Path('probe-done').is_file()); "
                    "here = pathlib.Path(tempfile.gettempdir()).resolve(); "
                    "self.assertEqual(here, pathlib.Path.home().resolve()); "
                    f"pathlib.Path('{mine}').write_text(str(here), encoding='utf-8'); "
                    f"self.assertTrue(any(pathlib.Path('{other}').exists() or time.sleep(.02) for _ in range(200)))")
        self.more_groups()
        self.check_bundle(parallel=True)
        self.assertNotEqual((self.source / "main").read_bytes(), (self.source / "research").read_bytes())
        line, = self.report.read_text(encoding="utf-8").splitlines()
        self.assertEqual(json.loads(line.split("=", 1)[1])["passed"], [
            "test_dispatch_persistence.Extra.test_d", "test_dsh_install.Install.test_probe",
            "test_peer_answers.Case.test_a", "test_peer_answers.Case.test_b",
            "test_research_reliability.Research.test_c", "test_schedule_progress.Extra.test_d"])
        self.assertIn("Bundled Node passed", self.log.getvalue())
        self.assertNotIn("synthetic-private-output", self.log.getvalue())

    def test_parallel_failure_or_missing_group_never_reports_coverage(self):
        self.fixture("pass")
        self.more_groups()
        for action in ("self.fail('synthetic-private-output')", "os._exit(0)"):
            with self.subTest(action=action):
                self.research_fixture(action)
                with self.assertRaises(AssertionError):
                    self.check_bundle(parallel=True)
                self.assertFalse(self.report.exists())
                self.assertNotIn("Bundled Node", self.log.getvalue())
                self.assertNotIn("synthetic-private-output", self.log.getvalue())

    def test_parallel_discovery_disagreement_fails_before_node(self):
        self.fixture("pass")
        self.more_groups()
        self.research_fixture("pass")
        with (self.source / "tests/test_research_reliability.py").open("a", encoding="utf-8") as stream:
            stream.write("if 'research' in sys.argv:\n"
                         "    class Extra(unittest.TestCase):\n"
                         "        def test_extra(self): pass\n")
        with self.assertRaisesRegex(AssertionError, "coverage"):
            self.check_bundle(parallel=True)
        self.assertFalse(self.report.exists())
        self.assertNotIn("Bundled Node", self.log.getvalue())

    def test_parallel_shared_deadline_stops_and_reaps_all_children(self):
        self.fixture("time.sleep(30)")
        self.research_fixture("time.sleep(30)")
        self.more_groups("time.sleep(30)")
        processes = []
        launch = subprocess.Popen

        def observe(*args, **kwargs):
            process = launch(*args, **kwargs)
            processes.append(process)
            return process

        self.assertEqual(check_upgrade.BUNDLE_SECONDS, 240)
        # The install probe and four fresh interpreters share this synthetic
        # deadline. On Windows their cold starts alone can exceed two seconds.
        # Keep the actual sleeping processes, timeout and reaping assertions.
        limit = 10 if os.name == "nt" else 4
        with patch.object(check_upgrade, "BUNDLE_SECONDS", limit), \
                patch.object(subprocess, "Popen", side_effect=observe), \
                patch.object(subprocess, "run", wraps=subprocess.run) as launches, \
                patch.object(check_upgrade, "PROGRESS_INTERVAL", .2):
            with self.assertRaisesRegex(AssertionError, "timed out"):
                self.check_bundle(parallel=True)
        self.assertEqual(len(processes), 5)
        budgets = [call.kwargs["timeout"] for call in launches.call_args_list]
        self.assertEqual(len(budgets), 5)
        self.assertLessEqual(budgets[0], limit)
        for remaining in budgets[1:]:
            self.assertGreater(remaining, 0)
            self.assertLess(remaining, budgets[0], "worker restarted the probe's budget")
        self.assertEqual(processes[0].returncode, 0)
        self.assertIn("shell", processes[0].args)
        self.assertEqual({p.args[-1] for p in processes[1:]}, {"main", "receipts", "schedule", "research"})
        self.assertTrue(all(process.returncode is not None for process in processes))
        self.assertFalse(self.report.exists())
        for module in ("test_dispatch_persistence", "test_schedule_progress"):
            self.assertIn(f"active={module}.Extra.test_d", self.log.getvalue())
        self.assertIn("active=test_research_reliability.Research.test_c", self.log.getvalue())
        self.assertIn("active=test_peer_answers.Case.test_b", self.log.getvalue())

    def test_install_probe_must_publish_coverage_before_starting_other_groups(self):
        self.fixture("pass")
        self.more_groups()
        self.research_fixture("pass")
        (self.source / "stop-probe").touch()
        with patch.object(subprocess, "run", wraps=subprocess.run) as calls:
            with self.assertRaisesRegex(AssertionError, "missing or invalid coverage"):
                self.check_bundle(parallel=True)
        self.assertEqual(calls.call_count, 1)
        self.assertFalse(self.report.exists())
        self.assertFalse((self.source / "probe-done").exists())

    def test_grouping_cannot_discard_suite_level_validation(self):
        self.fixture("pass")
        self.more_groups()
        self.research_fixture("pass")
        with (self.source / "tests/test_peer_answers.py").open("a", encoding="utf-8") as f:
            f.write("class Checked(unittest.TestSuite):\n"
                    "    def run(self, result, debug=False):\n"
                    "        raise RuntimeError('required fixture failed')\n"
                    "def load_tests(loader, suite, pattern):\n"
                    "    return Checked(suite)\n")
        with self.assertRaises(AssertionError):
            self.check_bundle(parallel=True)
        self.assertFalse(self.report.exists())
        self.assertNotIn("Bundled Node", self.log.getvalue())

    def test_bundle_overlaps_native_waits_with_research_and_keeps_modules_intact(self):
        self.more_groups()
        for module in ("test_board_pages", "test_dsh_receipts", "test_downgrade_guards",
                       "test_research_reliability"):
            (self.source / "tests" / (module + ".py")).write_text(
                "import unittest, pathlib\n"
                "class Case(unittest.TestCase):\n"
                "    def record(self, label):\n"
                "        out = pathlib.Path(pathlib.Path.home().name + '.order')\n"
                "        with out.open('a') as f: f.write(__name__ + label + '\\n')\n"
                "    def test_a(self): self.record('a')\n"
                "    def test_b(self): self.record('b')\n", encoding="utf-8")
        self.check_bundle(parallel=True)
        for worker, modules in (("main", ("test_dsh_receipts", "test_board_pages")),
                                ("research", ("test_research_reliability", "test_downgrade_guards"))):
            self.assertEqual((self.source / (worker + ".order")).read_text().splitlines(),
                             [module + label for module in modules for label in "ab"])

    def test_missing_or_silently_exited_receipt_and_schedule_workers_fail_closed(self):
        self.fixture("pass")
        self.research_fixture("pass")
        for group in ("receipts", "schedule"):
            with self.subTest(group=group):
                self.more_groups(f"if pathlib.Path.home().name == '{group}': os._exit(0)")
                with self.assertRaisesRegex(AssertionError, "missing or invalid coverage"):
                    self.check_bundle(parallel=True)
                self.assertFalse(self.report.exists())
                self.assertNotIn("Bundled Node", self.log.getvalue())

    def test_isolated_windows_shell_retains_system_paths_only(self):
        env = dict(COMSPEC="shell", PROGRAMFILES="programs", SYSTEMDRIVE="drive",
                   APPDATA="private-user-dir", LOCALAPPDATA="private-local-dir", TEST_PRIVATE_VALUE="private")
        with patch.dict(os.environ, env):
            clean = check_upgrade.isolated_environment(self.home)
        for key in ("COMSPEC", "PROGRAMFILES", "SYSTEMDRIVE"):
            self.assertEqual(clean.get(key), env[key])
        for key in ("APPDATA", "LOCALAPPDATA"):
            self.assertTrue(Path(clean[key]).is_relative_to(self.home))
        self.assertNotIn("TEST_PRIVATE_VALUE", clean)
        self.assertNotIn("GITHUB_OUTPUT", clean)

    def test_page_fixtures_share_only_the_closed_input(self):
        import test_board_pages as pages
        with patch.object(pages.board, "run", wraps=pages.board.run) as calls:
            first, other = pages.Pages(), pages.Pages()
            for sample in (first, other):
                self.addCleanup(sample.doCleanups)
                sample.setUp()
            self.assertLessEqual(calls.call_count, 7)
        self.assertFalse(first.db.samefile(other.db))
        before = other.db.read_bytes()
        self.assertEqual(first.db.read_bytes(), before)
        first.call("claim", "--actor", "a", "--task", "z")
        first.tell()
        self.assertEqual(other.db.read_bytes(), before)
        self.assertEqual(pages.board.get_inbox(other.db, "b")["messages"], [])

    def test_temp_probe_uses_real_closed_full_delete_commits(self):
        import sqlite3
        traced = []
        connect = sqlite3.connect

        def observe(name, *args, **kwargs):
            self.assertTrue(Path(name).is_relative_to(self.home))
            db = connect(name, *args, **kwargs)
            db.set_trace_callback(traced.append)
            return db

        before = set(self.home.iterdir())
        with patch.object(sqlite3, "connect", side_effect=observe):
            times = check_upgrade.commit_sample(self.home)
        self.assertEqual(before, set(self.home.iterdir()))
        self.assertGreaterEqual(len(times), 8)
        self.assertTrue(all(value > 0 for value in times))
        sql = [x.lower().strip() for x in traced]
        self.assertIn("pragma synchronous", sql)
        self.assertIn("pragma journal_mode", sql)
        self.assertGreaterEqual(sql.count("commit"), len(times))
        self.assertNotIn("pragma synchronous=off", sql)

    def test_only_hosted_windows_compares_temporary_disk_roots_in_both_orders(self):
        root = self.home / "runner"
        root.mkdir()
        ordinary = Path(tempfile.gettempdir()).resolve()
        seen = []

        def simulate(folder):
            seen.append(folder)
            return [20 if folder == ordinary else 5] * 8

        runner = dict(RUNNER_TEMP=str(root), RUNNER_OS="Windows", GITHUB_ACTIONS="true",
                      RUNNER_ENVIRONMENT="github-hosted")
        with patch.dict(os.environ, runner), patch.object(check_upgrade, "commit_sample", side_effect=simulate), \
                redirect_stdout(self.log):
            for field, value in (("RUNNER_ENVIRONMENT", "self-hosted"), ("RUNNER_OS", "Linux"),
                                 ("GITHUB_ACTIONS", "false"), ("RUNNER_TEMP", ""), ("RUNNER_TEMP", "relative")):
                with patch.dict(os.environ, {field: value}):
                    self.assertIsNone(check_upgrade.ci_scratch())
            self.assertFalse(seen)
            self.assertEqual(check_upgrade.ci_scratch(), root.resolve())
            self.assertEqual(seen, [ordinary, root.resolve(), root.resolve(), ordinary])
            with patch.object(check_upgrade, "commit_sample", return_value=[10] * 8):
                self.assertIsNone(check_upgrade.ci_scratch())
            with patch.object(check_upgrade, "commit_sample", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    check_upgrade.ci_scratch()
        self.assertNotIn(str(self.home), self.log.getvalue())
        self.assertIn("FULL/DELETE", self.log.getvalue())
