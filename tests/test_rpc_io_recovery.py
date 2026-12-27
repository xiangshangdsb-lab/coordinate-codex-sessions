"""Local interaction failures must retain verified work from the same RPC batch."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from nested_inputs import invalid_arrays

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import peer_interaction
from peer_permissions import PermissionGrant
from peer_rpc import PeerRPC, PeerRPCError, _END_OF_STREAM


class InteractionIORecovery(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        environment = patch.dict(os.environ, CODEX_HOME=str(self.home))
        environment.start()
        self.addCleanup(environment.stop)
        self.directory = self.home / "interactions"
        self.rpc = PeerRPC(self.home, codex=sys.executable, team_members=True,
                           register_v1_roots=False, interaction_dir=self.directory)
        self.addCleanup(self.rpc.close)
        self.rpc.host_permissions = PermissionGrant(
            ":danger-full-access", "danger-full-access", {"type": "dangerFullAccess"}, "never", "user", "test")
        self.roots = {name: str(uuid4()) for name in ("ready", "waiting", "late", "unverified")}
        self.rpc.roots.update(self.roots.values())
        self.rpc.permissions = {root: {} for root in self.roots.values()}
        self.rpc._send = Mock()
        self.rpc.process = Mock()
        self.rpc.process.poll.return_value = 0
        for name, root in self.roots.items():
            path = self.home / "sessions" / (root + ".jsonl")
            path.parent.mkdir(exist_ok=True)
            mode = "read-only" if name == "unverified" else "danger-full-access"
            records = [{"type": "session_meta", "payload": {"id": root}},
                       {"type": "turn_context", "payload": {
                           "turn_id": name + "-turn", "sandbox_policy": {"type": mode},
                           "active_permission_profile": {"id": ":" + mode},
                           "approval_policy": "never", "approvals_reviewer": "user",
                       }}]
            path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
            self.rpc.rollout_paths[root] = str(path)

    def queue_batch(self, order, *, method=peer_interaction.FILE_CHANGE, **parameters):
        self.method = method
        numbers = {name: number for number, name in enumerate(order, 1)}

        def started(name):
            self.rpc.messages.put({"id": numbers[name], "result": {"turn": {"id": name + "-turn"}}})

        def completed(name):
            self.rpc.messages.put({"method": "turn/completed", "params": {
                "threadId": self.roots[name], "turn": {"id": name + "-turn", "status": "completed",
                "items": [{"type": "agentMessage", "phase": "final_answer", "text": name + " evidence"}]},
            }})

        started("ready")
        started("waiting")
        completed("ready")
        self.rpc.messages.put({"id": "approval", "method": method,
                               "params": {"threadId": self.roots["waiting"], "itemId": "patch", **parameters}})
        # These starts and completions have reached the queue, but the caller
        # has not bound or verified them when the local interaction fails.
        for name in ("late", "unverified"):
            started(name)
            completed(name)
        self.rpc.messages.put({"id": "later-approval", "method": peer_interaction.FILE_CHANGE,
                               "params": {"threadId": self.roots["waiting"], "itemId": "later-patch"}})
        return {self.roots[name]: "Inspect " + name for name in order}

    def check_preserved(self, prompts, cause, operation):
        with self.assertRaises(PeerRPCError) as caught:
            self.rpc.run_turns(prompts, timeout=5)
        error = caught.exception
        self.assertIsInstance(error.__cause__, cause)
        self.assertIn(operation, str(error))
        self.assertNotIn("timed out", str(error))
        self.assertEqual(error.completed_replies, {
            self.roots["ready"]: "ready evidence", self.roots["late"]: "late evidence",
        })
        self.assertEqual(set(error.failed_turns), {self.roots["unverified"]})
        self.assertEqual(set(error.unverified_replies), {self.roots["unverified"]})
        self.assertEqual(error.unverified_replies[self.roots["unverified"]]["text"], "unverified evidence")
        self.assertNotIn("last_verified_turn_id", self.rpc.permissions[self.roots["unverified"]])
        for name in ("ready", "late"):
            self.assertEqual(self.rpc.permissions[self.roots[name]]["last_verified_turn_id"], name + "-turn")
        sent = self.rpc._send.call_args_list
        starts = [call for call in sent if call.args[0].get("method") == "turn/start"]
        self.assertEqual([call.args[0]["params"]["threadId"] for call in starts], list(prompts))
        self.assertEqual([call.args[0]["params"]["threadId"] for call in sent
                          if call.args[0].get("method") == "turn/interrupt"], [self.roots["waiting"]])
        self.assertFalse(any(call.args[0].get("id") in ("approval", "later-approval") for call in sent))
        self.assertEqual(self.rpc.approval_requests, {self.method: 1})
        self.assertTrue(all(call.kwargs["deadline"] <= starts[0].kwargs["deadline"] for call in sent))
        self.assertIsNone(self.rpc.process)
        return error

    def test_invalid_response_ids_cannot_become_verified_starts(self):
        for bad_id in (True, 1.0, "1"):
            for queued in (False, True):
                with self.subTest(value=bad_id, queued=queued):
                    rpc = PeerRPC(self.home, codex=sys.executable, team_members=True, register_v1_roots=False)
                    self.addCleanup(rpc.close)
                    root = self.roots["ready"]
                    rpc.roots.add(root)
                    rpc._send = Mock()
                    rpc.dispatch_event = Mock()
                    rpc.messages.put({"id": bad_id, "result": {"turn": {"id": "wrong"}}})
                    rpc.messages.put({"method": "turn/completed", "params": {
                        "threadId": root, "turn": {"id": "wrong", "status": "completed", "items": [
                            {"type": "agentMessage", "phase": "final_answer", "text": "unbound"}]}}})
                    rpc.messages.put(_END_OF_STREAM)
                    if queued:
                        rpc._receive = Mock(side_effect=PeerRPCError("lost stream"))
                    with self.assertRaises(PeerRPCError) as caught:
                        rpc.run_turns({root: "Check"}, timeout=2)
                    self.assertFalse(caught.exception.completed_replies)
                    self.assertFalse([c for c in rpc.dispatch_event.call_args_list if c.args[1] == "started"])

    def test_drained_starts_reach_checkpoint_without_losing_the_original_error(self):
        self.directory.write_text("No directory", encoding="utf-8")
        prompts = self.queue_batch(("waiting", "late", "ready", "unverified"))
        seen = []

        def record(root, stage, value):
            if stage == "started":
                seen.append((root, value))
                if root == self.roots["late"]:
                    raise OSError("checkpoint write failed")

        self.rpc.dispatch_event = record
        error = self.check_preserved(prompts, OSError, "Forwarding a peer interaction")
        self.assertCountEqual(seen, [(root, name + "-turn") for name, root in self.roots.items()])
        if hasattr(error, "add_note"):
            self.assertTrue(any("checkpoint" in note for note in getattr(error, "__notes__", ())))

    def test_unavailable_request_directory_retains_completed_and_queued_replies(self):
        self.directory.write_text("The interaction directory is unavailable", encoding="utf-8")
        prompts = self.queue_batch(("waiting", "late", "ready", "unverified"))
        self.check_preserved(prompts, OSError, "Forwarding a peer interaction")

    def response_fault(self, change):
        publish = peer_interaction.publish_request

        def prepare(directory, message, **options):
            ticket = publish(directory, message, **options)
            change(directory / f"{ticket}.response.json")
            return ticket

        return patch("peer_interaction.publish_request", side_effect=prepare)

    def test_unreadable_response_retains_completed_and_queued_replies(self):
        prompts = self.queue_batch(("unverified", "ready", "waiting", "late"))
        with self.response_fault(lambda path: path.mkdir()):
            self.check_preserved(prompts, OSError, "Reading a coordinator response")

    def test_invalid_response_json_retains_completed_and_queued_replies(self):
        prompts = self.queue_batch(("late", "waiting", "unverified", "ready"))
        with self.response_fault(lambda path: path.write_text("{invalid JSON", encoding="utf-8")):
            self.check_preserved(prompts, json.JSONDecodeError, "Reading a coordinator response")

    def test_permission_escalation_is_rejected_without_losing_valid_siblings(self):
        prompts = self.queue_batch(("ready", "waiting", "late", "unverified"),
                                   method=peer_interaction.PERMISSIONS, permissions={"network": {"enabled": False}})
        response = {"permissions": {"network": {"enabled": True}}, "scope": "turn"}
        with self.response_fault(lambda path: path.write_text(json.dumps(response), encoding="utf-8")):
            error = self.check_preserved(prompts, ValueError, "Reading a coordinator response")
        self.assertIn("Permission grants must be drawn from the server request", str(error))

    def test_deep_response_json_is_rejected_without_losing_valid_siblings(self):
        prompts = self.queue_batch(("ready", "late", "unverified", "waiting"))
        response = "[" * 10_000 + "null" + "]" * 10_000
        with self.response_fault(lambda path: path.write_text(response, encoding="utf-8")):
            self.check_preserved(prompts, ValueError, "Reading a coordinator response")

    def test_programming_error_is_not_relabeled_as_interaction_io(self):
        prompts = self.queue_batch(("ready", "waiting", "late", "unverified"))
        problem = RuntimeError("Unexpected implementation error")
        with patch("peer_interaction.get_response", side_effect=problem):
            with self.assertRaises(RuntimeError) as caught:
                self.rpc.run_turns(prompts, timeout=5)
        self.assertIs(caught.exception, problem)
        self.assertIsNone(self.rpc.process)

    def test_caller_interrupt_is_not_relabeled_as_interaction_io(self):
        prompts = self.queue_batch(("ready", "waiting", "late", "unverified"))
        interrupted = KeyboardInterrupt()
        bounded_io = self.rpc._bounded_io

        def stop(operation, deadline, description, **options):
            if description == "Reading a coordinator response":
                raise interrupted
            return bounded_io(operation, deadline, description, **options)

        with patch.object(self.rpc, "_bounded_io", side_effect=stop):
            with self.assertRaises(KeyboardInterrupt) as caught:
                self.rpc.run_turns(prompts, timeout=5)
        self.assertIs(caught.exception, interrupted)
        self.assertIsNone(self.rpc.process)
        self.assertFalse(any(call.args[0].get("id") == "approval" for call in self.rpc._send.call_args_list))

    def test_cli_rejects_deep_answer_without_consuming_the_pending_request(self):
        message = {"method": peer_interaction.FILE_CHANGE, "params": {"itemId": "patch"}}
        ticket = peer_interaction.publish_request(self.directory, message)
        script = Path(__file__).resolve().parents[1] / "scripts" / "peer_interaction.py"
        for response, expected in invalid_arrays("A peer response must be a JSON object"):
            with self.subTest(size=len(response)):
                result = subprocess.run([sys.executable, "-B", str(script), "--run-dir", str(self.home),
                                         "--respond", ticket], input=response, encoding="utf-8",
                                        capture_output=True, timeout=5)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, "")
                self.assertIn(expected, result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual([request["id"] for request in peer_interaction.pending_requests(self.directory)], [ticket])
                self.assertFalse((self.directory / f"{ticket}.response.json").exists())
        peer_interaction.respond(self.directory, ticket, {"decision": "decline"})
        self.assertEqual(peer_interaction.get_response(self.directory, ticket, message), {"decision": "decline"})


if __name__ == "__main__":
    unittest.main()
