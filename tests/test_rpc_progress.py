from pathlib import Path
from queue import Empty
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import peer_interaction
from peer_rpc import PeerRPC, PeerRPCError, _END_OF_STREAM


class RPCProgress(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.directory = Path(folder.name) / "interactions"
        self.rpc = PeerRPC(Path(folder.name), codex=sys.executable, team_members=True,
                           register_v1_roots=False, interaction_dir=self.directory)
        self.addCleanup(self.rpc.close)
        self.rpc._send = Mock()
        self.now = 100.0
        clock = patch("peer_rpc.time")
        clock.start().monotonic.side_effect = lambda: self.now
        self.addCleanup(clock.stop)
        get = self.rpc.messages.get

        def receive(block=True, timeout=None):
            # Advance only the simulated RPC clock while waiting for the next poll.
            try:
                return get(block=False)
            except Empty:
                if block and timeout:
                    self.now += timeout
                raise

        self.rpc.messages.get = receive

    def start(self, root):
        rpc = self.rpc
        rpc.roots.add(root)
        rpc.rollout_paths[root] = root + ".jsonl"
        rpc.permissions[root] = {}
        rpc.messages.put({"id": len(rpc.roots), "result": {"turn": {"id": root + "-turn"}}})

    def finish(self, root):
        self.rpc.messages.put({"method": "turn/completed", "params": {
            "threadId": root, "turn": {
                "id": root + "-turn", "status": "completed",
                "items": [{"type": "agentMessage", "phase": "final_answer", "text": root + " result"}],
            },
        }})

    def verify_with(self, verify):
        self.rpc.host_permissions = Mock()
        self.rpc.host_permissions.parameters.return_value = {}
        self.rpc.host_permissions.verify_turn.side_effect = verify

    def mcp_batch(self, *, starting=True):
        self.rpc.inherit_permissions = True
        prompts = dict.fromkeys(("one", "two"), "Inspect")
        self.rpc.roots.update(prompts)
        for root in prompts:
            if starting:
                self.rpc.messages.put({"method": "mcpServer/startupStatus/updated", "params": {
                    "threadId": root, "name": "tools", "status": "starting"}})
                self.rpc._receive(self.now + 1)
        return prompts

    def check_mcp_budget(self, remaining, wait, *, starting=True):
        prompts = self.mcp_batch(starting=starting)
        begin = self.now
        sent = []

        def send(message, *, deadline):
            if message["method"] != "turn/start":
                return
            root = message["params"]["threadId"]
            sent.append((root, self.now, deadline))
            # Only acknowledge actual sends. Leave completion pending until the original deadline.
            self.rpc.messages.put({"id": message["id"], "result": {"turn": {"id": root + "-turn"}}})

        self.rpc._send.side_effect = send
        self.rpc.deadline = begin + remaining
        with self.assertRaisesRegex(PeerRPCError, "turn/completed: timed out"):
            self.rpc.run_turns(prompts, timeout=120)
        self.assertCountEqual([root for root, _, _ in sent], prompts)
        self.assertAlmostEqual(self.now, begin + remaining, delta=0.01)
        for root, when, deadline in sent:
            self.assertAlmostEqual(deadline, begin + remaining, delta=0.01)
            self.assertAlmostEqual(when, begin + wait, delta=0.01, msg=root)

    def test_stalled_mcp_shares_twenty_percent_of_remaining_deadline(self):
        self.check_mcp_budget(10, 2)

    def test_stalled_mcp_shares_twelve_second_cap(self):
        self.check_mcp_budget(90, 12)

    def test_no_mcp_starting_sends_immediately(self):
        self.check_mcp_budget(10, 0, starting=False)

    def check_queued_startup(self, *, managed=True, ready=False):
        rpc = self.rpc
        rpc.inherit_permissions = managed
        sent = []
        begin = self.now

        def status(state, root="root"):
            return {"method": "mcpServer/startupStatus/updated", "params": {
                "threadId": root, "name": "tools", "status": state}}

        def send(message, *, deadline):
            if message["method"] == "thread/start":
                rpc.messages.put({"id": message["id"], "result": {"thread": {"id": "root"}}})
                return
            self.assertEqual(message["method"], "turn/start")
            sent.append(self.now)
            turn = {"id": f"turn-{len(sent)}"}
            rpc.messages.put({"id": message["id"], "result": {"turn": turn}})
            rpc.messages.put({"method": "turn/completed", "params": {
                "threadId": "root", "turn": {**turn, "status": "completed", "items": [
                    {"type": "agentMessage", "phase": "final_answer", "text": "done"}]}}})

        rpc._send.side_effect = send
        root = rpc._request("thread/start", {})["thread"]["id"]
        rpc.roots.add(root)
        observed = []
        rpc._observe_member = lambda params, deadline: observed.append(params["threadId"])
        for marker in ("before", "after"):
            rpc.messages.put({"method": "thread/readState/changed", "params": {"threadId": marker}})
            if marker == "before":
                rpc.messages.put(status("starting"))
        rpc.messages.put(status("ready", "other"))
        self.assertFalse(rpc._mcp_starting)
        self.assertEqual(rpc.messages.qsize(), 4)

        receive = rpc.messages.get
        due = begin + 0.25

        def get_message(block=True, timeout=None):
            nonlocal ready
            if ready and block and timeout and rpc.messages.empty() and self.now + timeout >= due:
                self.now = max(self.now, due)
                rpc.messages.put(status("ready"))
                ready = False
            return receive(block, timeout)

        rpc.messages.get = get_message
        expected = due if ready else begin + (2 if managed else 0)
        self.assertEqual(rpc.run_turns({root: "Inspect"}, timeout=10), {root: "done"})
        self.assertEqual(observed, ["before", "after"])
        rpc.messages.put(status("starting"))
        again = self.now
        self.assertEqual(rpc.run_turns({root: "Review"}, timeout=10), {root: "done"})
        self.assertEqual(len(sent), 2)
        self.assertAlmostEqual(sent[1], again, delta=0.01)
        self.assertAlmostEqual(sent[0], expected, delta=0.01)

    def test_queued_starting_waits_for_own_ready_before_first_send(self):
        self.check_queued_startup(ready=True)

    def test_queued_starting_spends_budget_only_on_first_turn(self):
        self.check_queued_startup()

    def test_isolated_turn_skips_queued_starting(self):
        self.check_queued_startup(managed=False)

    def test_disconnect_during_mcp_wait_prevents_dispatch(self):
        prompts = self.mcp_batch()
        self.rpc.messages.put(_END_OF_STREAM)
        with self.assertRaisesRegex(PeerRPCError, "closed its protocol stream"):
            self.rpc.run_turns(prompts, timeout=10)
        self.rpc._send.assert_not_called()

    def test_deadline_between_permission_poll_and_receive_retains_batch_evidence(self):
        self.verify_with(lambda path, root, turn: root == "ready")
        for root in ("ready", "unverified", "busy"):
            self.start(root)
            if root != "busy":
                self.finish(root)
        receive = self.rpc._receive

        def delayed_poll(deadline, *args, **kwargs):
            if self.rpc.messages.empty():
                # A delayed wakeup can expire the budget before Queue.get.
                self.now = deadline
            return receive(deadline, *args, **kwargs)

        with patch.object(self.rpc, "_receive", side_effect=delayed_poll), \
                self.assertRaisesRegex(PeerRPCError, "turn/completed: timed out") as caught:
            self.rpc.run_turns(dict.fromkeys(("ready", "unverified", "busy"), "Inspect"), timeout=0.5)
        self.assertEqual(self.now, 100.5)
        self.assertEqual(caught.exception.completed_replies, {"ready": "ready result"})
        self.assertEqual(set(caught.exception.unverified_replies), {"unverified"})

    def test_sibling_progress_does_not_trigger_repeated_rollout_reads(self):
        reads = []

        def verify(path, root, turn):
            reads.append(root)
            return "busy" in reads

        self.verify_with(verify)
        self.start("waiting")
        self.finish("waiting")
        self.start("busy")
        for _ in range(128):
            self.rpc.messages.put({"method": "item/completed", "params": {
                "threadId": "busy", "turnId": "busy-turn",
                "item": {"type": "agentMessage", "phase": "commentary", "text": "working"},
            }})
        self.finish("busy")
        results = self.rpc.run_turns({"waiting": "inspect", "busy": "review"}, timeout=2)
        self.assertEqual(results, {"waiting": "waiting result", "busy": "busy result"})
        self.assertEqual(reads.count("waiting"), 2)
        self.assertEqual(reads.count("busy"), 1)
        self.assertEqual(self.rpc._send.call_count, 2)
        for root in results:
            self.assertEqual(self.rpc.permissions[root]["last_verified_turn_id"], root + "-turn")

    def test_disconnect_checks_pending_receipt_before_retry_interval(self):
        self.verify_with([False, True])
        self.start("waiting")
        self.finish("waiting")
        self.rpc.messages.put(_END_OF_STREAM)
        with self.assertRaises(PeerRPCError) as error:
            self.rpc.run_turns({"waiting": "inspect"}, timeout=2)
        self.assertEqual(error.exception.completed_replies, {"waiting": "waiting result"})
        self.assertEqual(self.rpc.host_permissions.verify_turn.call_count, 2)
        self.assertEqual(self.rpc._send.call_count, 1)

    def test_short_deadline_leaves_time_to_verify_buffered_receipt(self):
        self.verify_with([False, True])
        self.start("waiting")
        self.finish("waiting")
        self.assertEqual(self.rpc.run_turns({"waiting": "inspect"}, timeout=0.04),
                         {"waiting": "waiting result"})
        self.assertLess(self.now, 100.04)

    def test_duplicate_interaction_reuses_one_ticket_until_resolution(self):
        self.start("root")
        method = peer_interaction.USER_INPUT
        request = {"id": 7, "method": method, "params": {"questions": [], "threadId": "root"}}
        self.rpc.messages.put(request)
        self.rpc.messages.put({**request, "params": {"threadId": "root", "questions": []}})
        self.rpc.messages.put({"method": "serverRequest/resolved", "params": {"requestId": 7}})
        self.finish("root")
        self.assertEqual(self.rpc.run_turns({"root": "inspect"}), {"root": "root result"})
        self.assertEqual(peer_interaction.pending_requests(self.directory), [])
        self.assertEqual(self.rpc.approval_requests, {method: 1})
        self.assertEqual(self.rpc._send.call_count, 1)

    def test_sibling_progress_does_not_reopen_a_missing_response_on_each_event(self):
        self.start("root")
        self.rpc.messages.put({"id": "approval", "method": peer_interaction.FILE_CHANGE,
                               "params": {"threadId": "root", "itemId": "patch"}})
        for _ in range(128):
            self.rpc.messages.put({"method": "item/completed", "params": {
                "threadId": "root", "turnId": "root-turn",
                "item": {"type": "agentMessage", "phase": "commentary", "text": "working"},
            }})
        self.rpc.messages.put({"method": "serverRequest/resolved", "params": {"requestId": "approval"}})
        self.finish("root")
        original_open = Path.open
        response_reads = []

        def open_file(path, *args, **kwargs):
            if path.name.endswith(".response.json"):
                response_reads.append(self.now)
            return original_open(path, *args, **kwargs)

        with patch.object(Path, "open", open_file):
            self.assertEqual(self.rpc.run_turns({"root": "inspect"}, timeout=2),
                             {"root": "root result"})
        self.assertEqual(len(response_reads), 1)
        self.assertEqual(peer_interaction.pending_requests(self.directory), [])

    def test_new_request_is_checked_without_waiting_for_another_request_backoff(self):
        self.start("root")
        for request_id in ("first", "second"):
            self.rpc.messages.put({"id": request_id, "method": peer_interaction.FILE_CHANGE,
                                   "params": {"threadId": "root", "itemId": request_id}})
        for request_id in ("first", "second"):
            self.rpc.messages.put({"method": "serverRequest/resolved", "params": {"requestId": request_id}})
        self.finish("root")
        original_open = Path.open
        response_reads = []

        def open_file(path, *args, **kwargs):
            if path.name.endswith(".response.json"):
                response_reads.append((path.name, self.now))
            return original_open(path, *args, **kwargs)

        with patch.object(Path, "open", open_file):
            self.assertEqual(self.rpc.run_turns({"root": "inspect"}, timeout=2),
                             {"root": "root result"})
        self.assertEqual(len(response_reads), 2)
        self.assertEqual(len({name for name, _ in response_reads}), 2)
        self.assertEqual({when for _, when in response_reads}, {100.0})

    def test_response_is_delivered_during_progress_without_waiting_for_the_burst_to_end(self):
        self.start("root")
        self.rpc.messages.put({"id": "approval", "method": peer_interaction.FILE_CHANGE,
                               "params": {"threadId": "root", "itemId": "patch"}})
        for _ in range(128):
            self.rpc.messages.put({"method": "item/completed", "params": {
                "threadId": "root", "turnId": "root-turn",
                "item": {"type": "agentMessage", "phase": "commentary", "text": "working"},
            }})
        receive = self.rpc.messages.get
        events, replied = [], []
        answer = {"decision": "decline"}

        def get_message(*args, **kwargs):
            message = receive(*args, **kwargs)
            if message.get("method") == "item/completed":
                self.now += 0.01
                events.append(self.now)
                if len(events) == 5:
                    request, = peer_interaction.pending_requests(self.directory)
                    peer_interaction.respond(self.directory, request["id"], answer)
            return message

        def send(message, **kwargs):
            if message.get("id") == "approval":
                self.assertEqual(message["result"], answer)
                replied.append(self.now)
                self.finish("root")

        self.rpc.messages.get = get_message
        self.rpc._send.side_effect = send
        self.assertEqual(self.rpc.run_turns({"root": "inspect"}, timeout=2),
                         {"root": "root result"})
        self.assertEqual(len(replied), 1)
        self.assertLessEqual(replied[0] - events[4], 0.21)
        self.assertLess(replied[0], events[-1])
        self.assertEqual(peer_interaction.pending_requests(self.directory), [])

    def test_short_deadline_still_polls_a_response_before_expiring(self):
        self.start("root")
        self.rpc.messages.put({"id": "approval", "method": peer_interaction.FILE_CHANGE,
                               "params": {"threadId": "root", "itemId": "patch"}})
        receive = self.rpc.messages.get
        answered = []

        def get_message(*args, **kwargs):
            if self.rpc.messages.empty() and not answered:
                request, = peer_interaction.pending_requests(self.directory)
                peer_interaction.respond(self.directory, request["id"], {"decision": "cancel"})
                answered.append(self.now)
            return receive(*args, **kwargs)

        def send(message, **kwargs):
            if message.get("id") == "approval":
                self.assertEqual(message["result"], {"decision": "cancel"})
                self.finish("root")

        self.rpc.messages.get = get_message
        self.rpc._send.side_effect = send
        self.assertEqual(self.rpc.run_turns({"root": "inspect"}, timeout=0.08),
                         {"root": "root result"})
        self.assertEqual(len(answered), 1)
        self.assertLess(self.now, 100.08)

    def test_shorter_next_operation_checks_an_already_submitted_response(self):
        self.rpc.messages.put({"id": "approval", "method": peer_interaction.FILE_CHANGE,
                               "params": {"threadId": "root", "itemId": "patch"}})
        self.rpc._receive(102)
        self.rpc.messages.put({"id": 99, "result": {}})
        self.rpc._receive(102)
        request, = peer_interaction.pending_requests(self.directory)
        answer = {"decision": "decline"}
        peer_interaction.respond(self.directory, request["id"], answer)
        self.start("root")
        self.finish("root")
        self.assertEqual(self.rpc.run_turns({"root": "inspect"}, timeout=0.08),
                         {"root": "root result"})
        sent = [call.args[0] for call in self.rpc._send.call_args_list]
        self.assertIn({"id": "approval", "result": answer}, sent)
        self.assertEqual(peer_interaction.pending_requests(self.directory), [])

    def test_conflicting_request_does_not_replace_existing_ticket(self):
        request = {"id": 7, "method": peer_interaction.PERMISSIONS,
                   "params": {"permissions": {"network": {"enabled": True}}}}
        self.rpc.messages.put(request)
        self.rpc._receive(101)
        original = peer_interaction.pending_requests(self.directory)
        for change in ({"method": peer_interaction.FILE_CHANGE}, {"method": "item/tool/call"},
                       {"params": {"permissions": {"network": {"enabled": 1}}}}):
            with self.subTest(change=change):
                self.rpc.messages.put({**request, **change})
                with self.assertRaisesRegex(PeerRPCError, "Conflicting"):
                    self.rpc._receive(101)
                self.assertEqual(peer_interaction.pending_requests(self.directory), original)
                self.rpc._send.assert_not_called()

    def test_reusing_a_resolved_id_requires_a_new_decision(self):
        request = {"id": 7, "method": peer_interaction.FILE_CHANGE, "params": {"itemId": "patch"}}
        self.rpc.messages.put(request)
        self.rpc._receive(101)
        first, = peer_interaction.pending_requests(self.directory)
        self.rpc.messages.put(request)
        self.rpc._receive(101)
        decision = {"decision": "accept"}
        peer_interaction.respond(self.directory, first["id"], decision)
        self.rpc.messages.put(request)
        self.rpc._receive(101)
        self.rpc._send.assert_called_once_with({"id": 7, "result": decision}, deadline=101)
        second, = peer_interaction.pending_requests(self.directory)
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(self.rpc.approval_requests, {peer_interaction.FILE_CHANGE: 2})

    def test_structured_approval_requires_the_offered_json_types(self):
        permissions = {"network": {"enabled": True, "ports": [1, 2]}}
        offered = {"allow": {"ports": [1, 2], "enabled": True}}
        for method, params, key, value, invalid in (
            (peer_interaction.PERMISSIONS, {"permissions": permissions}, "permissions", permissions,
             {"network": {"enabled": 1, "ports": [1, 2]}}),
            (peer_interaction.COMMAND, {"availableDecisions": [offered, "cancel"]}, "decision",
             {"allow": {"enabled": True, "ports": [1, 2]}}, {"allow": {"ports": [True, 2], "enabled": True}}),
        ):
            with self.subTest(method=method):
                ticket = peer_interaction.publish_request(self.directory, {"method": method, "params": params})
                with self.assertRaises(ValueError):
                    peer_interaction.respond(self.directory, ticket, {key: invalid})
                self.assertTrue(any(item["id"] == ticket for item in peer_interaction.pending_requests(self.directory)))
                peer_interaction.respond(self.directory, ticket, {key: value})

    def test_malformed_decision_list_cannot_be_treated_as_a_substring(self):
        ticket = peer_interaction.publish_request(self.directory, {
            "method": peer_interaction.COMMAND, "params": {"availableDecisions": "acceptForSession"}})
        with self.assertRaises(ValueError):
            peer_interaction.respond(self.directory, ticket, {"decision": "accept"})
