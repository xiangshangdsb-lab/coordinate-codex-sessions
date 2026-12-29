"""V1 research teams can grow past both former roster and route limits."""
from contextlib import redirect_stderr
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from test_dispatch_persistence import Peer
from test_research_reliability import review, route, work
import auto
import auto_run
import board


class BatchPeer(Peer):
    def __init__(self, directory):
        super().__init__(directory)
        self.batches = []

    def run_turns(self, prompts, **options):
        self.batches.append(set(prompts))
        return super().run_turns(prompts, **options)


class ResearchTeams(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name).resolve()

    def test_goal_keeps_all_aliases_and_profiles_past_the_alphabet(self):
        profiles = [{} for _ in range(130)]
        profiles[-1] = {"effort": "low"}
        args = ["--goal", "Compare", "--workspace", str(self.path), "--runs-root", str(self.path),
                "--peers", "130", "--routes", "131", "--peer-profiles", json.dumps(profiles)]
        with patch.object(auto, "execute", return_value={"goal": "Compare", "status": "blocked"}) as run, \
                redirect_stderr(io.StringIO()):
            auto.main(args, team_members=True)
        request = run.call_args.args[0]
        self.assertEqual(request["route_count"], 131)
        roster = request["peers"]
        self.assertEqual([p["alias"] for p in roster[:8]], list("abcdefgh"))
        self.assertEqual(len({p["alias"] for p in roster}), 130)
        self.assertEqual([p["profile"] for p in roster], profiles)
        plan = auto.normalize(dict(goal="Compare", acceptance="Verify", peers=roster,
                                   routes=[route(f"r{i}") for i in range(131)]), self.path)
        self.assertEqual(len(plan["routes"]), 131)
        self.assertEqual(plan["peers"], roster)

    def test_full_teams_review_in_one_parallel_batch_and_resume_without_sends(self):
        for count in (3, 4, 5, 11):
            with self.subTest(peers=count):
                directory = self.path / str(count)
                host = BatchPeer(directory)
                routes = [route(f"r{i}") for i in range(count)]
                if count == 4:
                    # Shuffled ownership can strand the last author on an even team.
                    for task, owner in zip(routes, ("a0", "a2", "a1", "a3")):
                        task["assignee"] = owner
                plan = auto.normalize(dict(goal="Compare", acceptance="Verify",
                                           peers=[{"alias": f"a{i}"} for i in range(count)],
                                           routes=routes), self.path)
                result = auto_run.run(plan, directory, host)
                self.assertEqual(result["status"], "completed", result["message"])
                self.assertEqual(len(host.roots), count)
                self.assertEqual([len(batch) for batch in host.batches], [count, count])
                self.assertEqual(host.batches[0], host.batches[1])
                self.assertTrue(all(r["owner"] != r["reviewer"] for r in result["routes"]))
                replay = BatchPeer(directory)
                saved = auto_run.run(plan, directory, replay)
                self.assertEqual(saved["routes"], result["routes"])
                self.assertEqual(replay.batches, [])
                self.assertFalse(replay.roots)

    def test_large_fanin_requires_exact_sources_and_keeps_other_array_bounds(self):
        names = [f"source{i}" for i in range(130)]
        plan = auto.normalize(dict(goal="Compare", acceptance="Verify",
                                   routes=[*(route(k) for k in names), route("target", names)]), self.path)
        runner = auto_run.Run(plan, self.path, BatchPeer(self.path), 30, 2, 0)
        context = {"cross_route_context": [{"from_route": k} for k in names]}
        for stage, reply, field in (("work", work(context), "evidence"), ("review", review(context), "checks")):
            with self.subTest(stage=stage):
                receipt = dict(task_id="target", inputs=json.dumps(dict.fromkeys(names, 1)), stage=stage)
                self.assertEqual(runner.decode_output(receipt, json.dumps(reply)), reply)
                too_many = dict(reply, **{field: reply[field] * 21})
                with self.assertRaisesRegex(ValueError, "at most 20"):
                    runner.decode_output(receipt, json.dumps(too_many))
                reply["inputs_used"][-1] = reply["inputs_used"][0]
                with self.assertRaisesRegex(ValueError, "exactly"):
                    runner.decode_output(receipt, json.dumps(reply))

    def test_goal_plans_for_the_requested_team_and_summarizes_on_the_existing_lead(self):
        routes = [route(f"r{i}") for i in range(11)]

        class Planner(BatchPeer):
            profiles = {}

            def run_turns(self, prompts, **options):
                schema = options["output_schema"]
                if schema == auto.PLAN_SCHEMA:
                    self.planner, self.planning_prompt = next(iter(prompts.items()))
                    answer = {"acceptance": "Verify", "routes": routes}
                elif schema == auto.SUMMARY_SCHEMA:
                    self.lead = next(iter(prompts))
                    answer = {"conclusion": "Done", "limits": [],
                              "basis": [{"route": r["id"], "finding": "OK"} for r in routes]}
                else:
                    return super().run_turns(prompts, **options)
                root = next(iter(prompts))
                self.dispatch_event(root, "sending", None)
                self.dispatch_event(root, "started", "stage")
                self.dispatch_event(root, "verified", json.dumps(answer))
                return {root: json.dumps(answer)}

        host = Planner(self.path)
        args = ["--goal", "Compare", "--workspace", str(self.path), "--runs-root", str(self.path),
                "--peers", "11"]
        with patch("peer_rpc.PeerRPC") as transport, redirect_stderr(io.StringIO()):
            transport.return_value.__enter__.return_value = host
            code, result = auto.main(args, team_members=True)
            self.assertEqual(code, 0, result)
            replay_code, replay = auto.main(["--resume", result["run_dir"]], team_members=True)
            self.assertEqual(replay_code, 0, replay)
            self.assertTrue(replay["historical"])
            transport.assert_called_once()
        self.assertEqual([len(batch) for batch in host.batches], [11, 11])
        self.assertEqual(len(host.roots), 12)
        self.assertNotIn(host.planner, host.batches[0])
        self.assertEqual(host.lead, next(p["thread_id"] for p in result["peers"] if p["alias"] == "a"))
        self.assertIn("11 peers", host.planning_prompt)
        self.assertNotIn("2 to 5", host.planning_prompt)

    @unittest.skipUnless(hasattr(sqlite3.Connection, "setlimit"), "Needs SQLite runtime limit controls")
    def test_review_verification_spans_sqlite_parameter_windows(self):
        connect = board.connect

        def restricted(*args, **kwargs):
            conn = connect(*args, **kwargs)
            conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 16)
            return conn

        plan = auto.normalize(dict(goal="Inspect", acceptance="Verify",
                                   peers=[{"alias": f"a{i}"} for i in range(17)],
                                   routes=[route(f"r{i}") for i in range(17)]), self.path)
        with patch.object(board, "connect", restricted):
            result = auto_run.run(plan, self.path, BatchPeer(self.path))
        self.assertEqual(result["status"], "completed", result["message"])
        self.assertEqual(len(result["routes"]), 17)

    def test_default_pair_lower_bounds_and_legacy_caps_stay_in_force(self):
        args = ["--goal", "Compare", "--workspace", str(self.path), "--runs-root", str(self.path)]
        with patch.object(auto, "execute", return_value={"goal": "Compare", "status": "blocked"}) as run, \
                redirect_stderr(io.StringIO()):
            auto.main(args, team_members=True)
            self.assertEqual(run.call_args.args[0]["peers"], [{"alias": "a"}, {"alias": "b"}])
            for v1, flag, value in ((True, "--peers", "1"), (True, "--routes", "0"),
                                    (False, "--peers", "9"), (False, "--routes", "129")):
                with self.subTest(v1=v1, flag=flag), self.assertRaises(SystemExit):
                    auto.main([*args, flag, value], team_members=v1)
            run.assert_called_once()

    def test_saved_review_assignments_are_reused_after_interruption(self):
        plan = auto.normalize(dict(goal="Inspect", acceptance="Verify",
                                   peers=[{"alias": f"a{i}"} for i in range(11)],
                                   routes=[route(f"r{i}") for i in range(11)]), self.path)
        host = BatchPeer(self.path)
        runner = auto_run.Run(plan, self.path, host, 30, 2, 0)
        runner.setup()
        roots = runner.ensure_peers()
        runner.seed_tasks()
        runner.dispatch(runner.schedule(), roots)
        pending = runner.schedule()
        assignments = {job["task_id"]: job["actor"] for job in pending}
        self.assertEqual(len(assignments), 11)
        fresh = BatchPeer(self.path)
        with patch.object(fresh, "start_root", side_effect=AssertionError("replaced a saved peer")):
            result = auto_run.run(plan, self.path, fresh)
        self.assertEqual(result["status"], "completed", result["message"])
        self.assertEqual(fresh.batches, [host.roots])
        self.assertEqual({r["id"]: r["reviewer"] for r in result["routes"]}, assignments)
