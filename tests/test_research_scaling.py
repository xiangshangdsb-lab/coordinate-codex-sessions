"""Bound redundant scheduling work without changing who may claim or review."""

from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_research_reliability import Host, review, route, work
import auto
import auto_run
import board


def answer(item):
    context = item["context"]
    return review(context) if "submission" in context else work(context, findings=item["route"]["id"])


class ResearchScaling(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name).resolve()

    def plan(self, routes, aliases="abcdefgh"):
        return auto.normalize({"goal": "Compare", "acceptance": "Check evidence", "routes": routes,
                               "peers": [{"alias": alias} for alias in aliases]}, self.directory)

    def test_independent_routes_make_one_claim_per_worker_assignment(self):
        for assignee in ("h", None):
            with self.subTest(assignee=assignee):
                count = 16
                plan = self.plan([route(f"r{i}", assignee=assignee) for i in range(count)])
                host = Host(answer)
                with patch.object(board, "claim", wraps=board.claim) as claims:
                    result = auto_run.run(plan, self.directory / (assignee or "any"), host, timeout_seconds=60)
                self.assertEqual(result["status"], "completed", result["message"])
                self.assertEqual(len(host.prompts), 2 * count)
                self.assertEqual([task["owner"] for task in result["routes"]],
                                 ["h"] * count if assignee else list("abcdefgh") * 2)
                for task in result["routes"]:
                    self.assertEqual(task["result"], task["id"])
                    self.assertNotEqual(task["reviewer"], task["owner"])
                self.assertEqual(claims.call_count, count)

    def test_expired_claim_current_assignee_and_resource_conflict_use_board_rules(self):
        plan = self.plan([route("first", assignee="a", resource=["Shared"]),
                          route("blocked", assignee="b", resource=["shared"]),
                          route("fallback"), route("moved", assignee="a")], aliases="abc")
        runner = auto_run.Run(plan, self.directory, Host(answer), 60, 2, 1)
        runner.setup()
        peers = runner.ensure_peers()
        runner.seed_tasks()
        with auto_run.transaction(runner.db) as conn:
            board.claim(conn, SimpleNamespace(actor="a", task="first", lease_seconds=-1))
            conn.execute("UPDATE tasks SET assignee = 'c' WHERE id = 'moved'")
        batch = runner.schedule()
        self.assertEqual([(item["actor"], item["task_id"]) for item in batch],
                         [("a", "first"), ("b", "fallback"), ("c", "moved")])
        runner.dispatch(batch, peers)
        result = runner.execute()
        self.assertEqual(result["status"], "completed", result["message"])
        self.assertEqual([(task["id"], task["owner"], task["attempt"]) for task in result["routes"]],
                         [("first", "a", 2), ("blocked", "b", 1), ("fallback", "b", 1), ("moved", "c", 1)])
        self.assertTrue(all(task["owner"] != task["reviewer"] for task in result["routes"]))
        self.assertEqual(len(runner.rpc.prompts), 8)
        with auto_run.transaction(runner.db, write=False) as conn:
            expired = conn.execute("SELECT task_id FROM events WHERE kind = 'lease_expired'").fetchall()
            self.assertEqual([row[0] for row in expired], ["first"])

    def test_saved_prompts_are_read_only_for_delivery_not_polling_or_buffered_replies(self):
        plan = self.plan([route("first"), route("other")], aliases="ab")
        plan["goal"] = "Preserve 全部约束\n" * 400 + "final constraint"

        class Stop(Host):
            def run_turns(self, prompts, **options):
                self.sent = prompts.copy()
                super().run_turns(prompts, **options)
                raise KeyboardInterrupt

        class Recover(Host):
            def find_turn(self, root, marker, **options):
                if root == delayed:
                    self.lookups += 1
                    if delivered and self.lookups <= 5:
                        return {"status": "inProgress", "live": True}
                return super().find_turn(root, marker, **options)

            def run_turns(self, prompts, **options):
                self.sent.extend(prompts.items())
                return super().run_turns(prompts, **options)

        for delivered in (True, False):
            with self.subTest(delivered=delivered):
                path = self.directory / ("poll" if delivered else "retry")
                first = Stop(answer)
                with self.assertRaises(KeyboardInterrupt):
                    auto_run.run(plan, path, first, timeout_seconds=60)
                delayed = next(iter(first.sent))
                resumed = Recover(answer)
                resumed.lookups, resumed.sent = 0, []
                resumed.turns = {key: value for key, value in first.turns.items() if delivered or key[0] != delayed}
                fetched = []
                connect = board.connect

                def read_row(cursor, values):
                    row = sqlite3.Row(cursor, values)
                    if "prompt" in row.keys() and row["prompt"]:
                        fetched.append(row["prompt"])
                    return row

                def traced(*args, **kwargs):
                    conn = connect(*args, **kwargs)
                    conn.row_factory = read_row
                    return conn

                with patch.object(board, "connect", traced):
                    result = auto_run.run(plan, path, resumed, timeout_seconds=60, poll_interval=0)
                self.assertEqual(result["status"], "completed", result["message"])
                self.assertEqual(resumed.lookups, 6 if delivered else 1)
                self.assertEqual(len(resumed.sent), 2 if delivered else 3)
                if not delivered:
                    self.assertEqual(resumed.sent[0], (delayed, first.sent[delayed]))
                self.assertEqual([task["result"] for task in result["routes"]], ["first", "other"])
                self.assertTrue(all(item["goal"] == plan["goal"] for item in resumed.prompts))
                self.assertEqual(len(fetched), len(resumed.sent))
                self.assertCountEqual(fetched, [prompt for _, prompt in resumed.sent])
