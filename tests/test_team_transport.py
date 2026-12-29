"""Per-root schemas and the default V1 directory list on the real RPC boundary."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import auto_run
from peer_files import SPEC
from peer_rpc import PeerRPC, PeerRPCError


class TeamTransport(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.rpc = self.transport()
        self.rpc.roots.update(("a", "b"))

    def transport(self, managed=True):
        rpc = PeerRPC(self.root, codex=sys.executable, team_members=managed, inherit_permissions=managed)
        self.addCleanup(rpc.close)
        return rpc

    def test_each_start_gets_its_own_schema_even_when_acks_are_reversed(self):
        requested = {"a": auto_run.WORK_SCHEMA, "b": auto_run.REVIEW_SCHEMA}
        for i, actor in [(2, "b"), (1, "a")]:
            turn = dict(id="same-turn-id", status="completed", items=[
                dict(type="agentMessage", phase="final_answer", text="answer " + actor)])
            self.rpc.messages.put(dict(method="turn/completed", params=dict(threadId=actor, turn=turn)))
            self.rpc.messages.put(dict(id=i, result=dict(threadId=actor, turn=dict(id=turn["id"]))))
        with patch.object(self.rpc, "_send") as send:
            result = self.rpc.run_turns({"a": "work", "b": "review"}, timeout=3, output_schemas=requested)
        self.assertEqual(result, {"a": "answer a", "b": "answer b"})
        sent = [c.args[0]["params"] for c in send.call_args_list if c.args[0].get("method") == "turn/start"]
        self.assertEqual([s["threadId"] for s in sent], ["a", "b"])
        self.assertEqual({s["threadId"]: s["outputSchema"] for s in sent}, requested)

    def test_invalid_schema_map_never_sends_a_partial_batch(self):
        for mapping in (None, [], {}, {"a": {}}, {"a": {}, "b": None}, {"a": {}, "b": {}, "extra": {}}):
            kwargs = dict(output_schemas=mapping)
            if mapping is None:
                kwargs.update(output_schema=auto_run.WORK_SCHEMA, output_schemas={"a": {}, "b": {}})
            with self.subTest(keys=str(mapping)), patch.object(self.rpc, "_send") as send:
                with self.assertRaises((ValueError, PeerRPCError)):
                    self.rpc.run_turns({"a": "one", "b": "two"}, timeout=1, **kwargs)
                send.assert_not_called()

    def test_only_managed_list_can_omit_path(self):
        (self.root / "a").write_text("ok")
        (self.root / "b").mkdir()
        self.rpc.working_roots.add("a")
        def call(arguments, *, rpc=self.rpc, actor="a", tool="workspace_list", namespace=None):
            return rpc._tool_response(dict(threadId=actor, tool=tool, arguments=arguments, namespace=namespace))
        self.assertTrue(call({})["success"])
        self.assertEqual(call({}), call({"path": "."}))
        entry = json.loads(call({"offset": 1, "limit": 1})["contentItems"][0]["text"])
        self.assertEqual(entry["path"], ".")
        self.assertEqual(entry["entries"], [{"name": "b", "type": "directory"}])
        for args in (None, [], {"path": ""}, {"path": None}, {"path": ".."}, {"path": "../sibling"},
                     {"path": False}, {"limit": 0}, {"offset": -1}, {"directory": "unrelated"}):
            with self.subTest(args=args):
                self.assertFalse(call(args)["success"])
        self.assertFalse(call({}, actor="b")["success"])
        self.assertFalse(call({}, namespace="external")["success"])
        self.assertFalse(call({}, tool="workspace_read")["success"])
        other = self.transport(False)
        other.working_roots.add("a")
        self.assertFalse(call({}, rpc=other)["success"])

    @patch.dict(os.environ, {"CODEX_TEAM_TEST_RUN": ""})
    def test_published_list_schema_and_runtime_agree_without_changing_shared_tools(self):
        initial = json.dumps(SPEC)
        uid = str(uuid4())
        with patch.object(self.rpc, "_profile", return_value=None), patch.object(
                self.rpc, "_permissions", return_value={}), patch.object(self.rpc, "_request", return_value={
                    "thread": {"id": uid, "sessionId": uid, "ephemeral": False}}) as request:
            self.rpc.start_root()
        specs = {row["name"]: row["inputSchema"] for row in request.call_args.args[1]["dynamicTools"]}
        self.assertNotIn("path", specs["workspace_list"].get("required", []))
        self.assertIn("path", specs["workspace_read"]["required"])
        self.assertEqual(json.dumps(SPEC), initial)
        self.assertTrue(all("path" in row["inputSchema"]["required"] for row in SPEC))

    def test_disabled_transport_or_unknown_root_rejects_per_root_formats_before_send(self):
        for kwargs in (dict(team_members=False), dict(team_members=True, inherit_permissions=False),
                       dict(team_members=True, inherit_permissions=True, register_v1_roots=False),
                       dict(team_members=True, host_mode="dsh")):
            with self.subTest(mode=kwargs):
                rpc = PeerRPC(self.root, codex=sys.executable, **kwargs)
                self.addCleanup(rpc.close)
                self.assertFalse(rpc.supports_mixed_schemas)
                rpc.roots.update(("a", "b"))
                with patch.object(rpc, "_send") as send:
                    with self.assertRaises((ValueError, PeerRPCError)):
                        rpc.run_turns({"a": "one", "b": "two"}, timeout=1,
                                      output_schemas={"a": {}, "b": {}})
                    send.assert_not_called()
        with patch.object(self.rpc, "_send") as send:
            with self.assertRaises((ValueError, PeerRPCError)):
                self.rpc.run_turns({"a": "one", "missing": "two"}, timeout=1,
                                   output_schemas={"a": {}, "missing": {}})
            send.assert_not_called()

    def test_omitted_path_cannot_follow_a_replaced_project(self):
        owner = self.root / "project"
        owner.mkdir()
        rpc = PeerRPC(owner, codex=sys.executable, team_members=True, inherit_permissions=True)
        self.addCleanup(rpc.close)
        rpc.working_roots.add("a")
        params = dict(threadId="a", tool="workspace_list", arguments={})
        self.assertTrue(rpc._tool_response(params)["success"])
        owner.rename(self.root / "old")
        owner.mkdir()
        (owner / "foreign").write_bytes(b"outside")
        response = rpc._tool_response(params)
        self.assertFalse(response["success"])
        self.assertNotIn("foreign", json.dumps(response))

    def test_resume_keeps_old_dynamic_tools_and_explicit_root_arguments(self):
        uid = str(uuid4())
        with patch.object(self.rpc, "_profile", return_value=None), patch.object(
                self.rpc, "_permissions", return_value={}), patch.object(self.rpc, "_request", return_value={
                    "thread": {"id": uid, "sessionId": uid, "ephemeral": False}}) as request:
            self.assertEqual(self.rpc.resume_root(uid), uid)
        self.assertEqual(request.call_args.args[0], "thread/resume")
        self.assertNotIn("dynamicTools", request.call_args.args[1])
        self.rpc.working_roots.add(uid)
        original = {"path": "."}
        response = self.rpc._tool_response(dict(threadId=uid, tool="workspace_list", arguments=original))
        self.assertTrue(response["success"])
        self.assertEqual(original, {"path": "."})
