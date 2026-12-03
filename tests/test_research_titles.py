"""Research member titles and caller permissions across new and resumed boards."""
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

    def test_only_codex_research_enables_member_helpers(self):
        class AtTransport(BaseException):
            pass

        def codex_cli(*args):
            with patch.object(sys, "argv", [auto.__file__, *args]):
                runpy.run_path(auto.__file__, run_name="__main__")

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            dsh_run = workspace / "dsh-run"
            dsh_run.mkdir()
            with patch("peer_rpc.PeerRPC", side_effect=AtTransport) as rpc:
                with self.assertRaises(AtTransport):
                    codex_cli("--goal", "Compare options", "--workspace", tmp, "--runs-root", tmp)
                self.assertIs(rpc.call_args.kwargs.get("team_members", False), True)
                v1_run = next(workspace.glob("*/request.json")).parent
                with self.assertRaises(AtTransport):
                    codex_cli("--resume", str(v1_run))
                self.assertIs(rpc.call_args.kwargs.get("team_members", False), True)
                with self.assertRaises(AtTransport):
                    dsh_bridge.start(workspace, dsh_run, {"mode": "research", "goal": "Compare options"})
                self.assertIs(rpc.call_args.kwargs.get("team_members", False), False)
                dsh_research_run = next((dsh_run / "analysis").glob("*/request.json")).parent
                with self.assertRaises(AtTransport):
                    codex_cli("--resume", str(dsh_research_run))
                self.assertIs(rpc.call_args.kwargs.get("team_members", False), False)


if __name__ == "__main__":
    unittest.main()
