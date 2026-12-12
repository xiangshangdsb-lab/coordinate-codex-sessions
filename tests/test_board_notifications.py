"""Check wake-up reservations against the current state of the local board."""

from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import board
import notify


class NotificationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "sample.sqlite3"
        self.command("init", "--lead", "a", "--goal", "Review", "--acceptance", "Verified")
        for actor in ("a", "b"):
            self.command("join", "--actor", actor, "--thread", str(uuid4()))
        msg = self.command("tell", "--actor", "a", "--to", "b", "--kind", "question", "--body", "Ready?")
        self.args = SimpleNamespace(db=self.db, actor="a", message=msg["id"], wait=0, retry=False)
        queue = patch.object(notify, "queue_message", return_value=("queued", ""))
        self.queue = queue.start()
        self.addCleanup(queue.stop)

    def command(self, *args):
        return board.run(board.parse(["--db", str(self.db), *args]))

    def just_before_reservation(self, *command):
        def open_board(path, mode="rw"):
            if mode == "rw":
                self.command(*command)
            return board.connect(path, mode)

        with patch.object(notify, "connect", side_effect=open_board):
            return notify.send(self.args)

    def test_read_receipt_arriving_before_reservation_prevents_an_unnecessary_wake(self):
        result = self.just_before_reservation("ack", "--actor", "b", "--message", str(self.args.message))
        self.assertIsNotNone(result["ack_at"])
        self.queue.assert_not_called()
        self.assertIsNone(result["notification"])

    def test_pause_before_reservation_blocks_even_an_explicit_retry(self):
        notify.send(self.args)
        self.args.retry = True
        with self.assertRaises(board.BoardError) as caught:
            self.just_before_reservation("stop", "--actor", "a")
        self.assertEqual(caught.exception.code, "project_inactive")
        self.queue.assert_called_once()
        self.assertEqual(notify.latest_attempt(self.db, self.args.message)["id"], 1)

    def test_queue_receipt_is_not_an_ack_and_retry_is_explicit(self):
        first = notify.send(self.args)
        self.assertIsNone(first["ack_at"])
        self.assertEqual(first["notification"]["state"], "queued")
        self.assertEqual(notify.send(self.args), first)
        self.queue.assert_called_once()
        self.args.retry = True
        self.assertEqual(notify.send(self.args)["notification"]["id"], 2)
        self.command("ack", "--actor", "b", "--message", str(self.args.message))
        self.assertIsNotNone(notify.send(self.args)["ack_at"])
        self.assertEqual(self.queue.call_count, 2)
