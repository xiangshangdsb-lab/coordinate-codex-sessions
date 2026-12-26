"""Status waits on private receipts without launching any peers or claiming work."""
from contextlib import redirect_stderr
import io
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import auto
from peer_interaction import USER_INPUT, publish_request


class StatusWait(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.run = Path(tmp.name).resolve()
        auto.write_json(self.run / "request.json", {"goal": "Compare"})
        self.progress = self.run / "progress.json"
        auto.write_json(self.progress, {"status": "running"})
        self.args = ["--status", str(self.run), "--wait", "30"]

    def test_decision_wakes_wait_without_dispatch_and_repeated_check_is_immediate(self):
        def ask(seconds):
            pause.assert_called_once()
            publish_request(self.run / "interactions", {"method": USER_INPUT,
                            "params": {"questions": [{"id": "1", "question": "Choose"}]}})
        with patch("peer_rpc.PeerRPC") as rpc, patch.object(auto.time, "sleep", side_effect=ask) as pause:
            code, status = auto.main(self.args)
            self.assertEqual(code, 0)
            self.assertEqual(len(status["requests"]), 1)
            self.assertEqual(auto.main(self.args), (code, status))
            pause.assert_called_once()
            rpc.assert_not_called()
        self.assertFalse((self.run / "launcher.lock").exists())

    def test_wait_uses_one_deadline_and_reads_route_counts_once(self):
        db = sqlite3.connect(self.run / "board.sqlite3")
        with db:
            db.execute("CREATE TABLE tasks(state TEXT)")
            db.execute("INSERT INTO tasks VALUES ('active')")
        db.close()
        now = 0

        def advance(seconds):
            nonlocal now
            now += seconds
            self.assertLessEqual(now, 1)

        with patch.object(auto.time, "monotonic", side_effect=lambda: now), \
                patch.object(auto.time, "sleep", side_effect=advance) as pause, patch.object(
                    sqlite3, "connect", wraps=sqlite3.connect) as connect:
            code, status = auto.main([*self.args[:-1], "1"])
            self.assertEqual(code, 0)
            self.assertEqual(status["route_counts"], {"active": 1})
            self.assertEqual(pause.call_count, 2)
            connect.assert_called_once()

    def test_finished_or_interrupted_work_returns_immediately(self):
        def stop(seconds):
            pause.assert_called_once()
            auto.write_json(self.progress, {"status": "interrupted", "message": "Stopped"})
        with patch.object(auto.time, "sleep", side_effect=stop) as pause:
            self.assertEqual(auto.main(self.args)[1]["message"], "Stopped")
            self.assertEqual(auto.main(self.args)[1]["status"], "interrupted")
            auto.write_json(self.progress, {"status": "completed"})
            self.assertEqual(auto.main(self.args)[1]["status"], "completed")
            pause.assert_called_once()

    def test_unavailable_route_counts_do_not_hide_an_open_question(self):
        (self.run / "board.sqlite3").write_bytes(b"unreadable board")
        publish_request(self.run / "interactions", {"method": USER_INPUT, "params": {"questions": []}})
        code, status = auto.main(self.args[:2])
        self.assertEqual(code, 1)
        self.assertIn("route_error", status)
        self.assertEqual(len(status["requests"]), 1)

    def test_wait_is_bounded_and_only_valid_for_status(self):
        with redirect_stderr(io.StringIO()):
            for args in ([*self.args[:-1], "-1"], [*self.args[:-1], "301"], ["--goal", "query", "--wait", "3"]):
                with self.assertRaises(SystemExit):
                    auto.arguments(args)
