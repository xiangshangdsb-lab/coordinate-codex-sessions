"""First sends must use live, root-bound MCP evidence without granting tools."""

import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from peer_rpc import PeerRPC, PeerRPCError


class FirstTurn(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        env = patch.dict(os.environ, {
            "CODEX_INTERNAL_ORIGINATOR_OVERRIDE": "Codex Desktop",
            "CODEX_THREAD_ID": "77777777-7777-4777-8777-777777777777",
            "CODEX_APP_TOOLS_PIPE_PATH": "pipe",
            "CODEX_TEAM_PARENT_TOOLS": '["mcp__codex_app__read"]',
            "CODEX_TEAM_PARENT_MCP": '{"comfy_cloud":["get_server_info"]}',
        })
        env.start()
        self.addCleanup(env.stop)
        self.rpc = PeerRPC(folder.name, codex=sys.executable, team_members=True, inherit_permissions=True)
        self.addCleanup(self.rpc.close)
        self.rpc.host_permissions = Mock(source="coordinator_turn", disabled_plugins=[])
        self.rpc.host_permissions.parameters.return_value = {}
        self.rpc.roots.update(("a", "b"))
        self.config = {"mcp_servers": {"comfy-cloud": {"enabled_tools": ["get_server_info"]}}}
        self.events = []
        self.states = {}
        self.rpc._send = self.send
        self.rpc.dispatch_event = lambda root, state, turn: self.events.append((root, state))

    def send(self, msg, *, deadline):
        method, params = msg["method"], msg["params"]
        root = params.get("threadId")
        if method == "config/read":
            result = {"config": self.config}
        elif method == "mcpServerStatus/list":
            self.assertEqual(params, {"threadId": root, "serverName": "comfy-cloud",
                                      "detail": "toolsAndAuthOnly"})
            self.events.append((root, "check"))
            state = self.states.get(root, [])
            result = {"data": [{"name": "comfy-cloud", "authStatus": "oAuth",
                                "runtimeStatus": "connected",
                                "tools": {"get_server_info": {"name": "get_server_info"}},
                                **(state.pop(0) if state else {})}], "nextCursor": None}
        elif method == "turn/start":
            self.events.append((root, "turn"))
            result = {"turn": {"id": root + "1"}}
        else:
            self.fail(method)
        self.rpc.messages.put({"id": msg["id"], "result": result})
        if method == "turn/start":
            self.rpc.messages.put({"method": "turn/completed", "params": {"threadId": root, "turn": {
                "id": root + "1", "status": "completed", "items": [
                    {"type": "agentMessage", "phase": "final_answer", "text": root}]}}})

    def prepare(self):
        params = self.rpc._permissions()
        self.assertNotIn("mcp_servers", params.get("config", {}))

    def test_no_startup_event_still_checks_every_root_before_dispatch(self):
        self.prepare()
        self.states["b"] = [{"runtimeStatus": "starting"}]
        self.rpc.host_permissions = None
        self.assertEqual(self.rpc.run_turns({"a": "A", "b": "B"}, timeout=5), {"a": "a", "b": "b"})
        first = self.events.index(("a", "sending"))
        self.assertCountEqual(self.events[:first], [("a", "check"), ("b", "check"), ("b", "check")])
        self.assertEqual([r for r, state in self.events if state == "turn"], ["a", "b"])

    def test_stale_ready_notification_cannot_hide_auth_failure(self):
        self.prepare()
        self.rpc.host_permissions = None
        self.rpc.messages.put({"method": "mcpServer/startupStatus/updated",
                               "params": {"threadId": "b", "name": "comfy-cloud", "status": "ready"}})
        self.states["b"] = [{"runtimeStatus": "authenticationRequired", "toolsError": "private detail"}]
        with self.assertRaises(PeerRPCError) as error:
            self.rpc.run_turns({"a": "A", "b": "B"}, timeout=1)
        self.assertNotIn("private detail", str(error.exception))
        self.assertFalse(self.rpc._mcp_checked)
        self.assertFalse(any(s in ("sending", "turn") for _, s in self.events))

    def test_header_authenticated_non_oauth_and_reconnect(self):
        self.config["mcp_servers"]["comfy-cloud"]["env_http_headers"] = {"X-Key": "EXAMPLE_ENV"}
        self.prepare()
        self.states["a"] = [{"authStatus": "notLoggedIn"}, {"runtimeStatus": "failed"}]
        self.rpc._wait_for_mcp({"a": "A"}, time.monotonic() + 5)
        self.rpc._wait_for_mcp({"a": "review"}, time.monotonic() + 5)
        self.assertEqual(self.events, [("a", "check")])
        self.rpc._observe_startup({"threadId": "a", "name": "comfy-cloud", "status": "starting"})
        self.rpc._observe_startup({"threadId": "a", "name": "comfy-cloud", "status": "failed"})
        with self.assertRaises(PeerRPCError):
            self.rpc._wait_for_mcp({"a": "review"}, time.monotonic() + 5)

    def test_inventory_is_not_passed_to_server_or_used_for_dsh(self):
        self.assertNotIn("CODEX_TEAM_PARENT_MCP", set(self.rpc._child_environment()))
        self.rpc.managed_v1 = False
        self.prepare()
        self.rpc._wait_for_mcp({"a": "A"}, time.monotonic() + 5)
        self.assertFalse(self.events)

    def test_a_queued_failure_behind_the_last_recheck_beats_dispatch(self):
        self.prepare()
        self.rpc.host_permissions = None
        self.states["a"] = [{}, {}, {"runtimeStatus": "failed"}]
        send = self.rpc._send
        def disconnect():
            self.rpc.messages.put({"method": "mcpServer/startupStatus/updated", "params": {
                "threadId": "a", "name": "comfy-cloud", "status": "failed"}})

        def inject(msg, **kwargs):
            send(msg, **kwargs)
            if msg["method"] == "mcpServerStatus/list" and self.events.count(("a", "check")) == 2:
                disconnect()

        self.rpc.launch_gate = Mock()
        self.rpc.launch_gate.wait.side_effect = lambda *args: disconnect()
        self.rpc._send = inject
        with self.assertRaisesRegex(PeerRPCError, "comfy-cloud"):
            self.rpc.run_turns({"a": "A"}, timeout=3)
        self.assertEqual(self.events, [("a", "check")] * 3)

    def test_failed_snapshot_from_a_previous_connection_is_rechecked(self):
        self.prepare()
        self.rpc.host_permissions = None
        self.states["a"] = [{"runtimeStatus": "failed"}, {}]
        send = self.rpc._send

        def inject(msg, **kwargs):
            if not self.events:
                for status in ("starting", "ready"):
                    self.rpc.messages.put({"method": "mcpServer/startupStatus/updated", "params": {
                        "threadId": "a", "name": "comfy-cloud", "status": status}})
            send(msg, **kwargs)

        self.rpc._send = inject
        self.assertEqual(self.rpc.run_turns({"a": "A"}, timeout=3), {"a": "a"})
        self.assertEqual(self.events.count(("a", "check")), 2)
        self.assertEqual(self.events.count(("a", "sending")), 1)

    def test_late_restart_during_launch_pacing_cannot_use_old_proof(self):
        self.prepare()
        self.rpc.host_permissions = None
        self.states["a"] = [{}, {"runtimeStatus": "failed"}]

        def gate(method, deadline, pump):
            self.rpc.messages.put({"method": "mcpServer/startupStatus/updated",
                                   "params": {"threadId": "a", "name": "comfy-cloud", "status": "failed"}})
            pump(deadline)

        self.rpc.launch_gate = Mock()
        self.rpc.launch_gate.wait.side_effect = gate
        with self.assertRaisesRegex(PeerRPCError, "comfy-cloud"):
            self.rpc.run_turns({"a": "A"}, timeout=2)
        self.assertEqual(self.events, [("a", "check"), ("a", "check")])

    def test_restart_while_another_status_is_pending_invalidates_only_the_changed_root(self):
        self.prepare()
        send = self.rpc._send

        def changed(msg, **kw):
            if msg["params"].get("threadId") == "b" and msg["method"] == "mcpServerStatus/list":
                self.rpc.messages.put({"method": "mcpServer/startupStatus/updated", "params": {
                    "threadId": "a", "name": "comfy-cloud", "status": "cancelled"}})
            send(msg, **kw)

        self.rpc._send = changed
        self.rpc.host_permissions = None
        self.states["a"] = [{}, {"runtimeStatus": "failed"}]
        with self.assertRaisesRegex(PeerRPCError, "comfy-cloud"):
            self.rpc.run_turns({"a": "A", "b": "B"}, timeout=2)
        self.assertEqual(self.events.count(("b", "check")), 1)
        self.assertEqual(self.events.count(("a", "check")), 2)
        self.assertFalse(any(s in ("sending", "turn") for _, s in self.events))

    def test_rechecking_one_restart_never_refetches_a_healthy_catalog(self):
        self.prepare()
        self.rpc._mcp_requirements[0]["other"] = {"read"}
        calls = []

        def send(msg, **kwargs):
            name = msg["params"]["serverName"]
            calls.append(name)
            if name == "other":
                self.rpc.messages.put({"method": "mcpServer/startupStatus/updated",
                                       "params": {"threadId": "a", "name": "comfy-cloud", "status": "starting"}})
                self.rpc.messages.put({"method": "mcpServer/startupStatus/updated",
                                       "params": {"threadId": "a", "name": "comfy-cloud", "status": "ready"}})
                if calls.count(name) > 1:
                    self.fail("Fetched a healthy server twice")
            tool = "read" if name == "other" else "get_server_info"
            self.rpc.messages.put({"id": msg["id"], "result": {"data": [{
                "name": name, "runtimeStatus": "connected", "authStatus": "oAuth",
                "tools": {tool: {"name": tool}}}], "nextCursor": None}})

        self.rpc._send = send
        self.rpc._wait_for_mcp({"a": "A"}, time.monotonic() + 5)
        self.assertEqual(calls, ["comfy-cloud", "other", "comfy-cloud"])

    def test_malformed_auth_and_mismatched_descriptor_are_not_proof(self):
        self.prepare()
        for state in ({"authStatus": None}, {"authStatus": "unknown"},
                      {"tools": {"get_server_info": {"name": "different"}}},
                      {"toolsError": "no catalog"}, {"runtimeStatus": None}):
            with self.subTest(state=state):
                self.rpc._mcp_checked.clear()
                self.states["a"] = [state]
                with self.assertRaises(PeerRPCError):
                    self.rpc._wait_for_mcp({"a": "A"}, time.monotonic() + 3)
                self.assertNotIn("a", self.rpc._mcp_checked)

    def test_slow_client_does_not_serialize_other_status_requests(self):
        self.prepare()
        send = self.rpc._send
        held = []
        deadlines = set()

        def delayed(msg, *, deadline):
            self.assertEqual(msg["method"], "mcpServerStatus/list")
            deadlines.add(deadline)
            held.append(msg)
            if len(held) == 2:
                for item in reversed(held):
                    send(item, deadline=deadline)

        self.rpc._send = delayed
        self.rpc._wait_for_mcp({"a": "A", "b": "B"}, time.monotonic() + 2)
        self.assertEqual(self.rpc._mcp_checked, {"a", "b"})
        self.assertEqual(len(deadlines), 1)
        self.assertFalse(self.rpc.responses)

    def test_timeout_cannot_start_a_partial_batch(self):
        self.prepare()
        self.rpc._send = lambda msg, **_: self.events.append(("send", msg["method"]))
        with self.assertRaisesRegex(PeerRPCError, "timed out"):
            self.rpc.run_turns({"a": "A", "b": "B"}, timeout=0.5)
        self.assertFalse(self.rpc._mcp_checked)
        self.assertEqual([s for _, s in self.events], ["mcpServerStatus/list"] * 2)

    def test_bad_explicit_inventory_cannot_silently_downgrade(self):
        for bad in ("[", '["secret"]', '{"comfy_cloud":"write"}', '{"comfy_cloud":[false]}'):
            with self.subTest(bad=bad), patch.dict(os.environ, CODEX_TEAM_PARENT_MCP=bad):
                with self.assertRaises(PeerRPCError):
                    self.prepare()
