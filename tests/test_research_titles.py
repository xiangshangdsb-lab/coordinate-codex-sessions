"""Research member modes and structured replies across new and resumed runs."""
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import auto
from auto_run import Run
import dsh_bridge
from peer_rpc import PeerRPC


class ResearchMemberTests(unittest.TestCase):
    def make_plan(self, workspace, peers=None):
        plan = {"goal": "Compare route times", "acceptance": "Cite measurements",
                "routes": [{"id": "train", "question": "Compare rail times",
                            "deliverable": "Rail durations", "acceptance": "Cite timetable"},
                           {"id": "bus", "question": "Compare bus times",
                            "deliverable": "Bus durations", "acceptance": "Cite timetable"}]}
        if peers is not None:
            plan["peers"] = peers
        return auto.normalize(plan, workspace)

    def test_named_members_are_only_named_on_creation(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "dispatch-review"
            workspace.mkdir()
            peers = [{"alias": "a", "title": "Rail schedules", "profile": {"effort": "medium"}},
                     {"alias": "b", "title": "Bus schedules"}]
            plan = self.make_plan(workspace, peers)
            rpc = Mock()
            rpc.start_root.side_effect = [str(uuid4()), str(uuid4())]
            run = Run(plan, tmp, rpc, 30, 2, 1, name_roots=True)
            run.setup()
            roots = run.ensure_peers()
            calls = rpc.start_root.call_args_list
            titles = [entry.kwargs["title"] for entry in calls]
            self.assertIn("Rail schedules", titles[0])
            self.assertIn("Bus schedules", titles[1])
            self.assertEqual(calls[0].kwargs["profile"], {"effort": "medium"})

            rpc.resume_root.side_effect = lambda tid, **kwargs: tid
            resumed = Run(plan, tmp, rpc, 30, 2, 1, name_roots=True)
            resumed.setup()
            self.assertEqual(resumed.ensure_peers(), roots)
            self.assertEqual(rpc.start_root.call_count, 2)
            self.assertEqual(rpc.resume_root.call_count, 2)
            self.assertTrue(all("title" not in call.kwargs for call in rpc.resume_root.call_args_list))

    def test_legacy_peers_gain_distinguishable_default_titles(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "dispatch-review"
            workspace.mkdir()
            plan = self.make_plan(workspace)
            # Simulate an already saved plan from before titles were introduced.
            plan["peers"] = [{"alias": "a"}, {"alias": "b"}]
            rpc = Mock()
            rpc.start_root.side_effect = [str(uuid4()), str(uuid4())]
            run = Run(plan, tmp, rpc, 30, 2, 1, name_roots=True)
            run.setup()
            run.ensure_peers()
            titles = [call.kwargs["title"] for call in rpc.start_root.call_args_list]
            self.assertEqual(len(set(titles)), 2)
            self.assertTrue(all(workspace.name in title for title in titles))
            self.assertIn("Compare rail times", titles[0])
            self.assertIn("Compare bus times", titles[1])
            participants = run.report("working", "Two members ready")["peers"]
            self.assertEqual([member["title"] for member in participants], titles)

    def test_mixed_assignments_do_not_predict_an_unclaimed_route(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan = self.make_plan(Path(tmp))
            plan["routes"][1]["assignee"] = "a"
            run = Run(plan, tmp, Mock(), 30, 2, 1, name_roots=True)
            for title in run.peer_titles.values():
                self.assertIn(plan["goal"], title)
                self.assertNotIn("Compare rail times", title)
                self.assertNotIn("Compare bus times", title)

    def test_v1_rejects_misplaced_or_empty_profile_options_before_rpc(self):
        values = {"model": "gpt-6.3-astra", "effort": "low", "difficulty": "routine",
                  "reasoning_effort": "low", "model_reasoning_effort": "low"}
        cases = [(scope, key) for scope in ("plan", "peer") for key in values]
        for scope, key in cases + [("cli", "model"), ("cli", "effort")]:
            with self.subTest(scope=scope, key=key), tempfile.TemporaryDirectory() as tmp:
                plan = self.make_plan(Path(tmp))
                path = Path(tmp) / "input.json"
                args = ["--plan", str(path), "--runs-root", tmp]
                if scope == "cli":
                    args.extend(["--" + key, ""])
                else:
                    target = plan if scope == "plan" else plan["peers"][1]
                    target[key] = values[key]
                auto.write_json(path, plan)
                with patch("peer_rpc.PeerRPC", side_effect=AssertionError("unexpected RPC")) as rpc:
                    code, result = auto.main(args, team_members=True)
                    self.assertNotEqual(code, 0)
                    self.assertIn(key if scope == "cli" else "profile", result["message"])
                    rpc.assert_not_called()
                if scope != "cli":
                    location = "plan" if scope == "plan" else "plan.peers[1]"
                    self.assertIn(f"{location}.{key}", result["message"])
                    field = "effort" if key.endswith("_effort") else key
                    self.assertIn(f"{location}.profile.{field}", result["message"])

    def test_research_profile_checks_preserve_metadata_and_non_v1_plans(self):
        for team_members in (True, False):
            with self.subTest(team_members=team_members), tempfile.TemporaryDirectory() as tmp:
                plan = self.make_plan(Path(tmp))
                plan["metadata"] = {"model": "legacy"}
                plan["peers"][0]["metadata"] = {"effort": "legacy"}
                if not team_members:
                    plan["model"] = "legacy"
                    plan["peers"][0]["effort"] = "legacy"
                path = Path(tmp) / "input.json"
                auto.write_json(path, plan)
                with patch.object(auto, "execute") as run:
                    run.return_value = {"status": "blocked", "goal": plan["goal"]}
                    auto.main(["--plan", str(path), "--runs-root", tmp], team_members=team_members)
                    run.assert_called_once()

    def test_v1_goal_and_plan_accept_group_and_peer_difficulties(self):
        group = {"difficulty": "important"}
        profiles = [{"difficulty": "routine"}, {"difficulty": "important", "effort": "low"}]
        with tempfile.TemporaryDirectory() as tmp:
            plan = self.make_plan(Path(tmp))
            plan["profile"] = group
            for peer, profile in zip(plan["peers"], profiles):
                peer["profile"] = profile
            path = Path(tmp) / "input.json"
            auto.write_json(path, plan)
            inputs = (["--plan", str(path)],
                      ["--goal", plan["goal"], "--workspace", tmp, "--difficulty", "important",
                       "--peer-profiles", json.dumps(profiles)])
            for args in inputs:
                with self.subTest(mode=args[0]), patch.object(auto, "execute") as run:
                    run.return_value = {"status": "blocked", "goal": plan["goal"]}
                    auto.main([*args, "--runs-root", tmp], team_members=True)
                    request = run.call_args.args[0]
                    self.assertEqual(request["worker_profile"], group)
                    self.assertEqual([peer["profile"] for peer in request.get("plan", request)["peers"]], profiles)
                    self.assertIs(request["v1_profiles"], True)

    def test_native_research_keeps_legacy_modes_and_model_profiles(self):
        class AtTransport(BaseException):
            pass

        def resume_effort(transport, expected_model="gpt-6.2-sol"):
            client = PeerRPC(*transport.call_args.args, codex=sys.executable, **transport.call_args.kwargs)
            client.catalog = {"gpt-6.2-sol": {"medium", "ultra"}, "gpt-6.3-astra": {"ultra"}}

            def resume_request(method, params, **kwargs):
                if method == "config/read":
                    return {"config": {"sandbox_mode": "danger-full-access", "approval_policy": "on-request"}}
                raise AtTransport

            client._request = Mock(side_effect=resume_request)
            with self.assertRaises(AtTransport), patch.dict(os.environ, {"CODEX_THREAD_ID": "",
                                                                       "CODEX_PERMISSION_PROFILE": ""}):
                client.resume_root(str(uuid4()))
            method, params = client._request.call_args.args
            self.assertEqual((method, params["model"]), ("thread/resume", expected_model))
            if client.team_members:
                self.assertEqual(params["permissions"], ":danger-full-access")
                self.assertEqual(params["approvalPolicy"], "on-request")
            else:
                self.assertEqual(params["sandbox"], "read-only")
            return params["config"]["model_reasoning_effort"]

        def codex_cli(*args):
            with patch.object(sys, "argv", [auto.__file__, *args]):
                runpy.run_path(auto.__file__, run_name="__main__")

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            dsh_run = workspace / "dsh-run"
            dsh_run.mkdir()
            with patch("peer_rpc.PeerRPC", side_effect=AtTransport) as rpc:
                with self.assertRaises(AtTransport):
                    codex_cli("--goal", "Compare options", "--difficulty", "routine",
                              "--workspace", tmp, "--runs-root", tmp)
                self.assertIs(rpc.call_args.kwargs.get("team_members", False), True)
                v1_run = next(workspace.glob("*/request.json")).parent
                with self.assertRaises(AtTransport):
                    codex_cli("--resume", str(v1_run))
                self.assertIs(rpc.call_args.kwargs.get("team_members", False), True)
                self.assertEqual(resume_effort(rpc, "gpt-6.3-astra"), "ultra")
                with self.assertRaises(AtTransport):
                    dsh_bridge.start(workspace, dsh_run, {"mode": "research", "goal": "Compare options",
                                                          "profile": {"difficulty": "routine"}})
                self.assertIs(rpc.call_args.kwargs.get("team_members", False), False)
                dsh_research_run = next((dsh_run / "analysis").glob("*/request.json")).parent
                with self.assertRaises(AtTransport):
                    codex_cli("--resume", str(dsh_research_run))
                self.assertIs(rpc.call_args.kwargs.get("team_members", False), False)

                self.assertEqual(resume_effort(rpc), "medium")

                dsh_native = workspace / "dsh-native"
                dsh_native.mkdir()
                with self.assertRaises(AtTransport):
                    dsh_bridge.start(workspace, dsh_native, {"mode": "research", "goal": "Compare options",
                                                           "host_mode": "danger-full-access",
                                                           "profile": {"difficulty": "routine"}})
                self.assertIs(rpc.call_args.kwargs.get("team_members", False), True)
                self.assertEqual(rpc.call_args.kwargs["host_mode"], "danger-full-access")
                self.assertEqual(resume_effort(rpc), "medium")

                legacy_run = workspace / "legacy-run"
                legacy_run.mkdir()
                request_path = legacy_run / "request.json"
                request = auto.load(v1_run / "request.json")
                request.pop("v1_profile_version", None)
                auto.write_json(request_path, request)
                with self.assertRaises(AtTransport):
                    codex_cli("--resume", str(legacy_run))
                self.assertEqual(resume_effort(rpc), "ultra")
                self.assertEqual(auto.load(request_path), request)

                del request["v1_profiles"]
                auto.write_json(request_path, request)
                with self.assertRaises(AtTransport):
                    codex_cli("--resume", str(legacy_run))
                self.assertIs(rpc.call_args.kwargs["team_members"], True)
                self.assertEqual(resume_effort(rpc), "medium")
                self.assertEqual(auto.load(request_path), request)

                del request["team_members"]
                auto.write_json(request_path, request)
                with self.assertRaises(AtTransport):
                    codex_cli("--resume", str(legacy_run))
                self.assertIs(rpc.call_args.kwargs.get("team_members", False), False)
                self.assertEqual(auto.load(request_path), request)


class ResearchStructuredTurnTests(unittest.TestCase):
    def test_fresh_plan_retries_nested_extra_field_and_keeps_128_routes(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            request = {"goal": "Compare options", "cwd": tmp, "route_count": 128,
                       "team_members": True, "v1_profiles": True,
                       "peers": [{"alias": "a", "profile": {"difficulty": "important"}}, {"alias": "b"}]}
            routes = [{"id": f"route-{index}", "question": "Compare one option", "deliverable": "Evidence",
                       "acceptance": "Cite sources", "depends": []} for index in range(128)]
            routes[-1]["depends"] = [route["id"] for route in routes[:-1]]
            valid = {"acceptance": "Cite sources", "routes": routes}
            invalid = {**valid, "routes": [{**routes[0], "assistants": ["helper"]}, *routes[1:]]}
            rpc = Mock()
            rpc.start_root.return_value = "planner"
            rpc.run_turns.side_effect = [{"planner": json.dumps(plan)} for plan in (invalid, valid)]

            result = auto.create_plan(rpc, request, directory, lambda: 30)

            self.assertEqual([route["id"] for route in result["routes"]], [route["id"] for route in routes])
            self.assertEqual(result["routes"][-1]["depends"], routes[-1]["depends"])
            self.assertEqual(result["peers"], request["peers"])
            self.assertEqual(rpc.run_turns.call_count, 2)
            rpc.find_turn.assert_not_called()

    def test_summary_repairs_recovered_output_missing_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            plan = {"goal": "Compare options", "acceptance": "Cite sources", "peers": [{"alias": "a"}]}
            run = {"peers": [{"alias": "a", "thread_id": "lead"}],
                   "routes": [{"id": "route-a", "result": "Adopt", "evidence": [], "review": "Accepted"}]}
            valid = {"conclusion": "Adopt", "basis": [{"route": "route-a", "finding": "Grounded"}],
                     "limits": ["Evidence is partial"]}
            invalid = {key: value for key, value in valid.items() if key != "limits"}
            rpc = Mock(roots={"lead"})
            rpc.find_turn.side_effect = [{"status": "completed", "output": json.dumps(invalid)}, None]
            rpc.run_turns.return_value = {"lead": json.dumps(valid)}

            result = auto.synthesize(rpc, plan, run, directory, lambda: 30)

            self.assertEqual(result, valid)
            rpc.run_turns.assert_called_once()
            self.assertTrue(rpc.run_turns.call_args.args[0]["lead"].startswith(
                f"coordination-summary-{directory.name}-2\n"))
            rpc.resume_root.assert_not_called()

    def test_status_and_completed_legacy_resume_use_saved_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            request = {"format": 1, "cwd": tmp, "goal": "Compare options", "route_count": None,
                       "peers": [{"alias": "a"}, {"alias": "b"}], "worker_profile": {}}
            auto.write_json(directory / "request.json", request)
            auto.write_json(directory / "progress.json", {"status": "error"})
            saved = {"goal": "Compare options", "status": "completed",
                     "synthesis": {"conclusion": "Adopt", "basis": []}}
            auto.write_json(directory / "result.json", saved)

            with patch("peer_rpc.PeerRPC") as transport:
                status_code, status = auto.main(["--status", tmp])
                self.assertEqual((status_code, status["status"]), (0, "error"))
                self.assertFalse((directory / "report.md").exists())
                self.assertFalse((directory / "launcher.lock").exists())
                resume_code, resume = auto.main(["--resume", tmp])
                transport.assert_not_called()

            self.assertEqual((resume_code, resume["status"], resume["historical"]), (0, "completed", True))
            report = (directory / "report.md").read_text(encoding="utf-8")
            self.assertIn("Adopt", report)
            self.assertIn("历史汇总中的限制信息缺失或格式无效。", report)
            self.assertEqual(auto.load(directory / "request.json"), request)
            self.assertEqual(auto.load(directory / "result.json"), saved)


if __name__ == "__main__":
    unittest.main()
