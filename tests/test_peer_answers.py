from pathlib import Path
import sys
import unittest
from unittest.mock import patch
import json
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from peer_permissions import PermissionGrant
from peer_rpc import MissingPeerAnswers, PeerRPC, PeerRPCError, _END_OF_STREAM
from peer_interaction import respond


class PeerAnswers(unittest.TestCase):
    @staticmethod
    def completed(text):
        return {
            "status": "completed",
            "items": [{"type": "agentMessage", "phase": "final_answer", "text": text}],
        }

    def run_batch(self, **turns):
        rpc = PeerRPC(Path.cwd(), codex=sys.executable)
        rpc.roots.update(turns)
        for request_id, (thread_id, turn) in enumerate(turns.items(), 1):
            turn_id = f"turn-{request_id}"
            rpc.finished_turns[thread_id, turn_id] = {"id": turn_id, **turn}
            rpc.messages.put({"id": request_id, "result": {"turn": {"id": turn_id}}})
        with patch.object(rpc, "_send"):
            return rpc.run_turns(dict.fromkeys(turns, "Inspect transport"), timeout=5)

    def test_empty_final_preserves_valid_sibling(self):
        for empty_text in ("", " \n"):
            with self.subTest(empty_text=empty_text):
                with self.assertRaises(MissingPeerAnswers) as caught:
                    self.run_batch(empty=self.completed(empty_text), valid=self.completed("reviewed"))
                self.assertIsInstance(caught.exception, PeerRPCError)
                self.assertEqual(caught.exception.replies, {"valid": "reviewed"})
                self.assertEqual(str(caught.exception), "Peer turns failed: empty produced no final answer")

    def test_failed_or_interrupted_turn_raises_ordinary_error_with_empty_sibling(self):
        for status, error, diagnostic in (
            ("failed", {"code": -32001}, "Codex RPC error -32001"),
            ("interrupted", None, "Codex reported a failure"),
        ):
            with self.subTest(status=status):
                unsuccessful = {**self.completed("partial output"), "status": status, "error": error}
                with self.assertRaises(PeerRPCError) as caught:
                    self.run_batch(empty=self.completed(""), unsuccessful=unsuccessful)
                self.assertIs(type(caught.exception), PeerRPCError)
                self.assertIn(f"unsuccessful {diagnostic}", str(caught.exception))

    def test_all_success_returns_original_final_texts(self):
        first, second = "  first answer\n", "second answer"
        replies = self.run_batch(first=self.completed(first), second=self.completed(second))
        self.assertEqual(replies, {"first": first, "second": second})

    def test_failed_batch_preserves_success_and_does_not_relaunch(self):
        for status in ("failed", "interrupted"):
            with self.subTest(status=status):
                unsuccessful = {**self.completed("output from failed work"), "status": status}
                with self.assertRaises(PeerRPCError) as caught:
                    self.run_batch(unsuccessful=unsuccessful, valid=self.completed("verified answer"))
                self.assertNotIsInstance(caught.exception, MissingPeerAnswers)
                self.assertEqual(caught.exception.completed_replies, {"valid": "verified answer"})
                self.assertIn("unsuccessful", caught.exception.failed_turns)

    def streaming_batch(self, directory):
        rpc = PeerRPC(directory, codex=sys.executable, team_members=True, inherit_permissions=True)
        rpc.host_permissions = PermissionGrant(":danger-full-access", "danger-full-access",
                                               {"type": "dangerFullAccess"}, "never", "user", "test")
        for root in ("unfinished", "valid", "unverified", "unsuccessful"):
            rpc.roots.add(root)
            rpc.permissions[root] = {}
        return rpc

    def stream_finished(self, rpc, root, request_id, *, sandbox="danger-full-access", status="completed"):
        turn_id = "turn-" + root
        target = rpc.cwd / "sessions" / (root + ".jsonl")
        target.parent.mkdir(exist_ok=True)
        events = [{"type": "session_meta", "payload": {"id": root}},
                  {"type": "turn_context", "payload": {
                      "turn_id": turn_id, "sandbox_policy": {"type": sandbox},
                      "active_permission_profile": {"id": ":" + sandbox}, "approval_policy": "never",
                      "approvals_reviewer": "user",
                  }}]
        target.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
        rpc.rollout_paths[root] = str(target)
        rpc.messages.put({"id": request_id, "result": {"turn": {"id": turn_id}}})
        rpc.messages.put({"method": "turn/completed", "params": {"threadId": root, "turn": {
            **self.completed(root + " answer"), "id": turn_id, "status": status,
        }}})

    def test_stream_eof_preserves_verified_sibling_and_quarantines_permission_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"CODEX_HOME": tmp}):
            rpc = self.streaming_batch(Path(tmp))
            # The first turn/start never acknowledges. All three later replies can still be correlated.
            self.stream_finished(rpc, "valid", 2)
            self.stream_finished(rpc, "unverified", 3, sandbox="read-only")
            self.stream_finished(rpc, "unsuccessful", 4, status="failed")
            rpc.messages.put(_END_OF_STREAM)
            with patch.object(rpc, "_send") as send, self.assertRaisesRegex(PeerRPCError, "closed its protocol stream") as caught:
                rpc.run_turns(dict.fromkeys(("unfinished", "valid", "unverified", "unsuccessful"), "Inspect"), timeout=2)
            error = caught.exception
            self.assertEqual(error.completed_replies, {"valid": "valid answer"})
            self.assertEqual(rpc.permissions["valid"]["last_verified_turn_id"], "turn-valid")
            self.assertEqual(error.unverified_replies["unverified"]["turn_id"], "turn-unverified")
            self.assertIn("readOnly", error.unverified_replies["unverified"]["reason"])
            self.assertIn("unsuccessful", error.failed_turns)
            self.assertEqual(sum(call.args[0]["method"] == "turn/start" for call in send.call_args_list), 4)

    def test_timeout_preserves_a_sibling_verified_before_deadline(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"CODEX_HOME": tmp}):
            rpc = self.streaming_batch(Path(tmp))
            self.stream_finished(rpc, "valid", 1)
            rpc.messages.put({"id": 2, "result": {"turn": {"id": "turn-unfinished"}}})
            start = time.monotonic()
            with patch.object(rpc, "_send"), self.assertRaisesRegex(PeerRPCError, "timed out") as caught:
                rpc.run_turns({"valid": "finish", "unfinished": "wait"}, timeout=0.4)
            self.assertLess(time.monotonic() - start, 1.0)
            self.assertEqual(caught.exception.completed_replies, {"valid": "valid answer"})
            self.assertEqual(rpc.permissions["valid"]["last_verified_turn_id"], "turn-valid")

    def test_completion_received_during_permission_lookup_is_also_verified(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"CODEX_HOME": tmp}):
            rpc = self.streaming_batch(Path(tmp))
            rpc.messages.put({"id": 1, "result": {"turn": {"id": "turn-unverified"}}})
            self.stream_finished(rpc, "valid", 2)
            resolved_path = rpc.rollout_paths.pop("valid")
            self.stream_finished(rpc, "unverified", 1, sandbox="read-only")
            rpc.messages.put({"id": 3, "result": {"thread": {"path": resolved_path}}})
            with patch.object(rpc, "_send"), self.assertRaisesRegex(PeerRPCError, "readOnly") as caught:
                rpc.run_turns({"unverified": "finish during lookup", "valid": "finish first"}, timeout=1)
            self.assertEqual(caught.exception.completed_replies, {"valid": "valid answer"})
            self.assertEqual(set(caught.exception.unverified_replies), {"unverified"})

    def test_missing_rollout_context_does_not_delay_another_siblings_proof(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"CODEX_HOME": tmp}):
            rpc = self.streaming_batch(Path(tmp))
            self.stream_finished(rpc, "unverified", 1)
            rollout = Path(rpc.rollout_paths["unverified"])
            rollout.write_text(rollout.read_text(encoding="utf-8").splitlines()[0] + "\n", encoding="utf-8")
            self.stream_finished(rpc, "valid", 2)
            rpc.messages.put({"id": 3, "result": {"turn": {"id": "turn-unfinished"}}})
            with patch.object(rpc, "_send"), self.assertRaisesRegex(PeerRPCError, "timed out") as caught:
                rpc.run_turns(dict.fromkeys(("unverified", "valid", "unfinished"), "Inspect"), timeout=0.5)
            self.assertEqual(caught.exception.completed_replies, {"valid": "valid answer"})
            self.assertEqual(set(caught.exception.unverified_replies), {"unverified"})
            self.assertNotIn("last_verified_turn_id", rpc.permissions["unverified"])

    def test_interactive_request_is_delivered_and_reply_correlated_to_the_server_id(self):
        cases = (
            ("mcpServer/elicitation/request", {"serverName": "fixture", "mode": "form"},
             {"action": "accept", "content": {"name": "fixture"}}),
            ("item/tool/requestUserInput", {"questions": [{"id": "q", "question": "Which?"}]},
             {"answers": {"q": {"answers": ["first"]}}}),
            ("item/commandExecution/requestApproval", {"availableDecisions": ["accept", "decline"]},
             {"decision": "decline"}),
            ("item/commandExecution/requestApproval", {"availableDecisions": ["accept", "cancel"]},
             {"decision": "cancel"}),
            ("item/commandExecution/requestApproval", {"availableDecisions": []}, {"decision": "cancel"}),
            ("item/fileChange/requestApproval", {"itemId": "patch"}, {"decision": "acceptForSession"}),
            ("item/permissions/requestApproval", {"permissions": {"network": {"enabled": True}}},
             {"permissions": {"network": {"enabled": True}}, "scope": "turn"}),
        )
        for method, params, choice in cases:
            with self.subTest(method=method), tempfile.TemporaryDirectory() as tmp:
                directory = Path(tmp)
                rpc = PeerRPC(Path.cwd(), codex=sys.executable, team_members=True)
                rpc.interaction_dir = directory
                rpc.roots.add("root")
                rpc.messages.put({"id": 1, "result": {"turn": {"id": "t"}}})
                request = {"id": "server-7", "method": method,
                           "params": {"threadId": "native-child", "turnId": "child-t", **params}}
                rpc.messages.put(request)
                pauses = []

                def respond_after_publish(deadline, operation="Codex RPC"):
                    receive(deadline, operation)
                    for path in directory.glob("*.request.json"):
                        if pauses:
                            continue
                        ticket = json.loads(path.read_text(encoding="utf-8"))
                        pauses.append(ticket)
                        respond(directory, ticket["id"], choice)

                def accept(message, **kwargs):
                    if message.get("id") == "server-7":
                        rpc.messages.put({"method": "turn/completed", "params": {
                            "threadId": "root", "turn": {"id": "t", **self.completed("done")},
                        }})

                receive = rpc._receive
                with patch.object(rpc, "_send", side_effect=accept) as send, patch.object(
                    rpc, "_receive", side_effect=respond_after_publish
                ):
                    self.assertEqual(rpc.run_turns({"root": "Check RPC"}, timeout=2), {"root": "done"})
                self.assertEqual(len(pauses), 1)
                self.assertEqual(pauses[0]["method"], method)
                self.assertEqual(pauses[0]["params"], request["params"])
                self.assertEqual(send.call_args_list[-1].args[0], {"id": "server-7", "result": choice})
                self.assertEqual(list(directory.iterdir()), [])

    def test_child_events_with_the_root_turn_id_do_not_supply_the_root_answer(self):
        rpc = PeerRPC(Path.cwd(), codex=sys.executable, team_members=True)
        rpc.roots.add("root")
        turn_id = "shared-turn"
        rpc.messages.put({"id": 1, "result": {"turn": {"id": turn_id}}})
        for thread_id, answer in (("child", "child answer"), ("root", "root answer")):
            rpc.messages.put({"method": "item/completed", "params": {
                "threadId": thread_id, "turnId": turn_id, "item": {
                    "type": "agentMessage", "phase": "final_answer", "text": answer,
                },
            }})
            rpc.messages.put({"method": "turn/completed", "params": {
                "threadId": thread_id, "turn": {"id": turn_id, "status": "completed", "items": []},
            }})

        with patch.object(rpc, "_send"):
            self.assertEqual(rpc.run_turns({"root": "Inspect transport"}, timeout=5),
                             {"root": "root answer"})
        self.assertEqual(rpc.agent_outputs, {})
        self.assertEqual(rpc.finished_turns, {})

    def test_root_turn_final_is_used_even_when_only_commentary_arrived_as_an_item_event(self):
        rpc = PeerRPC(Path.cwd(), codex=sys.executable, team_members=True)
        rpc.roots.add("root")
        rpc.messages.put({"id": 1, "result": {"turn": {"id": "t"}}})
        rpc.messages.put({"method": "item/completed", "params": {
            "threadId": "root", "turnId": "t", "item": {
                "type": "agentMessage", "phase": "commentary", "text": "Working on it",
            },
        }})
        rpc.messages.put({"method": "turn/completed", "params": {
            "threadId": "root", "turn": {"id": "t", **self.completed("valid final")},
        }})
        with patch.object(rpc, "_send"):
            self.assertEqual(rpc.run_turns({"root": "Inspect"}, timeout=5), {"root": "valid final"})

    def test_workspace_tools_dispatch_only_for_active_roots_without_a_namespace(self):
        rpc = PeerRPC(Path.cwd(), codex=sys.executable, team_members=True)
        rpc.roots.update(("root", "inactive"))
        turn = {"id": "shared-turn", **self.completed("root answer")}
        rpc.messages.put({"id": 1, "result": {"turn": {"id": turn["id"]}}})
        arguments = {"path": "."}
        for request_id, (thread_id, namespace) in enumerate(
            (("root", None), ("child", None), ("inactive", None), ("root", "external")), 2
        ):
            rpc.messages.put({"id": request_id, "method": "item/tool/call", "params": {
                "threadId": thread_id, "turnId": turn["id"], "namespace": namespace,
                "tool": "workspace_list", "arguments": arguments,
            }})
        rpc.messages.put({"method": "turn/completed", "params": {"threadId": "root", "turn": turn}})

        with patch.object(rpc, "_send") as send, patch("peer_rpc.handle", return_value="listed") as handle:
            self.assertEqual(rpc.run_turns({"root": "Inspect workspace"}, timeout=5),
                             {"root": "root answer"})

        sent = [call.args[0] for call in send.call_args_list]
        replies = {message["id"]: message["result"] for message in sent if "result" in message}
        self.assertEqual(set(replies), {2, 3, 4, 5})
        self.assertEqual(replies[2], {"success": True, "contentItems": [{"type": "inputText", "text": "listed"}]})
        for request_id in (3, 4, 5):
            with self.subTest(request_id=request_id):
                self.assertFalse(replies[request_id]["success"])
        handle.assert_called_once_with("workspace_list", arguments, rpc.workspace)


if __name__ == "__main__":
    unittest.main()
