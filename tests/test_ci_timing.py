"""Observe the isolated bundle runner without weakening its 240-second or coverage gates.

Only case identifiers, durations and static phase/status labels belong in diagnostics.
A failed/aborted run must not emit a matrix result or start a later phase.
"""
from contextlib import redirect_stderr, redirect_stdout
import io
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

    def check_bundle(self):
        with redirect_stdout(self.log), redirect_stderr(self.log):
            check_upgrade.bundled_tests(self.source, self.home)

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
