"""Model policy and transport checks shared by both editions."""
from io import StringIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from auto import normalize
from develop import main as development_main, parse_plan as development_plan
from dsh_work import parse_plan
from peer_rpc import PeerRPC, PeerRPCError
from worker_models import resolve


class WorkerModels(unittest.TestCase):
    def test_default_and_user_override_of_one_field(self):
        default = resolve({})
        self.assertEqual((default["model"], default["effort"]), ("gpt-6.2-sol", "ultra"))
        mixed = resolve({"model": "custom"}, {"difficulty": "routine"})
        self.assertEqual((mixed["model"], mixed["effort"]), ("custom", "medium"))
        self.assertEqual(mixed["model_source"], "specified")
        self.assertEqual(mixed["effort_source"], "difficulty")

    def test_per_worker_and_group_settings_survive_both_plans(self):
        group = {"model": "gpt-6.2-sol", "effort": "high"}
        local = {"difficulty": "complex", "model": "gpt-6.2-astra"}
        plan = parse_plan({"goal": "fix", "profile": group,
                           "tasks": [{"id": "a", "goal": "a", "files": ["a.py"], "profile": local},
                                     {"id": "b", "goal": "b", "files": ["b.py"]}]})
        self.assertEqual(plan["profile"], group)
        self.assertEqual(plan["tasks"][0]["profile"], local)
        self.assertEqual(resolve(group, local)["effort"], "high")
        research = normalize({"goal": "study", "acceptance": "evidence",
                              "peers": [{"alias": "a", "profile": local}, {"alias": "b"}],
                              "routes": [{"id": "r", "question": "what", "deliverable": "facts",
                                          "acceptance": "reference"}]}, Path.cwd())
        self.assertEqual(research["peers"][0]["profile"], local)

    def test_important_development_profile_is_v1_only(self):
        important = {"difficulty": "important"}
        data = {"goal": "fix", "profile": important,
                "tasks": [{"id": "a", "goal": "a", "files": ["a.py"], "profile": important},
                          {"id": "b", "goal": "b", "files": ["b.py"]}]}
        plan = development_plan(data)
        self.assertEqual(plan["profile"], important)
        self.assertEqual(plan["tasks"][0]["profile"], important)
        with self.assertRaisesRegex(ValueError, "difficulty"):
            parse_plan(data)

    def test_v1_cli_rejects_misplaced_or_empty_profile_options_before_rpc(self):
        values = {"model": "gpt-6.3-astra", "effort": "low",
                  "difficulty": "routine", "reasoning_effort": "low"}
        cases = [(scope, key) for scope in ("plan", "task") for key in values]
        for scope, key in cases + [("cli", "model"), ("cli", "effort")]:
            with self.subTest(scope=scope, key=key), TemporaryDirectory() as tmp:
                root = Path(tmp) / "src"
                root.mkdir()
                plan = {"goal": "fix", "tasks": [
                    {"id": name, "goal": name, "files": [name + ".py"]} for name in ("a", "b")
                ]}
                args = ["--workspace", str(root), "--run-dir", str(Path(tmp) / "run"), "--plan", "-"]
                if scope == "cli":
                    args.extend(["--" + key, ""])
                else:
                    target = plan if scope == "plan" else plan["tasks"][0]
                    target[key] = values[key]
                with patch("sys.stdin", StringIO(json.dumps(plan))), patch("sys.stdout", StringIO()) as out, \
                        patch("develop.PeerRPC", side_effect=AssertionError("unexpected RPC")) as rpc:
                    self.assertNotEqual(development_main(args), 0)
                rpc.assert_not_called()
                receipt = json.loads(out.getvalue())
                self.assertEqual(receipt["status"], "failed")
                self.assertIn(key if scope == "cli" else "profile", receipt["error"].lower())

    def test_reject_unavailable_profile_before_opening_thread(self):
        rpc = PeerRPC.__new__(PeerRPC)
        rpc.worker_profile, rpc.catalog = {}, {"gpt-6.2-sol": {"medium"}}
        rpc._request = Mock()
        with self.assertRaisesRegex(ValueError, "ultra"):
            rpc.start_root()
        with self.assertRaisesRegex(ValueError, "not advertise"):
            rpc.start_root({"model": "missing"})
        rpc._request.assert_not_called()

    def test_verify_actual_model_and_effort_on_start(self):
        rpc = PeerRPC(Path.cwd(), codex=sys.executable, worker_profile={})
        rpc.catalog = {"gpt-6.2-sol": {"ultra"}}
        ident = "00000000-0000-4000-8000-000000000011"
        result = {"thread": {"id": ident, "sessionId": ident, "ephemeral": False},
                  "sandbox": {"type": "readOnly"}, "approvalPolicy": "never",
                  "model": "gpt-6.2-sol", "reasoningEffort": "medium"}
        rpc._request = Mock(return_value=result)
        with self.assertRaisesRegex(PeerRPCError, "requested"):
            rpc.start_root()
        params = rpc._request.call_args.args[1]
        self.assertEqual(params["config"]["model_reasoning_effort"], "ultra")
        self.assertEqual(params["model"], "gpt-6.2-sol")
        self.assertEqual(params["multiAgentMode"], "explicitRequestOnly")
        self.assertIn("without spawning agents", params["developerInstructions"])
        flags = set(zip(rpc._cli_options, rpc._cli_options[1:]))
        self.assertIn(("--disable", "multi_agent"), flags)
        self.assertIn(("--disable", "multi_agent_v2"), flags)
        result["reasoningEffort"] = "ultra"
        self.assertEqual(rpc.start_root(), ident)
        self.assertEqual(rpc.profiles[ident]["effort"], "ultra")
        self.assertEqual([entry.args[0] for entry in rpc._request.call_args_list],
                         ["thread/start", "thread/start"])


class TeamMemberTransport(unittest.TestCase):
    ident = "00000000-0000-4000-8000-000000000012"
    title = "Demo · Transport"

    def setUp(self):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = patch.dict("os.environ", {"CODEX_HOME": home.name})
        env.start()
        self.addCleanup(env.stop)
        self.rpc = PeerRPC(Path.cwd(), codex=sys.executable, team_members=True)
        self.root = {"thread": {"id": self.ident, "sessionId": self.ident, "ephemeral": False},
                     "sandbox": {"type": "readOnly", "networkAccess": False},
                     "approvalPolicy": "never"}

    def test_v1_model_and_effort_reach_thread_and_turn(self):
        astra = "gpt-6.3-astra"
        cases = [
            ({}, None, astra, "ultra"),
            ({"difficulty": "important"}, {"difficulty": "routine"}, astra, "ultra"),
            ({"difficulty": "important"}, {"difficulty": "standard"}, astra, "ultra"),
            ({"difficulty": "routine"}, {"difficulty": "important"}, astra, "ultra"),
            ({"difficulty": "complex"}, None, astra, "ultra"),
            ({"model": "custom"}, {"difficulty": "important"}, "custom", "ultra"),
            ({"effort": "low"}, {"difficulty": "important"}, astra, "low"),
            ({"model": "group", "effort": "high"}, {"model": "local"}, "local", "high"),
        ]
        for group, worker, model, effort in cases:
            with self.subTest(group=group, worker=worker):
                rpc = PeerRPC(Path.cwd(), codex=sys.executable, team_members=True, worker_profile=group)
                rpc.catalog = {model: {effort}}
                rpc._send = Mock()
                rpc.messages.put({"id": 1, "result": {**self.root, "model": model, "reasoningEffort": effort}})
                rpc.messages.put({"id": 2, "result": {"turn": {"id": "work"}}})
                rpc.messages.put({"method": "turn/completed", "params": {"threadId": self.ident, "turn": {
                    "id": "work", "status": "completed", "items": [{"type": "agentMessage", "text": "done"}],
                }}})
                root = rpc.start_root(profile=worker)
                self.assertEqual(rpc.run_turns({root: "Inspect"}), {root: "done"})
                start, turn = [entry.args[0] for entry in rpc._send.call_args_list]
                self.assertEqual((start["method"], turn["method"]), ("thread/start", "turn/start"))
                self.assertEqual((start["params"]["model"], start["params"]["config"]["model_reasoning_effort"]),
                                 (model, effort))
                self.assertEqual((turn["params"]["model"], turn["params"]["effort"]), (model, effort))

    def test_unavailable_important_preset_stops_before_thread_creation(self):
        self.rpc.catalog = {"gpt-6.2-sol": {"ultra"}, "gpt-6.3-astra": {"high"}}
        self.rpc._request = Mock()
        with self.assertRaisesRegex(ValueError, "ultra"):
            self.rpc.start_root(profile={"difficulty": "important"})
        self.rpc._request.assert_not_called()

    def test_missing_v1_default_does_not_fall_back_to_old_models(self):
        self.rpc.worker_profile = {}
        self.rpc.catalog = {"gpt-6.2-astra": {"ultra"}, "gpt-6.2-sol": {"ultra"}}
        self.rpc._request = Mock()
        with self.assertRaisesRegex(ValueError, "not advertise"):
            self.rpc.start_root()
        self.rpc._request.assert_not_called()

    def test_team_root_sets_protocol_name_and_resume_preserves_it(self):
        rpc = self.rpc
        rpc._request = Mock(side_effect=[self.root, {}, self.root])
        self.assertEqual(rpc.start_root(title=self.title), self.ident)
        self.assertEqual(rpc.resume_root(self.ident), self.ident)

        start, name, resume = rpc._request.call_args_list
        self.assertEqual(start.args[0], "thread/start")
        self.assertEqual(start.args[1]["multiAgentMode"], "proactive")
        self.assertEqual(name.args, ("thread/name/set", {"threadId": self.ident, "name": self.title}))
        self.assertEqual(resume.args[0], "thread/resume")
        self.assertEqual(resume.args[1]["threadId"], self.ident)

        for request in (start, resume):
            with self.subTest(method=request.args[0]):
                params = request.args[1]
                self.assertNotIn("approvalPolicy", params)
                self.assertNotIn("sandbox", params)
        self.assertEqual(resume.args[1]["developerInstructions"], start.args[1]["developerInstructions"])

        flags = set(zip(rpc._cli_options, rpc._cli_options[1:]))
        self.assertTrue({
            ("--enable", "multi_agent"),
            ("--enable", "multi_agent_v2"),
        }.issubset(flags))
        config_keys = {value.partition("=")[0].strip() for flag, value in flags if flag == "-c"}
        self.assertNotIn("agents.max_depth", config_keys)
        self.assertNotIn("agents.max_threads", config_keys)

    def test_native_delegation_receives_separate_group_and_worker_choices_on_start_and_resume(self):
        sol, astra = "gpt-6.2-sol", "gpt-6.2-astra"
        cases = [
            ({"model": astra, "effort": "high"}, {"model": sol}, sol, "high"),
            ({"model": astra}, {"effort": "medium"}, astra, "medium"),
        ]
        for group, worker, model, effort in cases:
            with self.subTest(group=group, worker=worker):
                rpc = PeerRPC(Path.cwd(), codex=sys.executable, team_members=True, worker_profile=group)
                rpc.catalog = {model: {effort}}
                rpc._request = Mock(return_value={**self.root, "model": model, "reasoningEffort": effort})
                override = {**worker, "difficulty": "routine"}
                root = rpc.start_root(profile=override)
                rpc.resume_root(root, profile=override)
                self.assertEqual([call.args[0] for call in rpc._request.call_args_list],
                                 ["thread/start", "thread/resume"])
                for call in rpc._request.call_args_list:
                    params = call.args[1]
                    self.assertEqual((params["model"], params["config"]["model_reasoning_effort"]), (model, effort))
                    lines = params["developerInstructions"].splitlines()
                    for label, expected in (("Explicit group choices", group), ("Overrides for this worker", worker)):
                        prefix = label + " = "
                        values = [json.loads(line[len(prefix):]) for line in lines if line.startswith(prefix)]
                        self.assertEqual(values, [expected])

    def test_team_turn_retries_name_after_rollout_creation(self):
        rpc = self.rpc
        rpc._send = Mock()
        child = "00000000-0000-4000-8000-000000000013"
        missing = {"code": -32600, "message": "no rollout found"}
        for message in [
            {"id": 1, "result": self.root},
            {"id": 2, "error": missing},
            {"id": 3, "result": {"turn": {"id": "first"}}},
            {"id": 4, "error": missing},
            {"method": "turn/completed", "params": {
                "threadId": child, "turn": {"id": "child", "status": "completed", "items": []},
            }},
            {"method": "turn/completed", "params": {
                "threadId": self.ident,
                "turn": {"id": "first", "status": "completed", "items": [
                    {"type": "agentMessage", "phase": "final_answer", "text": "reviewed"},
                ]},
            }},
            {"id": 5, "result": {}},
        ]:
            rpc.messages.put(message)

        self.assertEqual(rpc.start_root(title=self.title), self.ident)
        self.assertEqual(rpc.run_turns({self.ident: "Inspect transport"}), {self.ident: "reviewed"})
        requests = [entry.args[0] for entry in rpc._send.call_args_list]
        self.assertEqual([request["method"] for request in requests], [
            "thread/start", "thread/name/set", "turn/start", "thread/name/set", "thread/name/set",
        ])
        names = [request["params"] for request in requests if request["method"] == "thread/name/set"]
        self.assertEqual(names, [{"threadId": self.ident, "name": self.title}] * 3)
        turn_params = requests[2]["params"]
        self.assertEqual(turn_params["multiAgentMode"], "proactive")
        self.assertNotIn("approvalPolicy", turn_params)
        self.assertNotIn("sandboxPolicy", turn_params)
        self.assertFalse(rpc.finished_turns)
        self.assertFalse(rpc._pending_titles)
        self.assertFalse(rpc._pending_title_path(self.ident).exists())

    def test_reconnect_recovers_title_for_completed_turn_without_renaming_manual_title(self):
        for current_name in (None, "", "Manually named"):
            with self.subTest(current_name=current_name):
                rpc = PeerRPC(Path.cwd(), codex=sys.executable, team_members=True)
                rpc.process = Mock()
                rpc._send = Mock()
                missing = {"code": -32600, "message": "no rollout found"}
                for message in [
                    {"id": 1, "result": self.root},
                    {"id": 2, "error": missing},
                    {"id": 3, "result": {"turn": {"id": "first"}}},
                    {"id": 4, "error": missing},
                    {"method": "turn/completed", "params": {
                        "threadId": self.ident,
                        "turn": {"id": "first", "status": "completed", "items": []},
                    }},
                    {"id": 5, "error": missing},
                ]:
                    rpc.messages.put(message)
                self.assertEqual(rpc.start_root(title=self.title), self.ident)
                with self.assertRaisesRegex(PeerRPCError, "produced no final answer"):
                    rpc.run_turns({self.ident: "Inspect transport"})
                self.assertIsNotNone(rpc.process)
                rpc.close()
                pending = rpc._pending_title_path(self.ident)
                self.assertTrue(pending.is_file())

                resumed = PeerRPC(Path.cwd(), codex=sys.executable, team_members=True)
                current_thread = {**self.root["thread"], "name": current_name}
                if not current_name:
                    if current_name == "":
                        current_thread.pop("name")
                    # The optional name can be omitted in either response.
                    resumed._request = Mock(side_effect=[self.root, {"thread": current_thread}, {}])
                    expected = ["thread/resume", "thread/read", "thread/name/set"]
                else:
                    resumed._request = Mock(return_value={**self.root, "thread": current_thread})
                    expected = ["thread/resume"]
                self.assertEqual(resumed.resume_root(self.ident), self.ident)
                self.assertEqual([entry.args[0] for entry in resumed._request.call_args_list], expected)
                if not current_name:
                    self.assertEqual(resumed._request.call_args.args,
                                     ("thread/name/set", {"threadId": self.ident, "name": self.title}))
                self.assertFalse(pending.exists())


if __name__ == "__main__":
    unittest.main()
