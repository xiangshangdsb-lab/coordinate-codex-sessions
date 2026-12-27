"""Previously observed research turns survive missing history without another dispatch."""

from collections import Counter
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import UUID

from test_research_reliability import Host, review, route, work
import auto
import auto_run
from peer_rpc import NoRolloutError, PeerRPC, PeerRPCError


SAVED = object()


class AcknowledgedHost(Host):
    team_members = True
    supports_dispatch_events = True
    dispatch_event = None

    def run_turns(self, prompts, **options):
        bindings = {}
        for root, prompt in prompts.items():
            key = root, prompt.splitlines()[0]
            turn = "original" if key == getattr(self, "pending", None) else "turn-" + key[1]
            bindings[key] = turn
            self.dispatch_event(root, "sending", None)
            self.dispatch_event(root, "started", turn)
        outputs = super().run_turns(prompts, **options)
        for key, turn in bindings.items():
            self.turns[key]["turn_id"] = turn
        return outputs


class ResearchTurnVisibility(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)
        self.now = 100.0

    def pending(self, stage, *, delivered=True, acknowledgement=False):
        folder = tempfile.TemporaryDirectory(dir=self.path)
        self.addCleanup(folder.cleanup)
        path = Path(folder.name)
        routes = [route("target")]
        if stage == "recheck":
            routes.append(route("source", ["target"]))
        plan = auto.normalize({"goal": "Preserve observed turns", "acceptance": "Independent review", "routes": routes}, path)
        calls = Counter()

        def answer(item):
            name, context = item["route"]["id"], item["context"]
            role = ("recheck" if "late_review" in context else "review") if "submission" in context else "work"
            calls[name, role] += 1
            note = f"{name} {role} {calls[name, role]}"
            return (review(context, note=note) if role != "work" else
                    work(context, findings=note, handoffs=["target"] if name == "source" else []))

        class Stop(AcknowledgedHost if acknowledgement else Host):
            def run_turns(self, prompts, **options):
                found = None
                for root, prompt in prompts.items():
                    item = json.loads(prompt.split("Project task: ", 1)[1])
                    context = item["context"]
                    role = ("recheck" if "late_review" in context else "review") if "submission" in context else "work"
                    if (item["route"]["id"], role) == ("target", stage):
                        found = root, prompt.splitlines()[0]
                if found is not None:
                    self.pending = found
                    if not delivered:
                        raise KeyboardInterrupt
                outputs = super().run_turns(prompts, **options)
                if found is not None:
                    raise KeyboardInterrupt
                return outputs

        prior = Stop(answer)
        events = []

        def previous(*event):
            events.append(event)

        if acknowledgement:
            prior.dispatch_event = previous
        with self.assertRaises(KeyboardInterrupt):
            auto_run.run(plan, path, prior, timeout_seconds=30)
        with auto_run.transaction(path / "board.sqlite3", write=False) as conn:
            job = dict(conn.execute("SELECT * FROM dispatches WHERE task_id='target' AND state='sent'").fetchone())
            if acknowledgement:
                receipt = conn.execute("SELECT thread_id,turn_id,confirmed FROM dispatch_delivery WHERE dispatch_id=?",
                                       (job["id"],)).fetchone()
                self.assertEqual(tuple(receipt), (prior.pending[0], "original", "started"))
                self.assertEqual(job["sends"], 1)
        return SimpleNamespace(path=path, plan=plan, prior=prior, answer=answer, calls=calls,
                               stage=stage, job=job, previous=previous, events=events)

    def recover(self, fixture, observations, *, timeout=30, no_rollout=False, stop_before_send=False):
        case = self
        states = list(observations)

        class Resume(AcknowledgedHost if isinstance(fixture.prior, AcknowledgedHost) else Host):
            def __init__(self):
                super().__init__(fixture.answer)
                self.lookups = []
                self.started = []

            def resume_root(self, root, **options):
                if no_rollout and root == fixture.prior.pending[0]:
                    raise NoRolloutError("The host temporarily has no rollout for this root")
                return super().resume_root(root, **options)

            def start_root(self, **options):
                root = str(UUID(int=100 + len(self.started)))
                self.started.append(root)
                self.roots.add(root)
                return root

            def run_turns(self, prompts, **options):
                if stop_before_send:
                    raise KeyboardInterrupt
                return super().run_turns(prompts, **options)

            def find_turn(self, root, marker, **options):
                if (root, marker) == fixture.prior.pending:
                    self.lookups.append((case.now, options["timeout"]))
                    state = states.pop(0) if len(states) > 1 else states[0]
                    return fixture.prior.turns.get((root, marker)) if state is SAVED else state
                return super().find_turn(root, marker, **options)

        host = Resume()
        host.turns.update(fixture.prior.turns)

        def advance(seconds):
            self.now += seconds

        with patch.object(auto_run.time, "monotonic", side_effect=lambda: self.now), \
                patch.object(auto_run.time, "sleep", side_effect=advance):
            result = auto_run.run(fixture.plan, fixture.path, host, timeout_seconds=timeout)
        return result, host

    def assert_original_completion(self, fixture, result):
        self.assertEqual(result["status"], "completed", result["message"])
        self.assertTrue(all(count == 1 for count in fixture.calls.values()), fixture.calls)
        target = next(row for row in result["routes"] if row["id"] == "target")
        self.assertEqual(target["result"], "target work 1")
        if fixture.stage != "work":
            verdict = target["late_review"] if fixture.stage == "recheck" else target["review"]
            self.assertEqual(verdict["note"], f"target {fixture.stage} 1")
        with auto_run.transaction(fixture.path / "board.sqlite3", write=False) as conn:
            current = conn.execute("SELECT * FROM dispatches WHERE id = ?", (fixture.job["id"],)).fetchone()
        self.assertEqual(current["state"], "applied")
        self.assertEqual(current["sends"], fixture.job["sends"])
        self.assertEqual(json.loads(current["output"]),
                         json.loads(fixture.prior.turns[fixture.prior.pending]["output"]))

    def denied_history(self, fixture, turn_id):
        rpc = PeerRPC(fixture.path, codex=sys.executable)
        rpc.host_permissions = object()
        rpc.roots.add(fixture.prior.pending[0])

        class Denied(AcknowledgedHost):
            def find_turn(self, root, marker, **kwargs):
                entry = {"id": turn_id, "status": "completed", "items": [
                    {"type": "userMessage", "content": [{"type": "text", "text": marker}]},
                    {"type": "agentMessage", "phase": "final_answer", "text": "Unverified"}]}
                with patch.object(rpc, "_request", return_value={"data": [entry]}), \
                        patch.object(rpc, "_verify_turn_permissions", side_effect=PeerRPCError("Invalid permission")):
                    return rpc.find_turn(root, marker, **kwargs)

        return Denied(fixture.answer)

    def test_permission_failure_for_exact_acknowledged_turn_is_terminal(self):
        fixture = self.pending("review", acknowledgement=True)
        host = self.denied_history(fixture, "original")
        failed = auto_run.run(fixture.plan, fixture.path, host, timeout_seconds=30)
        self.assertEqual(failed["status"], "peer_failed")
        self.assertIn("Invalid permission", failed["message"])
        self.assertFalse(host.prompts)
        again, restored = self.recover(fixture, [SAVED])
        self.assertEqual(again["status"], "peer_failed")
        self.assertFalse(restored.prompts)

    def test_unbound_lookup_failure_cannot_retire_an_acknowledged_dispatch(self):
        fixture = self.pending("work", acknowledgement=True)

        class Unconfirmed(AcknowledgedHost):
            def find_turn(self, root, marker, **options):
                raise PeerRPCError("No permission evidence", failed_turns={root: "cannot verify a turn"})

        early = Unconfirmed(fixture.answer)
        first = auto_run.run(fixture.plan, fixture.path, early, timeout_seconds=30)
        self.assertFalse(early.prompts)
        result, _ = self.recover(fixture, [SAVED])
        self.assert_original_completion(fixture, result)
        self.assertEqual(first["status"], "transport_error")

    def test_permission_failure_for_another_turn_preserves_original(self):
        fixture = self.pending("review", acknowledgement=True)
        host = self.denied_history(fixture, "another")
        early = auto_run.run(fixture.plan, fixture.path, host, timeout_seconds=30)
        self.assertFalse(host.prompts)
        result, _ = self.recover(fixture, [SAVED])
        self.assert_original_completion(fixture, result)
        self.assertEqual(early["status"], "transport_error")

    def test_start_ack_survives_process_exit_before_first_history_lookup(self):
        for stage in ("work", "review", "recheck"):
            with self.subTest(stage=stage):
                fixture = self.pending(stage, acknowledgement=True)
                self.assertIs(fixture.prior.dispatch_event, fixture.previous)
                first, host = self.recover(fixture, [None])
                self.assertEqual(first["status"], "transport_error", first["message"])
                self.assertEqual(host.prompts, [])
                self.assertEqual(host.started, [])
                self.assertEqual(len(host.lookups), 1)
                result, restored = self.recover(fixture, [SAVED])
                self.assert_original_completion(fixture, result)
                self.assertEqual(len(restored.lookups), 1)
                self.assertEqual(fixture.events[-2:], [(fixture.prior.pending[0], "sending", None),
                                                       (fixture.prior.pending[0], "started", "original")])

    def test_start_ack_rejects_different_turn_with_the_same_marker(self):
        fixture = self.pending("work", acknowledgement=True)
        wrong = {**fixture.prior.turns[fixture.prior.pending], "turn_id": "another"}
        result, host = self.recover(fixture, [wrong])
        self.assertEqual(result["status"], "transport_error")
        self.assertEqual(host.prompts, [])
        result, _ = self.recover(fixture, [SAVED])
        self.assert_original_completion(fixture, result)

    def test_start_ack_protects_root_even_when_history_is_inaccessible(self):
        fixture = self.pending("work", acknowledgement=True)
        result, host = self.recover(fixture, [None], no_rollout=True)
        self.assertEqual(result["status"], "transport_error")
        self.assertEqual(host.started, [])
        self.assertEqual(host.prompts, [])

    def test_missing_history_after_observed_turn_does_not_repeat_any_stage(self):
        for stage in ("work", "review", "recheck"):
            with self.subTest(stage=stage):
                fixture = self.pending(stage)
                result, host = self.recover(fixture, [{"status": "inProgress", "live": True}, None, SAVED])
                self.assert_original_completion(fixture, result)
                self.assertEqual(len(host.lookups), 3)

    def test_cold_restart_keeps_the_observed_turn_and_send_count(self):
        for stage in ("work", "review", "recheck"):
            with self.subTest(stage=stage):
                fixture = self.pending(stage)
                first, host = self.recover(fixture, [{"status": "inProgress", "live": True}], timeout=1)
                self.assertEqual(first["status"], "timeout")
                self.assertEqual(host.prompts, [])
                self.now += 10
                result, restored = self.recover(fixture, [None, SAVED])
                self.assert_original_completion(fixture, result)
                self.assertEqual(len(restored.lookups), 2)

    def test_no_rollout_cannot_replace_a_root_with_an_observed_unresolved_turn(self):
        for stage in ("work", "review"):
            with self.subTest(stage=stage):
                fixture = self.pending(stage)
                first, _ = self.recover(fixture, [{"status": "inProgress", "live": True}], timeout=1)
                self.assertEqual(first["status"], "timeout")
                before = fixture.calls.copy()
                result, host = self.recover(fixture, [None], no_rollout=True)
                self.assertEqual(result["status"], "transport_error", result["message"])
                self.assertIn("cannot be replaced", result["message"])
                self.assertEqual(fixture.calls, before)
                self.assertEqual(host.started, [])
                self.assertEqual(host.prompts, [])

    def test_never_observed_turn_still_uses_the_bounded_delivery_retry(self):
        for stage in ("work", "review", "recheck"):
            with self.subTest(stage=stage):
                fixture = self.pending(stage, delivered=False)
                result, host = self.recover(fixture, [None])
                self.assertEqual(result["status"], "completed", result["message"])
                self.assertTrue(all(count == 1 for count in fixture.calls.values()), fixture.calls)
                self.assertEqual(len(host.lookups), 1)
                with auto_run.transaction(fixture.path / "board.sqlite3", write=False) as conn:
                    current = conn.execute("SELECT sends FROM dispatches WHERE id=?", (fixture.job["id"],)).fetchone()
                    self.assertEqual(conn.execute("SELECT count(*) FROM observed_turns").fetchone()[0], 0)
                self.assertEqual(current["sends"], fixture.job["sends"] + 1)

    def test_missing_pages_use_the_existing_unknown_grace_and_total_deadline(self):
        for live, timeout, elapsed, status in ((True, 30, 21, "transport_error"),
                                               (None, 30, 20, "transport_error"),
                                               (True, 2.5, 2.5, "timeout")):
            with self.subTest(live=live, timeout=timeout):
                fixture = self.pending("work")
                start = self.now
                observed = {"status": "inProgress", **({"live": True} if live else {})}
                result, host = self.recover(fixture, [observed, None], timeout=timeout)
                self.assertEqual(result["status"], status, result["message"])
                self.assertEqual(self.now - start, elapsed)
                self.assertEqual(host.prompts, [])
                self.assertEqual(fixture.calls, {("target", "work"): 1})
                self.assertTrue(all(local <= start + timeout - at for at, local in host.lookups))
                with auto_run.transaction(fixture.path / "board.sqlite3", write=False) as conn:
                    row = conn.execute("SELECT state,sends FROM dispatches WHERE id=?", (fixture.job["id"],)).fetchone()
                self.assertEqual(tuple(row), ("sent", fixture.job["sends"]))

    def test_reconfirmed_liveness_clears_unknown_wait_without_rewriting_the_observation(self):
        fixture = self.pending("work")
        live = {"status": "inProgress", "live": True}
        result, host = self.recover(fixture, [live, None, *([live] * 25), SAVED], timeout=60)
        self.assert_original_completion(fixture, result)
        self.assertEqual(len(host.lookups), 28)
        with auto_run.transaction(fixture.path / "board.sqlite3", write=False) as conn:
            self.assertEqual([tuple(row) for row in conn.execute("SELECT * FROM observed_turns")],
                             [(fixture.job["id"], fixture.prior.pending[0])])

    def test_known_stops_and_invalid_completed_turns_keep_correction_and_root_replacement(self):
        endings = ({"status": "inProgress", "live": False}, {"status": "completed", "output": ""},
                   {"status": "completed", "output": "[]"})
        for ending in endings:
            with self.subTest(ending=ending):
                fixture = self.pending("work")
                with self.assertRaises(KeyboardInterrupt):
                    self.recover(fixture, [{"status": "inProgress", "live": True}, None, ending], stop_before_send=True)
                with auto_run.transaction(fixture.path / "board.sqlite3", write=False) as conn:
                    old = conn.execute("SELECT state FROM dispatches WHERE id=?", (fixture.job["id"],)).fetchone()
                    correction = conn.execute("SELECT id,sends FROM dispatches WHERE state='sent'").fetchone()
                self.assertEqual(old["state"], "rejected")
                self.assertNotEqual(correction["id"], fixture.job["id"])
                result, host = self.recover(fixture, [None], no_rollout=True)
                self.assertEqual(result["status"], "completed", result["message"])
                self.assertEqual(fixture.calls, {("target", "work"): 2, ("target", "review"): 1})
                self.assertEqual(len(host.started), 1)
                with auto_run.transaction(fixture.path / "board.sqlite3", write=False) as conn:
                    rows = list(conn.execute("SELECT state FROM dispatches WHERE stage='work' ORDER BY id"))
                self.assertEqual([row["state"] for row in rows], ["rejected", "applied"])

    def test_no_rollout_still_replaces_a_never_observed_virgin_peer(self):
        for stage in ("work", "review"):
            with self.subTest(stage=stage):
                fixture = self.pending(stage, delivered=False)
                result, host = self.recover(fixture, [None], no_rollout=True)
                self.assertEqual(result["status"], "completed", result["message"])
                self.assertTrue(all(count == 1 for count in fixture.calls.values()), fixture.calls)
                self.assertEqual(len(host.started), 1)

    def test_terminal_history_after_a_gap_stays_terminal(self):
        for stage in ("work", "review", "recheck"):
            for status in ("failed", "interrupted"):
                with self.subTest(stage=stage, status=status):
                    fixture = self.pending(stage)
                    before = fixture.calls.copy()
                    result, host = self.recover(fixture, [{"status": "inProgress", "live": True}, None,
                                                        {"status": status, "error": "Original host diagnosis"}])
                    self.assertEqual(result["status"], "peer_failed", result["message"])
                    self.assertIn("Original host diagnosis", result["message"])
                    self.assertEqual(fixture.calls, before)
                    self.assertEqual(host.prompts, [])
                    again, restored = self.recover(fixture, [None])
                    self.assertEqual(again["status"], "peer_failed")
                    self.assertEqual(restored.prompts, [])
                    self.assertEqual(fixture.calls, before)

    def test_legacy_board_without_observation_table_keeps_saved_or_undelivered_work(self):
        for delivered in (False, True):
            with self.subTest(delivered=delivered):
                fixture = self.pending("work", delivered=delivered)
                with auto_run.transaction(fixture.path / "board.sqlite3") as conn:
                    conn.execute("DROP TABLE observed_turns")
                result, _ = self.recover(fixture, [SAVED if delivered else None])
                self.assertEqual(result["status"], "completed", result["message"])
                self.assertEqual(fixture.calls, {("target", "work"): 1, ("target", "review"): 1})
                with auto_run.transaction(fixture.path / "board.sqlite3", write=False) as conn:
                    self.assertEqual(conn.execute("SELECT count(*) FROM observed_turns").fetchone()[0], 0)

    def test_observation_binding_cannot_attach_to_another_root(self):
        fixture = self.pending("work", delivered=False)
        with auto_run.transaction(fixture.path / "board.sqlite3") as conn:
            conn.execute("INSERT INTO observed_turns VALUES (?, ?)", (fixture.job["id"], str(UUID(int=999))))
        result, host = self.recover(fixture, [None])
        self.assertEqual(result["status"], "completed", result["message"])
        self.assertEqual(len(host.lookups), 1)
        self.assertEqual(fixture.calls, {("target", "work"): 1, ("target", "review"): 1})


if __name__ == "__main__":
    unittest.main()
