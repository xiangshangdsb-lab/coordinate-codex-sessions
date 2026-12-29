"""Work allocation and cold replay with mixed research assignees."""
from pathlib import Path
import tempfile
import unittest

from test_unbounded_peers import BatchPeer
from test_research_reliability import route
import auto
import auto_run


class MixedAssignees(unittest.TestCase):
    def exercise(self, routes, aliases="abc"):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp).resolve()
            plan = auto.normalize(dict(goal="Compare", acceptance="Verify",
                                       peers=[{"alias": a} for a in aliases], routes=routes), directory)
            host = BatchPeer(directory)
            result = auto_run.run(plan, directory, host, poll_interval=0)
            self.assertEqual(result["status"], "completed", result["message"])
            expected = {r["id"]: r for r in routes}
            self.assertCountEqual([r["id"] for r in result["routes"]], expected.keys())
            for row in result["routes"]:
                key = row["id"]
                self.assertEqual(row["state"], "accepted")
                self.assertIn(row["owner"], list(aliases))
                self.assertIn(row["reviewer"], list(aliases))
                self.assertNotEqual(row["owner"], row["reviewer"])
                if "assignee" in expected[key]:
                    self.assertEqual(row["owner"], expected[key]["assignee"])
                self.assertEqual(row["submission"]["evidence"][0]["observation"], key)
                self.assertEqual(row["review"]["verdict"], "accept")
                self.assertTrue(row["review"]["checks"])
                for stage in ("submission", "review"):
                    self.assertCountEqual([i["from_route"] for i in row[stage]["inputs_used"]],
                                          expected[key]["depends"])

            replay = BatchPeer(directory)
            saved = auto_run.run(plan, directory, replay, poll_interval=0)
            self.assertEqual(saved["status"], "completed")
            self.assertEqual(saved["routes"], result["routes"])
            self.assertFalse(replay.roots)
            self.assertEqual(replay.batches, [])

            sent = iter(host.prompts)
            batches = []
            seen = {}
            for index, roots in enumerate(host.batches):
                self.assertTrue(roots)
                batch = set()
                for _ in roots:
                    prompt = next(sent)
                    key = prompt["route"]["id"]
                    stage = "review" if "submission" in prompt["context"] else "work"
                    self.assertNotIn((key, stage), seen)
                    seen[key, stage] = index
                    batch.add((key, stage))
                batches.append(batch)
            self.assertIsNone(next(sent, None))
            for key, task in expected.items():
                self.assertLess(seen[key, "work"], seen[key, "review"])
                for dep in task["depends"]:
                    self.assertLess(seen[dep, "review"], seen[key, "work"])
            return batches

    def test_free_work_leaves_room_for_named_owners(self):
        batches = self.exercise([route("free"), route("one", assignee="a"),
                                 route("two", assignee="b")])
        self.assertEqual(list(map(len, batches)), [3, 3], batches)

    def test_non_v1_and_legacy_transports_keep_the_saved_allocation_policy(self):
        for host_mode in ("dsh", None):
            with self.subTest(host_mode=host_mode), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp).resolve()
                plan = auto.normalize(dict(goal="Inspect", acceptance="Verify",
                                           peers=[{"alias": a} for a in "abc"],
                                           routes=[route("free"), route("one", assignee="a"),
                                                   route("two", assignee="b")]), path)
                rpc = BatchPeer(path)
                rpc.host_mode = host_mode
                rpc.register_v1_roots = False
                result = auto_run.run(plan, path, rpc, poll_interval=0)
                self.assertEqual(result["status"], "completed", result["message"])
                self.assertEqual([row["owner"] for row in result["routes"]], ["a", "a", "b"])
                self.assertEqual(list(map(len, rpc.batches)), [2, 2, 1, 1])

    def test_interleaved_free_and_named_work(self):
        batches = self.exercise([route("first"), route("one", assignee="a"),
                                 route("second"), route("two", assignee="b")], "abcd")
        self.assertEqual(list(map(len, batches)), [4, 4], batches)

    def test_locked_assignment_does_not_reserve_its_owner(self):
        batches = self.exercise([route("later", ["seed"], assignee="a"),
                                 route("seed", assignee="b"), route("first"), route("second")])
        self.assertEqual(len(batches[0]), 3, batches)

    def test_conflicting_assignments_leave_capacity_for_free_work(self):
        batches = self.exercise([route("one", assignee="a", resource=["shared"]),
                                 route("two", assignee="b", resource=["shared"]),
                                 route("first"), route("second")])
        self.assertEqual(len(batches[0]), 3, batches)
        for batch in batches:
            self.assertFalse({("one", "work"), ("two", "work")} <= batch)
