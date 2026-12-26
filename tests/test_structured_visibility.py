"""An observed planning or summary turn cannot become a fresh dispatch on a missed page."""

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import auto
from peer_rpc import PeerRPC, PeerRPCError


ANSWER = {"conclusion": "Original saved answer", "basis": [], "limits": []}
NEW_ANSWER = {"conclusion": "Newly dispatched answer", "basis": [], "limits": []}


class StructuredVisibility(unittest.TestCase):
    def setUp(self):
        self.root = "88888888-8888-4888-8888-888888888888"
        self.rpc = PeerRPC(Path.cwd(), codex=sys.executable)
        self.rpc.roots.add(self.root)
        self.now = 0.0
        self.deadline = 5.0
        self.pages = []
        self.reads = []
        self.sent = []
        for replacement in (patch.object(auto.time, "monotonic", side_effect=lambda: self.now),
                            patch.object(auto.time, "sleep", side_effect=self.advance),
                            patch.object(self.rpc, "_request", side_effect=self.request),
                            patch.object(self.rpc, "run_turns", side_effect=self.launch)):
            replacement.start()
            self.addCleanup(replacement.stop)

    def advance(self, seconds):
        self.now += seconds

    def remaining(self):
        if self.now >= self.deadline:
            raise TimeoutError("Original invocation deadline")
        return self.deadline - self.now

    @staticmethod
    def page(status, *, live="active", answer=None, label="stage-1"):
        if status is None:
            return {"data": [], "nextCursor": None}, None
        items = [{"type": "userMessage", "content": [{"type": "text", "text": label + "\nRequest"}]}]
        if answer is not None:
            items.append({"type": "agentMessage", "phase": "final_answer", "text": json.dumps(answer)})
        turn = {"id": label + "-original-turn", "status": status, "items": items}
        return {"data": [turn], "nextCursor": None}, live

    def request(self, method, params, timeout):
        self.reads.append((method, self.now, timeout))
        self.assertEqual(params["threadId"], self.root)
        if method == "thread/turns/list":
            response = self.pages.pop(0) if len(self.pages) > 1 else self.pages[0]
            if isinstance(response, Exception):
                raise response
            page, self.thread_state = response
            return page
        self.assertEqual(method, "thread/read")
        return {"thread": {"status": {"type": self.thread_state}}}

    def launch(self, prompts, **options):
        self.sent.extend((prompt.splitlines()[0], options["timeout"]) for prompt in prompts.values())
        return {self.root: json.dumps(NEW_ANSWER)}

    def recover(self, **options):
        return auto.structured_turn(self.rpc, self.root, "stage", "Give the result", auto.SUMMARY_SCHEMA,
                                    lambda data: data, self.remaining, **options)

    def test_observed_live_turn_survives_an_empty_history_page(self):
        self.pages = [self.page("inProgress"), self.page(None), self.page("completed", answer=ANSWER)]
        self.assertEqual(self.recover(), ANSWER)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.now, 2)

    def test_unknown_liveness_keeps_the_observed_turn_during_missing_history(self):
        self.pages = [self.page("inProgress", live=None), self.page(None),
                      self.page("completed", answer=ANSWER)]
        self.assertEqual(self.recover(), ANSWER)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.now, 2)

    def test_persistently_missing_history_stops_at_the_original_deadline(self):
        self.deadline = 2.5
        self.pages = [self.page("inProgress"), self.page(None)]
        with self.assertRaisesRegex(TimeoutError, "Original invocation deadline"):
            self.recover()
        self.assertEqual(self.now, self.deadline)
        self.assertEqual(self.sent, [])
        self.assertEqual([at for method, at, _ in self.reads if method == "thread/turns/list"], [0, 1, 2])
        self.assertTrue(all(timeout <= self.deadline - at for _, at, timeout in self.reads))

    def test_definitive_stop_or_empty_final_uses_only_the_remaining_correction(self):
        for final in (self.page("inProgress", live="idle"), self.page("completed")):
            with self.subTest(final=final[0]["data"][0]["status"]):
                self.now = 0
                self.sent.clear()
                self.pages = [self.page("inProgress"), self.page(None), final, self.page(None)]
                self.assertEqual(self.recover(), NEW_ANSWER)
                self.assertEqual(self.sent, [("stage-2", 3)])
                self.assertEqual(self.now, 2)

    def test_terminal_failure_after_missing_history_never_dispatches_a_correction(self):
        for status in ("failed", "interrupted"):
            with self.subTest(status=status):
                self.now = 0
                self.pages = [self.page("inProgress"), self.page(None), self.page(status)]
                with self.assertRaises(PeerRPCError) as raised:
                    self.recover()
                self.assertIn(status, raised.exception.failed_turns[self.root])
                self.assertEqual(self.sent, [])
                self.assertEqual(self.now, 2)

    def test_missing_history_during_the_correction_keeps_its_original_marker(self):
        self.pages = [self.page("inProgress", live="idle"), self.page("inProgress", label="stage-2"),
                      self.page(None), self.page("completed", label="stage-2", answer=ANSWER)]
        self.assertEqual(self.recover(), ANSWER)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.now, 2)

    def test_communication_failure_during_missing_history_is_not_a_new_attempt(self):
        self.pages = [self.page("inProgress"), self.page(None), PeerRPCError("History unavailable")]
        with self.assertRaisesRegex(PeerRPCError, "History unavailable"):
            self.recover()
        self.assertEqual(self.sent, [])
        self.assertEqual(self.now, 2)

    def test_initial_absence_still_dispatches_a_fresh_turn(self):
        self.pages = [self.page(None)]
        self.assertEqual(self.recover(), NEW_ANSWER)
        self.assertEqual(self.sent, [("stage-1", 5)])
        self.assertEqual(self.now, 0)

    def test_fresh_planner_and_summary_can_still_skip_history(self):
        for options in ({"lookup_existing": False}, {"skip_initial_lookup": True}):
            with self.subTest(options=options):
                self.sent.clear()
                self.assertEqual(self.recover(**options), NEW_ANSWER)
                self.assertEqual(self.sent, [("stage-1", 5)])
                self.assertEqual(self.reads, [])

    def test_saved_planning_turn_is_reused_after_a_missing_page(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            request = {"goal": "Compare", "cwd": str(path), "peers": [{"alias": "a"}, {"alias": "b"}],
                       "route_count": 1}
            answer = {"acceptance": "Check evidence", "routes": [
                {"id": "only", "question": "Inspect", "deliverable": "Evidence", "acceptance": "Check", "depends": []}]}
            auto.write_json(path / "planner.json", {"thread": self.root})
            marker = f"plan-{path.name}-1"
            self.pages = [self.page("inProgress", label=marker), self.page(None),
                          self.page("completed", label=marker, answer=answer)]
            with patch.object(self.rpc, "resume_root", return_value=self.root):
                plan = auto.create_plan(self.rpc, request, path, self.remaining)
            self.assertEqual(plan["routes"][0]["id"], "only")
            self.assertEqual(plan["goal"], request["goal"])
            self.assertEqual(self.sent, [])
            self.assertEqual(self.now, 2)

    def test_saved_synthesis_keeps_reviewed_route_evidence_after_a_missing_page(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            evidence = [{"reference": "fixture", "observation": "Complete evidence"}]
            plan = {"goal": "Compare", "acceptance": "Check", "peers": [{"alias": "a"}]}
            result = {"peers": [{"alias": "a", "thread_id": self.root}], "routes": [
                {"id": "only", "result": "Reviewed findings", "evidence": auto.encode(evidence),
                 "submission": {"disposition": "adopt", "evidence": evidence},
                 "review": {"verdict": "accept", "checks": [{"evidence": "Independent check"}]}}]}
            answer = {**ANSWER, "basis": [{"route": "only", "finding": "Checked"}]}
            marker = f"coordination-summary-{path.name}-1"
            self.pages = [self.page("inProgress", label=marker), self.page(None),
                          self.page("completed", label=marker, answer=answer)]
            before = json.dumps(result, sort_keys=True)
            self.assertEqual(auto.synthesize(self.rpc, plan, result, path, self.remaining), answer)
            self.assertEqual(json.dumps(result, sort_keys=True), before)
            self.assertEqual(self.sent, [])
            self.assertEqual(self.now, 2)


if __name__ == "__main__":
    unittest.main()
