"""Board snapshots preserve complete records with bounded storage reads."""

from contextlib import closing
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import board


class BoardStatus(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "board.sqlite3"
        self.command("init", "--lead", "a", "--goal", "Review", "--acceptance", "Verified")
        for number, actor in enumerate(("b", "a"), 1):
            self.command("join", "--actor", actor, "--thread", str(UUID(int=number)))

    def command(self, *args):
        return board.run(board.parse(["--db", str(self.db), *args]))

    def test_large_status_keeps_all_tasks_relations_and_events_with_bounded_reads(self):
        expected = []
        with closing(board.connect(self.db)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            for number in range(128):
                name = f"r{number}"
                expected.append(board.add(conn, SimpleNamespace(
                    actor="a", id=name, question=f"Question {number}", deliverable="Evidence",
                    acceptance="Verified", assignee="b" if number == 127 else None,
                    depends=["r2", "r0", "r1"] if number == 127 else [],
                    resource=["writer", "database"] if number == 127 else [],
                )))
        leased = self.command("claim", "--actor", "a", "--task", "r0")
        expected[0] = {key: value for key, value in leased.items() if key != "token"}
        reads = []
        connect = board.connect

        def traced(*args, **kwargs):
            conn = connect(*args, **kwargs)
            conn.set_trace_callback(lambda sql: reads.append(sql) if sql.lstrip().upper().startswith("SELECT") else None)
            return conn

        before = self.db.read_bytes()
        with patch.object(board, "connect", traced):
            status = self.command("status")
        self.assertEqual(status["tasks"], expected)
        self.assertEqual([row["alias"] for row in status["participants"]], ["a", "b"])
        self.assertEqual(status["tasks"][-1]["depends"], ["r0", "r1", "r2"])
        self.assertEqual(status["tasks"][-1]["resources"], ["database", "writer"])
        self.assertEqual([row["kind"] for row in status["events"]], ["init", "join", "join", *["add"] * 128, "claim"])
        self.assertTrue(all("token" not in task for task in status["tasks"]))
        self.assertEqual(self.db.read_bytes(), before)
        self.assertLessEqual(len(reads), 6)


if __name__ == "__main__":
    unittest.main()
