"""A missed history page after reconnect must not restart an observed stage."""

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import auto
from peer_rpc import NoRolloutError, PeerRPC, PeerRPCError


ROOT = "88888888-8888-4888-8888-888888888888"


class StageReconnect(unittest.TestCase):
    def exercise(self, stage, live=True, attempt=1, *, fresh=False, missing=False):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            request = {"goal": "Compare", "cwd": folder, "acceptance": "Check", "route_count": 1,
                       "peers": [{"alias": "a"}, {"alias": "b"}]}
            if stage == "plan":
                auto.write_json(path / "planner.json", {"thread": ROOT})
                answer = {"acceptance": "Check evidence", "routes": [
                    {"id": "only", "question": "Inspect", "deliverable": "Evidence",
                     "acceptance": "Check", "depends": []}]}
                args = (request, path)
                invoke = auto.create_plan
            else:
                evidence = [{"reference": "fixture", "observation": "Complete evidence"}]
                result = {"peers": [{"alias": "a", "thread_id": ROOT}], "routes": [
                    {"id": "only", "result": "Reviewed findings", "evidence": auto.encode(evidence),
                     "submission": {"disposition": "adopt", "evidence": evidence},
                     "review": {"verdict": "accept", "checks": [{"evidence": "Independent check"}]}}]}
                answer = {"conclusion": "Original saved answer", "limits": [],
                          "basis": [{"route": "only", "finding": "Checked"}]}
                args = (request, result, path)
                invoke = auto.synthesize

            label = f"{stage}-{path.name}-{attempt}"
            now = 0.0
            sent = []

            def sleep(seconds):
                nonlocal now
                now += seconds

            def remaining():
                if now >= 2.5:
                    raise TimeoutError("stage deadline")
                return 2.5 - now

            def connect(history):
                rpc = Mock(spec=PeerRPC)
                rpc.roots = {ROOT}
                rpc.resume_root.return_value = ROOT
                rpc.find_turn.side_effect = history

                def dispatch(prompts, **options):
                    sent.append(prompts[ROOT].splitlines()[0])
                    return {ROOT: json.dumps(answer)}

                rpc.run_turns.side_effect = dispatch
                return rpc

            with patch.object(auto.time, "sleep", sleep), patch.object(auto.time, "monotonic", lambda: now):
                if not fresh:
                    active = {"turn_id": "original", "status": "inProgress"}
                    if live is not None:
                        active["live"] = live
                    history = [{"turn_id": "prior", "status": "completed", "output": ""}] if attempt == 2 else []
                    error = TimeoutError if missing else PeerRPCError
                    first = connect(history + [active, error("lost stream")])
                    with self.assertRaisesRegex(error, "lost stream"):
                        invoke(first, *args, remaining)
                    self.assertEqual(first.find_turn.call_args.args[1], label)
                    self.assertEqual(sent, [])

                def lookup(root, marker, timeout):
                    self.assertLess(retry.find_turn.call_count, 20)
                    self.assertEqual(root, ROOT)
                    self.assertLessEqual(timeout, remaining())
                    if retry.find_turn.call_count > 1 and marker == label and not (fresh or missing):
                        return {"turn_id": "original", "status": "completed", "output": json.dumps(answer)}
                    return None

                retry = connect(lookup)
                if missing:
                    with self.assertRaisesRegex(TimeoutError, "stage deadline"):
                        try:
                            invoke(retry, *args, remaining)
                        finally:
                            self.assertEqual(sent, [])
                    self.assertEqual(now, 2.5)
                else:
                    saved = invoke(retry, *args, remaining)
                    self.assertEqual(sent, [label] if fresh else [])
                    if stage == "plan":
                        self.assertEqual(saved["routes"][0]["id"], "only")
                    else:
                        self.assertEqual(saved, answer)

    def test_reconnect_reuses_original_and_correction(self):
        for stage in ("plan", "coordination-summary"):
            for live, attempt in ((True, 1), (None, 2)):
                with self.subTest(stage=stage, live=live, attempt=attempt):
                    self.exercise(stage, live, attempt)

    def test_missing_history_expires_without_dispatch(self):
        for stage in ("plan", "coordination-summary"):
            with self.subTest(stage=stage):
                self.exercise(stage, missing=True)

    def test_first_empty_lookup_still_dispatches(self):
        for stage in ("plan", "coordination-summary"):
            with self.subTest(stage=stage):
                self.exercise(stage, fresh=True)

    def test_acknowledged_turn_is_not_lost_before_first_history_observation(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            request = {"cwd": folder, "goal": "Compare", "peers": [{"alias": "a"}, {"alias": "b"}]}
            rpc = Mock(spec=PeerRPC, team_members=True, supports_dispatch_events=True, dispatch_event=None)
            rpc.start_root.return_value = ROOT
            rpc.resume_root.return_value = ROOT

            def drop(prompts, **options):
                rpc.dispatch_event(ROOT, "sending", None)
                rpc.dispatch_event(ROOT, "started", "acknowledged")
                raise PeerRPCError("after turn/start")

            rpc.run_turns.side_effect = drop
            with self.assertRaisesRegex(PeerRPCError, "after turn/start"):
                auto.create_plan(rpc, request, path, lambda: 5)
            self.assertIsNone(rpc.dispatch_event)
            rpc.find_turn.side_effect = [None, {"status": "interrupted", "turn_id": "acknowledged"}]
            with self.assertRaisesRegex(PeerRPCError, "Unknown delivery"):
                auto.create_plan(rpc, request, path, lambda: 5)
            self.assertEqual(auto.load(path / "planner-turn.json")["turn_id"], "acknowledged")
            with self.assertRaises(PeerRPCError) as raised:
                auto.create_plan(rpc, request, path, lambda: 5)
            self.assertEqual(rpc.run_turns.call_count, 1)
            self.assertIn(ROOT, raised.exception.failed_turns)

    def test_missing_planner_after_observation_cannot_authorize_replacement(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            request = {"cwd": folder, "goal": "Compare", "peers": [{"alias": "a"}, {"alias": "b"}]}
            rpc = Mock(spec=PeerRPC)
            rpc.resume_root.return_value = ROOT
            auto.write_json(path / "planner.json", {"thread": ROOT})
            rpc.find_turn.side_effect = [{"status": "inProgress", "turn_id": "original"}, TimeoutError()]
            with patch.object(auto.time, "sleep"), self.assertRaises(TimeoutError):
                auto.create_plan(rpc, request, path, lambda: 5)
            rpc.resume_root.side_effect = NoRolloutError("lost rollout")
            rpc.start_root.return_value = "replacement"
            rpc.run_turns.side_effect = PeerRPCError("replacement")
            with self.assertRaises((ValueError, PeerRPCError)):
                auto.create_plan(rpc, request, path, lambda: 5)
            rpc.start_root.assert_not_called()
            rpc.run_turns.assert_not_called()

    def recover_stage(self, rpc, receipt, *, fresh=False):
        return auto.structured_turn(rpc, ROOT, "stage", "Compare", auto.SUMMARY_SCHEMA,
                                    lambda data: data, lambda: 5, observation_path=receipt,
                                    protected=True, fresh=fresh)

    def acknowledge(self, receipt, turn_id):
        peer = Mock(spec=PeerRPC, supports_dispatch_events=True, dispatch_event=None)

        def drop(*args, **kwargs):
            self.assertEqual(auto.load(receipt)["state"], "sending")
            peer.dispatch_event(ROOT, "sending", None)
            peer.dispatch_event(ROOT, "started", turn_id)
            raise PeerRPCError("lost stream")

        peer.run_turns.side_effect = drop
        with self.assertRaisesRegex(PeerRPCError, "lost stream"):
            self.recover_stage(peer, receipt, fresh=True)
        peer.run_turns.assert_called_once()
        self.assertIsNone(peer.dispatch_event)
        saved = auto.load(receipt)
        self.assertEqual((saved["state"], saved["turn_id"]), ("started", turn_id))
        return saved

    def test_permission_error_is_terminal_only_for_the_saved_stage_turn(self):
        for returned in ("another", "expected"):
            with self.subTest(turn=returned):
                self.check_denial(returned)

    def check_denial(self, returned):
        with tempfile.TemporaryDirectory() as folder:
            receipt = Path(folder) / "turn.json"
            self.acknowledge(receipt, "expected")
            rpc = PeerRPC(Path(folder), codex=sys.executable)
            rpc.roots.add(ROOT)
            rpc.host_permissions = Mock()
            rpc._verify_turn_permissions = Mock(side_effect=PeerRPCError("Cannot verify grant"))
            rpc.run_turns = Mock()
            def page(returned, output):
                turn = {"id": returned, "status": "completed", "items": [
                    {"type": "userMessage", "content": [{"type": "text", "text": "stage-1\nCompare"}]},
                    {"type": "agentMessage", "phase": "final_answer", "text": output}]}
                return {"data": [turn], "nextCursor": None}

            rpc._request = Mock(return_value=page(returned, "Unverified"))
            with self.assertRaises(PeerRPCError) as caught:
                self.recover_stage(rpc, receipt)
            self.assertEqual(rpc._verify_turn_permissions.call_args.args[0], (ROOT, returned))
            self.assertFalse(caught.exception.completed_replies)
            self.assertEqual(auto.load(receipt)["turn_id"], "expected")
            answer = {"conclusion": "Verified", "basis": [], "limits": []}
            rpc._request.return_value = page("expected", json.dumps(answer))
            rpc._verify_turn_permissions = Mock()
            if returned == "expected":
                self.assertIn(ROOT, caught.exception.failed_turns)
                self.assertEqual(auto.load(receipt)["state"], "failed")
                with self.assertRaises(PeerRPCError):
                    self.recover_stage(rpc, receipt)
                rpc._verify_turn_permissions.assert_not_called()
            else:
                self.assertNotEqual(auto.load(receipt)["state"], "failed")
                self.assertEqual(self.recover_stage(rpc, receipt), answer)
                self.assertFalse(caught.exception.failed_turns)
                self.assertEqual(auto.load(receipt)["state"], "answered")
            rpc.run_turns.assert_not_called()

    def test_changed_id_cannot_replace_an_observed_turn(self):
        with tempfile.TemporaryDirectory() as folder:
            receipt = Path(folder) / "turn.json"
            self.acknowledge(receipt, "original")
            rpc = Mock(spec=PeerRPC)
            rpc.find_turn.side_effect = [{"status": "inProgress", "turn_id": "original"}, TimeoutError()]
            with patch.object(auto.time, "sleep"), self.assertRaises(TimeoutError):
                self.recover_stage(rpc, receipt)
            saved = auto.load(receipt)
            self.assertEqual(saved["state"], "observed")
            rpc.find_turn.side_effect = [{"status": "completed", "turn_id": "other",
                                          "output": json.dumps({"conclusion": "Other", "basis": [], "limits": []})}]
            with self.assertRaisesRegex(PeerRPCError, "mismatch"):
                self.recover_stage(rpc, receipt)
            self.assertEqual(auto.load(receipt), saved)
            rpc.run_turns.assert_not_called()

    def test_invalid_receipt_stops_before_history_or_dispatch(self):
        with tempfile.TemporaryDirectory() as folder:
            receipt = Path(folder) / "turn.json"
            rpc = Mock(spec=PeerRPC)
            valid = self.acknowledge(receipt, "original")
            for raw in ("{", json.dumps(dict(valid, thread="other")), json.dumps(dict(valid, turn_id=" "))):
                with self.subTest(raw=raw):
                    receipt.write_text(raw, encoding="utf-8")
                    with self.assertRaises(ValueError):
                        self.recover_stage(rpc, receipt)
                    self.assertEqual(receipt.read_text(encoding="utf-8"), raw)
            rpc.find_turn.assert_not_called()
            rpc.run_turns.assert_not_called()

    def test_explicit_summary_retry_preserves_original_correction(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            marker = "coordination-summary-" + path.name
            plan = {"goal": "Compare", "acceptance": "Check", "peers": [{"alias": "a"}]}
            result = {"peers": [{"alias": "a", "thread_id": ROOT}], "routes": []}
            rpc = Mock(spec=PeerRPC, roots={ROOT}, team_members=True)
            for retry, label, turn in ((False, marker + "-2", "original"),
                                       (True, marker + "-retry-1", "retry"),
                                       (False, marker + "-2", "original")):
                result["synthesis_retry"] = retry
                answer = {"conclusion": turn, "basis": [], "limits": []}
                history = [{"status": "completed", "turn_id": turn, "output": json.dumps(answer)}]
                if retry:
                    history.insert(0, None)  # Legacy lookup checks the correction first.
                rpc.find_turn.side_effect = history
                self.assertEqual(auto.synthesize(rpc, plan, result, path, lambda: 5), answer)
                self.assertEqual(rpc.find_turn.call_args.args[1], label)
            rpc.run_turns.assert_not_called()

    def test_real_started_event_rejects_prior_callback_and_restores_empty_slot(self):
        for queued in (False, True):
            with self.subTest(queued=queued):
                self.exercise_start_callback(queued)

    def exercise_start_callback(self, queued):
        with tempfile.TemporaryDirectory() as folder:
            receipt = Path(folder) / "turn.json"
            rpc = PeerRPC(Path(folder), codex=sys.executable)
            rpc.roots.add(ROOT)
            prior = rpc.dispatch_event = Mock()
            with patch.object(rpc, "run_turns") as run, self.assertRaisesRegex(PeerRPCError, "observer"):
                self.recover_stage(rpc, receipt, fresh=True)
            run.assert_not_called()
            prior.assert_not_called()
            self.assertIs(rpc.dispatch_event, prior)
            self.assertFalse(receipt.exists())
            rpc.dispatch_event = None
            reply = {"id": 1, "result": {"turn": {"id": "ack"}}}
            if queued:
                rpc.messages.put(reply)
            else:
                rpc.responses[1] = reply
            with patch.object(rpc, "find_turn", return_value=None), patch.object(rpc, "_submit", return_value=1), \
                    patch.object(rpc, "_receive", side_effect=PeerRPCError("lost stream")), \
                    patch.object(rpc, "close"), self.assertRaisesRegex(PeerRPCError, "lost stream"):
                self.recover_stage(rpc, receipt, fresh=True)
            self.assertIsNone(rpc.dispatch_event)
            saved = auto.load(receipt)
            self.assertEqual((saved["thread"], saved["marker"], saved["turn_id"], saved["state"]),
                             (ROOT, "stage-1", "ack", "started"))
