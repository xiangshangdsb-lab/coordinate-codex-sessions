"""Offline failure windows at the planner and both summary dispatch boundaries."""
from pathlib import Path
import json
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import auto
from peer_rpc import NoRolloutError, PeerRPCError
from test_research_reliability import route

ROOT = "00000000-0000-4000-8000-000000000001"
ANSWER = {"conclusion": "done", "basis": [{"route": "one", "finding": "checked"}], "limits": []}
PLAN = {"routes": [route("one")], "acceptance": "check"}


class Peer:
    team_members = True
    supports_dispatch_events = True
    dispatch_event = None
    roots = {ROOT}

    def __init__(self):
        self.sent = []
        self.history = {}
        self.ack = False
        self.invalid = False
        self.no_rollout = False

    def start_root(self, **kwargs):
        return ROOT

    def resume_root(self, root, **kwargs):
        if self.no_rollout:
            raise NoRolloutError("missing rollout")
        return root

    def find_turn(self, root, marker, **kwargs):
        return self.history.get(marker)

    def run_turns(self, prompts, **kwargs):
        if self.dispatch_event:
            self.dispatch_event(ROOT, "sending", None)
        prompt = prompts[ROOT]
        self.sent.append(prompt.partition("\n")[0])
        if self.ack and self.dispatch_event:
            self.dispatch_event(ROOT, "started", "ack")
        if self.invalid and len(self.sent) == 1:
            return {ROOT: "{}"}
        raise PeerRPCError("Lost connection after write")


class Delivery(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.directory = Path(d.name).resolve()
        self.goal = "Only once: private-text " * 500 + "TAIL"

    def invoke(self, peer, path, stage, fresh=False):
        budget = iter([5] * 10)

        def remaining():
            if not next(budget, None):
                raise PeerRPCError("Deadline")
            return 5

        task = {"goal": self.goal, "peers": [{"alias": "a"}, {"alias": "b"}], "acceptance": "check"}
        if stage == "planner":
            return auto.create_plan(peer, dict(task, cwd=str(path), team_members=True), path, remaining)
        result = {"peers": [{"alias": "a", "thread_id": ROOT}], "synthesis_retry": stage == "retry",
                  "routes": [{"id": "one", "result": "ok", "review": {}, "evidence": "proof"}]}
        return auto.synthesize(peer, task, result, path, remaining, first_summary=fresh)

    @patch("auto.time.sleep", lambda _: None)
    def test_missing_history_never_resends_and_later_exact_receipt_settles(self):
        for stage in ("planner", "summary", "retry"):
            for ack in (False, True):
                for invalid in (False, True):
                    with self.subTest(stage=stage, ack=ack, invalid=invalid):
                        path = self.directory / f"{stage}-{ack}-{invalid}"
                        path.mkdir()
                        p = Peer()
                        p.ack, p.invalid = ack, invalid
                        with self.assertRaisesRegex(PeerRPCError, "Lost connection"):
                            self.invoke(p, path, stage, True)
                        self.assertEqual(len(p.sent), 1 + invalid)
                        self.assertIsNone(p.dispatch_event)
                        fresh = Peer()
                        for _ in range(2):
                            with self.assertRaisesRegex(PeerRPCError, "delivery|Delivery"):
                                self.invoke(fresh, path, stage)
                            self.assertEqual(fresh.sent, [])
                        self.assertNotIn("private-text", "".join(f.read_text() for f in path.glob("*-turn.json")))
                        reply = PLAN if stage == "planner" else ANSWER
                        receipt = {"turn_id": "ack", "status": "completed", "output": json.dumps(reply)}
                        if ack:
                            fresh.history[p.sent[-1]] = dict(receipt, turn_id="different")
                            with self.assertRaisesRegex(PeerRPCError, "mismatch"):
                                self.invoke(fresh, path, stage)
                        fresh.history[p.sent[-1]] = receipt
                        result = self.invoke(fresh, path, stage)
                        self.assertEqual(result.get("goal") if stage == "planner" else result,
                                         self.goal if stage == "planner" else ANSWER)
                        self.assertEqual(fresh.sent, [])

    def test_protected_legacy_stages_require_evidence_and_preserve_original_peer(self):
        path, peer = self.directory, Peer()
        auto.write_json(path / "planner.json", {"thread": ROOT})
        for stage in ("planner", "summary", "retry"):
            with self.subTest(stage=stage), self.assertRaises(PeerRPCError):
                self.invoke(peer, path, stage)
            self.assertEqual(peer.sent, [])
        peer.no_rollout = True
        with self.assertRaises(NoRolloutError):
            self.invoke(peer, path, "planner")
        self.assertEqual(peer.sent, [])

    def test_changed_goal_or_broken_record_cannot_trigger_new_work(self):
        p = Peer()
        with self.assertRaises(PeerRPCError):
            self.invoke(p, self.directory, "summary", True)
        self.goal += " changed"
        with self.assertRaisesRegex(ValueError, "match"):
            self.invoke(p, self.directory, "summary")
        auto.write_json(self.directory / "summary-turn.json", {"thread": ROOT, "state": "ready"})
        with self.assertRaises(ValueError):
            self.invoke(p, self.directory, "summary")
        self.assertEqual(len(p.sent), 1)

    def test_history_permission_failure_is_terminal_even_without_an_ack(self):
        peer = Peer()
        with self.assertRaises(PeerRPCError):
            self.invoke(peer, self.directory, "summary", True)
        denial = PeerRPCError("denied", failed_turns={ROOT: "denied"})
        with patch.object(peer, "find_turn", side_effect=denial), self.assertRaises(PeerRPCError):
            self.invoke(peer, self.directory, "summary")
        peer.history[peer.sent[0]] = dict(turn_id="replacement", status="completed", output=json.dumps(ANSWER))
        with self.assertRaises(PeerRPCError):
            self.invoke(peer, self.directory, "summary")
        self.assertEqual(len(peer.sent), 1)

    def test_no_write_when_intent_cannot_be_persisted(self):
        p = Peer()
        with patch.object(auto, "write_json", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.invoke(p, self.directory, "summary", True)
        self.assertEqual(p.sent, [])

    @patch("auto.time.sleep", lambda _: None)
    def test_legacy_live_id_survives_disconnect_and_history_drift(self):
        peer, path = Peer(), self.directory
        marker = f"coordination-summary-{path.name}-1"
        auto.write_json(path / "summary-turn.json", {"marker": marker, "thread": ROOT})
        pages = [None, {"turn_id": "A", "status": "inProgress"}, PeerRPCError("lost")]
        with patch.object(peer, "find_turn", side_effect=pages), self.assertRaisesRegex(PeerRPCError, "lost"):
            self.invoke(peer, path, "summary")
        peer.history[marker] = {"turn_id": "B", "status": "completed", "output": json.dumps(ANSWER)}
        with self.assertRaisesRegex(PeerRPCError, "mismatch"):
            self.invoke(peer, path, "summary")
        self.assertEqual(peer.sent, [])

    def test_completed_evidence_cannot_be_changed_or_reopened_by_late_callback(self):
        peer, path = Peer(), self.directory
        callbacks = []

        def run(prompts, **kwargs):
            callbacks.append(peer.dispatch_event)
            peer.dispatch_event(ROOT, "started", "first")
            return {ROOT: json.dumps(ANSWER)}

        peer.run_turns = run
        self.assertEqual(self.invoke(peer, path, "summary", True), ANSWER)
        file = path / "summary-turn.json"
        original = file.read_bytes()
        for status, output in [("completed", "{}"), ("completed", json.dumps(dict(ANSWER, conclusion="changed"))),
                               ("interrupted", ""), ("inProgress", "")]:
            with self.subTest(status=status, output=output):
                peer.history[f"coordination-summary-{path.name}-1"] = {
                    "turn_id": "first", "status": status, "output": output}
                with self.assertRaises(PeerRPCError):
                    self.invoke(peer, path, "summary")
                self.assertEqual(file.read_bytes(), original)
        callbacks[0](ROOT, "started", "first")
        self.assertEqual(file.read_bytes(), original)
        self.assertEqual(len(callbacks), 1)

    def test_late_ack_cannot_bind_to_the_next_attempt(self):
        peer, path = Peer(), self.directory
        prior = []

        def run(prompts, **kwargs):
            if not prior:
                prior.append(peer.dispatch_event)
                return {ROOT: "{}"}
            prior[0](ROOT, "started", "first")
            peer.dispatch_event(ROOT, "started", "second")
            return {ROOT: json.dumps(ANSWER)}

        peer.run_turns = run
        self.assertEqual(self.invoke(peer, path, "summary", True), ANSWER)
        self.assertEqual(auto.load(path / "summary-turn.json")["turn_id"], "second")

    def test_observer_conflict_and_expired_budget_leave_no_false_send(self):
        peer, path = Peer(), self.directory
        peer.dispatch_event = lambda *args: None
        with self.assertRaises(PeerRPCError):
            self.invoke(peer, path, "summary", True)
        self.assertFalse((path / "summary-turn.json").exists())

    def test_verified_answer_is_pinned_if_transport_fails_before_return(self):
        peer, path = Peer(), self.directory

        def run(prompts, **kwargs):
            peer.sent.append(prompts[ROOT].splitlines()[0])
            peer.dispatch_event(ROOT, "started", "first")
            peer.dispatch_event(ROOT, "verified", json.dumps(ANSWER))
            peer.dispatch_event(ROOT, "started", "first")
            raise PeerRPCError("closed")

        peer.run_turns = run
        with self.assertRaisesRegex(PeerRPCError, "closed"):
            self.invoke(peer, path, "summary", True)
        for answer in ({}, dict(ANSWER, conclusion="changed")):
            peer.history[peer.sent[0]] = {"turn_id": "first", "status": "completed", "output": json.dumps(answer)}
            with self.assertRaisesRegex(PeerRPCError, "mismatch"):
                self.invoke(peer, path, "summary")
        self.assertEqual(len(peer.sent), 1)

    def test_preflight_disconnect_before_any_send_can_resume_once(self):
        peer, path = Peer(), self.directory
        peer.roots = set()
        peer.no_rollout = True
        with self.assertRaises(NoRolloutError):
            self.invoke(peer, path, "retry", True)
        self.assertEqual(peer.sent, [])
        peer.no_rollout = False
        with self.assertRaisesRegex(PeerRPCError, "Lost connection"):
            self.invoke(peer, path, "retry")
        with self.assertRaisesRegex(PeerRPCError, "Unknown delivery"):
            self.invoke(peer, path, "retry")
        self.assertEqual(len(peer.sent), 1)


if __name__ == "__main__":
    unittest.main()
