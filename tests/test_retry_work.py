"""Idempotent planner and summary recovery after a history gap across connections."""
import io
import json
from contextlib import redirect_stderr
from itertools import product
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import auto
from peer_rpc import NoRolloutError, PeerRPCError
from test_research_reliability import Host, review, route, work

ROOT = "88888888-8888-4888-8888-888888888888"
LIVE = {"status": "inProgress", "live": True}
STOPPED = {"status": "inProgress", "live": False}
ANSWER = {"conclusion": "Original", "basis": [{"route": "only", "finding": "Checked"}], "limits": []}
PLANNED = {"acceptance": "Check full evidence", "routes": [route("only")]}


def completed(answer):
    return {"status": "completed", "output": json.dumps(answer)}


class RetryWork(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.path = Path(home.name).resolve()
        self.goal = "Keep each constraint 证据\n" * 1024 + "TAIL"
        self.plan = {"goal": self.goal, "acceptance": "Check", "peers": [{"alias": "a"}, {"alias": "b"}]}
        self.request = {**self.plan, "cwd": str(self.path), "route_count": 1}
        self.result = {"peers": [{"alias": "a", "thread_id": ROOT}], "routes": [
            {"id": "only", "result": "Findings", "evidence": "evidence\n" * 4096 + "LAST",
             "review": {"verdict": "accept"}, "submission": {"disposition": "adopt"}}]}
        self.wait = self.enterContext(patch("auto.time.sleep"))

    @staticmethod
    def host(*pages):
        rpc = Mock(roots={ROOT})
        rpc.resume_root.return_value = ROOT
        rpc.find_turn.side_effect = pages
        rpc.run_turns.side_effect = AssertionError("Duplicate dispatch")
        return rpc

    def start(self, rpc, path, planner=False, **options):
        if planner:
            return auto.create_plan(rpc, self.request, path, lambda: 5)
        return auto.synthesize(rpc, self.plan, self.result, path, lambda: 5, **options)

    def observe(self, path, *, planner=False, correction=False):
        if planner:
            auto.write_json(path / "planner.json", {"thread": ROOT})
        pages = ([STOPPED] if correction else []) + [LIVE, TimeoutError("Budget exhausted")]
        rpc = self.host(*pages)
        with self.assertRaisesRegex(TimeoutError, "Budget exhausted"):
            self.start(rpc, path, planner)
        rpc.run_turns.assert_not_called()
        return rpc.find_turn.call_args.args[1]

    def test_cold_gap_waits_for_the_original_marker_even_during_correction(self):
        for planner in (False, True):
            for correction in (False, True):
                with self.subTest(planner=planner, correction=correction):
                    path = self.path / f"{planner}-{correction}"
                    path.mkdir()
                    label = self.observe(path, planner=planner, correction=correction)
                    rpc = self.host(None, completed(PLANNED if planner else ANSWER))
                    result = self.start(rpc, path, planner)
                    self.assertEqual([c.args[1] for c in rpc.find_turn.call_args_list], [label, label])
                    self.assertEqual(result if not planner else result["goal"], ANSWER if not planner else self.goal)
                    rpc.run_turns.assert_not_called()
                    rpc.start_root.assert_not_called()

    def test_repeated_gaps_cannot_renew_the_dispatch_or_extend_the_deadline(self):
        label = self.observe(self.path)
        for _ in range(2):
            rpc = self.host(None, None)
            remaining = Mock(side_effect=[1, 0.5, TimeoutError("Budget exhausted")])
            with self.assertRaisesRegex(TimeoutError, "Budget exhausted"):
                auto.synthesize(rpc, self.plan, self.result, self.path, remaining, first_summary=True)
            rpc.find_turn.assert_called_once_with(ROOT, label, timeout=1)
            self.wait.assert_called_with(0.5)
            rpc.run_turns.assert_not_called()

    def test_terminal_history_still_blocks_relaunch(self):
        self.observe(self.path)
        for status in ("failed", "interrupted"):
            with self.subTest(status=status):
                rpc = self.host(None, {"status": status, "error": "Terminal"})
                with self.assertRaises(PeerRPCError) as raised:
                    self.start(rpc, self.path)
                self.assertIn(status, raised.exception.failed_turns[ROOT])
                rpc.run_turns.assert_not_called()

    def test_confirmed_stop_allows_only_correction_with_full_context(self):
        label = self.observe(self.path)
        rpc = self.host(None, STOPPED, None)
        rpc.run_turns.side_effect = None
        rpc.run_turns.return_value = {ROOT: json.dumps(ANSWER)}
        self.assertEqual(self.start(rpc, self.path), ANSWER)
        rpc.run_turns.assert_called_once()
        prompt = rpc.run_turns.call_args.args[0][ROOT]
        self.assertEqual(prompt.splitlines()[0], label[:-1] + "2")
        data, _ = json.JSONDecoder().raw_decode("{" + prompt.split("\n{", 1)[1])
        self.assertEqual(data["goal"], self.goal)
        self.assertEqual(data["reviewed"][0]["evidence"], self.result["routes"][0]["evidence"])

    def test_only_a_newly_observed_marker_adds_a_write(self):
        with patch.object(auto, "write_json", wraps=auto.write_json) as writes:
            first = self.observe(self.path)
            self.assertEqual(writes.call_count, 1)
            rpc = self.host(LIVE, None, STOPPED, LIVE, LIVE, TimeoutError("Budget exhausted"))
            with self.assertRaisesRegex(TimeoutError, "Budget exhausted"):
                self.start(rpc, self.path)
            rpc.run_turns.assert_not_called()
            self.assertEqual(writes.call_count, 2)
            recovered = self.host(None, LIVE, completed(ANSWER))
            self.assertEqual(self.start(recovered, self.path), ANSWER)
            self.assertEqual({c.args[1] for c in recovered.find_turn.call_args_list}, {first[:-1] + "2"})
            self.assertEqual(writes.call_count, 2)
            recovered.run_turns.assert_not_called()

    def interrupt_correction(self, path, source, planner=False):
        if source == "stopped":
            self.observe(path, planner=planner)
        elif planner:
            auto.write_json(path / "planner.json", {"thread": ROOT})
        initial = {"stopped": STOPPED, "history": completed({}), "fresh": None}
        retry = self.host(initial[source], None)
        replies = [{ROOT: "{}"}] if source == "fresh" else []
        retry.run_turns.side_effect = [*replies, PeerRPCError("No response after correction")]
        with self.assertRaisesRegex(PeerRPCError, "No response"):
            self.start(retry, path, planner)
        first = retry.find_turn.call_args_list[0].args[1]
        second = first[:-1] + "2"
        self.assertEqual(retry.run_turns.call_args.args[0][ROOT].splitlines()[0], second)
        return first, second

    def test_missing_first_marker_cannot_hide_a_delivered_correction(self):
        for stage, source in product(("planner", "summary", "retry"), ("stopped", "history", "fresh")):
            with self.subTest(stage=stage, source=source):
                path = self.path / (stage + source)
                path.mkdir()
                planner = stage == "planner"
                self.result["synthesis_retry"] = stage == "retry"
                first, second = self.interrupt_correction(path, source, planner)

                recovered = self.host()
                answers = {first: None, second: completed(PLANNED if planner else ANSWER)}
                recovered.find_turn.side_effect = lambda root, marker, **kwargs: answers[marker]
                remaining = Mock(side_effect=[5, 4, 3, 2, 1, TimeoutError("Budget exhausted")])
                if planner:
                    plan = auto.create_plan(recovered, self.request, path, remaining)
                    self.assertEqual(plan["goal"], self.goal)
                else:
                    self.assertEqual(auto.synthesize(recovered, self.plan, self.result, path, remaining), ANSWER)
                recovered.run_turns.assert_not_called()

    def test_uncertain_correction_checks_both_markers_with_one_deadline_and_honors_failure(self):
        markers = self.interrupt_correction(self.path, "fresh")
        rpc = self.host(None, None)
        remaining = Mock(side_effect=[1, 0.5, 0.25, TimeoutError("Budget exhausted")])
        with self.assertRaisesRegex(TimeoutError, "Budget exhausted"):
            auto.synthesize(rpc, self.plan, self.result, self.path, remaining, first_summary=True)
        self.assertEqual(tuple(c.args[1] for c in rpc.find_turn.call_args_list), markers)
        rpc.run_turns.assert_not_called()

        for status in ("failed", "interrupted"):
            rpc = self.host(None, {"status": status, "error": "Terminal"})
            with self.assertRaises(PeerRPCError) as raised:
                self.start(rpc, self.path)
            self.assertIn(status, raised.exception.failed_turns[ROOT])
            rpc.run_turns.assert_not_called()

    def test_pre_send_disconnect_does_not_prove_delivery_of_a_correction(self):
        first = self.observe(self.path)
        retry = self.host(STOPPED, None)
        retry.run_turns.side_effect = PeerRPCError("Before sending")
        with self.assertRaisesRegex(PeerRPCError, "Before sending"):
            self.start(retry, self.path)
        recovered = self.host()
        recovered.find_turn.side_effect = lambda root, marker, **kwargs: STOPPED if marker == first else None
        recovered.run_turns.side_effect = None
        recovered.run_turns.return_value = {ROOT: json.dumps(ANSWER)}
        self.assertEqual(self.start(recovered, self.path), ANSWER)
        recovered.run_turns.assert_called_once()
        self.assertEqual(recovered.run_turns.call_args.args[0][ROOT].splitlines()[0], first[:-1] + "2")

    def test_foreign_or_invalid_observation_cannot_supply_an_answer_or_restart_work(self):
        marker = self.observe(self.path)
        binding = self.path / "summary-turn.json"
        for record in ({"thread": "other", "marker": marker}, {"thread": ROOT, "marker": "another-run-1"},
                       {"thread": ROOT, "marker": marker[:-1] + "3"},
                       {"thread": ROOT, "marker": marker, "check_correction": "true"},
                       {"thread": ROOT, "marker": marker[:-1] + "2", "check_correction": True}, {}, None):
            with self.subTest(record=record):
                auto.write_json(binding, record)
                rpc = self.host(completed(ANSWER))
                with self.assertRaises(ValueError):
                    self.start(rpc, self.path)
                rpc.find_turn.assert_not_called()
                rpc.run_turns.assert_not_called()

    def test_explicit_retry_has_separate_markers_and_original_correction_limit(self):
        self.observe(self.path, correction=True)
        self.result["synthesis_retry"] = True
        label = self.observe(self.path, correction=True)
        self.assertTrue(label.endswith("-retry-2"))
        rpc = self.host(None, STOPPED)
        with self.assertRaises(auto.InvalidStageOutput):
            self.start(rpc, self.path)
        rpc.run_turns.assert_not_called()

    def test_observed_planner_cannot_change_roots_when_rollout_is_missing(self):
        self.observe(self.path, planner=True)
        rpc = self.host()
        rpc.resume_root.side_effect = NoRolloutError("No rollout")
        rpc.start_root.return_value = "replacement"
        with self.assertRaises(NoRolloutError):
            self.start(rpc, self.path, planner=True)
        rpc.start_root.assert_not_called()
        self.assertEqual(auto.load(self.path / "planner.json"), {"thread": ROOT})

    def test_unobserved_legacy_planner_still_allows_replacement(self):
        auto.write_json(self.path / "planner.json", {"thread": ROOT})
        rpc = self.host()
        rpc.resume_root.side_effect = NoRolloutError("No rollout")
        rpc.start_root.return_value = "replacement"
        rpc.run_turns.side_effect = None
        rpc.run_turns.return_value = {"replacement": json.dumps(PLANNED)}
        plan = self.start(rpc, self.path, planner=True)
        self.assertEqual(plan["goal"], self.goal)
        rpc.run_turns.assert_called_once()
        rpc.find_turn.assert_not_called()

    def test_reconnect_finds_original_summary_and_preserves_accepted_routes(self):
        def answer(item):
            if "reviewed" in item:
                return ANSWER
            ctx = item["context"]
            return review(ctx) if "submission" in ctx else work(ctx, findings="Reviewed evidence")

        original = Host(answer)
        original.profiles = {}
        plan = self.path / "input.json"
        auto.write_json(plan, {**self.plan, "routes": [route("only")]})
        send = original.run_turns

        def stop(*args, **kwargs):
            response = send(*args, **kwargs)
            if kwargs["output_schema"] == auto.SUMMARY_SCHEMA:
                raise KeyboardInterrupt
            return response

        with patch("peer_rpc.PeerRPC") as transport, redirect_stderr(io.StringIO()):
            transport.return_value.__enter__.return_value = original
            with patch.object(original, "run_turns", stop):
                code, receipt = auto.main(["--plan", str(plan), "--runs-root", str(self.path / "runs")])
            self.assertEqual((code, receipt["status"]), (1, "interrupted"))
            directory = Path(receipt["run_dir"])
            before = auto.load(directory / "result.json")
            self.assertEqual(before["status"], "synthesis_pending")
            reconnect = self.host(LIVE, PeerRPCError("Disconnected"), None, completed(ANSWER))
            reconnect.profiles, reconnect.permissions = {}, {}
            reconnect.roots = {p["thread_id"] for p in before["peers"]}
            transport.return_value.__enter__.return_value = reconnect
            code, receipt = auto.main(["--resume", str(directory)])
            self.assertEqual((code, receipt["status"]), (0, "completed"), receipt)
            after = auto.load(directory / "result.json")
            self.assertEqual(after["routes"], before["routes"])
            self.assertEqual(after["synthesis"], ANSWER)
            self.assertTrue(auto.main(["--resume", str(directory)])[1]["historical"])
            self.assertEqual(len(original.prompts), 3)
            self.assertEqual(transport.call_count, 3)
            reconnect.run_turns.assert_not_called()


if __name__ == "__main__":
    unittest.main()
