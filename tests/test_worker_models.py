"""Model policy and transport checks shared by both editions."""
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from auto import normalize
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
        rpc = PeerRPC.__new__(PeerRPC)
        rpc.cwd, rpc.worker_profile, rpc.model = Path.cwd(), {}, None
        rpc.roots, rpc.profiles, rpc.catalog = set(), {}, {"gpt-6.2-sol": {"ultra"}}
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
        result["reasoningEffort"] = "ultra"
        self.assertEqual(rpc.start_root(), ident)
        self.assertEqual(rpc.profiles[ident]["effort"], "ultra")


if __name__ == "__main__":
    unittest.main()
