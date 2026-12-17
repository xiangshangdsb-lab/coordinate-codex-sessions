"""Offline checks for a transient Desktop helper exit within one cleanup."""

import subprocess
import unittest
from unittest.mock import call, patch

import test_desktop_recents as desktop


class SidebarRecheck(unittest.TestCase):
    def setUp(self):
        self.ui = desktop.DesktopRecents()
        self.addCleanup(self.ui.doCleanups)
        self.ui.setUp()
        self.case = self.ui.case

    def check_run(self, first, *, retry=False, conflict=False, status="unverified"):
        ui, c = self.ui, self.case
        delays = []

        def pause(seconds):
            if ui.sidebar.call_count == 1:
                delays.append(seconds)
                if conflict and len(delays) == 1:
                    c.add_catalog(c.root, host="remote", title=ui.title)

        def sidebar(titles):
            if ui.sidebar.call_count == 1 or status == "unverified":
                if ui.sidebar.call_count > 2:
                    raise AssertionError("unexpected third attempt")
                raise first
            return {"removed": [], "remaining": [c.root] if status == "pending" else []}

        ui.sidebar.side_effect = sidebar
        with patch.object(desktop.launcher.time, "sleep", side_effect=pause):
            code, result = ui.start()
        c.command.assert_called_once()
        c.cli.assert_called_once()
        self.assertEqual((code, result["cleanup"]["status"]), (int(status == "pending"), "complete"), result)
        self.assertEqual(result["recents"]["status"], status)
        self.assertEqual(ui.sidebar.call_args_list, [call({c.root: ui.title})] * (2 if retry else 1))
        if retry or conflict:
            self.assertTrue(delays and all(delay > 0 for delay in delays))
        if conflict:
            self.assertIn(("remote", c.root, str(c.workspace), ui.title), c.rows())

    def test_nonzero_then_success(self):
        self.check_run(subprocess.CalledProcessError(1, "helper"), retry=True, status="checked")

    def test_retry_reports_pending(self):
        self.check_run(subprocess.CalledProcessError(1, "helper"), retry=True, status="pending")

    def test_second_nonzero_stops(self):
        self.check_run(subprocess.CalledProcessError(1, "helper"), retry=True)

    def test_remote_copy_during_wait_blocks_retry(self):
        self.check_run(subprocess.CalledProcessError(1, "helper"), conflict=True)

    def test_timeout_stops(self):
        self.check_run(subprocess.TimeoutExpired("helper", 30))

    def test_denied_stops(self):
        self.check_run(PermissionError("denied"))

    def test_parse_error_stops(self):
        self.check_run(ValueError("invalid JSON"))

    def test_interrupt_stops(self):
        self.check_run(KeyboardInterrupt())
