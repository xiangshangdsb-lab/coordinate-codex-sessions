"""Permission negotiation at the managed Codex protocol boundary."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from threading import Thread
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from peer_rpc import PeerRPC, PeerRPCError


PARENT = "11111111-1111-4111-8111-111111111111"
PEER = "22222222-2222-4222-8222-222222222222"
TURN = "33333333-3333-4333-8333-333333333333"
FULL = {"type": "dangerFullAccess"}
READ_ONLY = {"type": "readOnly", "networkAccess": False}
FULL_CONTEXT = {
    "turn_id": TURN, "sandbox_policy": {"type": "danger-full-access"},
    "approval_policy": "on-request", "approvals_reviewer": "user",
    "active_permission_profile": {"id": ":danger-full-access"},
}


def rollout(path, root, context):
    path.parent.mkdir(parents=True, exist_ok=True)
    records = [{"type": "session_meta", "payload": {"id": root}},
               {"type": "turn_context", "payload": context}]
    path.write_text("\n".join(json.dumps(row) for row in records), encoding="utf-8")


class PermissionHost(PeerRPC):
    """Protocol double with independently configurable actual host grants."""

    def __init__(self, directory, **kwargs):
        super().__init__(directory, codex=sys.executable, team_members=True, inherit_permissions=True, **kwargs)
        self.calls = []
        self.root_sandbox = FULL
        self.turn_context = FULL_CONTEXT
        self.delay_turn_context = False
        self.cold_prefixed_path = False
        self.config = {"sandbox_mode": "danger-full-access", "approval_policy": "on-request"}
        self.path = directory / "sessions" / (PEER + ".jsonl")

    def _request(self, method, params, **kwargs):
        self.calls.append((method, params))
        if method == "config/read":
            return {"config": self.config}
        if method == "thread/start" and params.get("ephemeral"):
            return {"thread": {"ephemeral": True}, "sandbox": READ_ONLY, "approvalPolicy": "on-request",
                    "approvalsReviewer": "user", "activePermissionProfile": {"id": ":read-only"}}
        if method in {"thread/start", "thread/resume"}:
            active = ":danger-full-access" if self.root_sandbox == FULL else ":read-only"
            if self.root_sandbox.get("type") == "workspaceWrite":
                active = ":workspace"
            path = ("\\\\?\\" if method == "thread/resume" and self.cold_prefixed_path else "") + str(self.path)
            return {"thread": {"id": PEER, "sessionId": PEER, "ephemeral": False, "path": path, "name": "Peer"},
                    "sandbox": self.root_sandbox, "activePermissionProfile": {"id": active},
                    "approvalPolicy": "on-request", "approvalsReviewer": "user"}
        return {}

    def _submit(self, method, params, *, deadline):
        self.calls.append((method, params))
        turn = TURN if not self.request_id else "44444444-4444-4444-8444-444444444444"
        context = {**self.turn_context, "turn_id": turn}
        if self.delay_turn_context:
            def flush():
                time.sleep(0.15)
                rollout(self.path, PEER, context)

            writer = Thread(target=flush)
            writer.start()
        else:
            rollout(self.path, PEER, context)
        key = (PEER, turn)
        self.finished_turns[key] = {"id": turn, "status": "completed", "items": []}
        self.agent_outputs[key] = [{"type": "agentMessage", "phase": "final_answer", "text": "done"}]
        self.request_id += 1
        self.messages.put({"id": self.request_id, "result": {"turn": self.finished_turns[key]}})
        return self.request_id


class HostPermissionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        override = patch.dict(os.environ, {"CODEX_HOME": str(self.home), "CODEX_SQLITE_HOME": str(self.home),
                                           "CODEX_THREAD_ID": "", "CODEX_PERMISSION_PROFILE": ""})
        override.start()
        self.addCleanup(override.stop)

    def test_full_grant_is_explicit_on_start_resume_and_each_turn(self):
        rpc = PermissionHost(self.home)
        root = rpc.start_root()
        self.assertEqual(rpc.resume_root(root), root)
        self.assertEqual(rpc.run_turns({root: "do the task"}), {root: "done"})
        self.assertEqual(rpc.run_turns({root: "check independently"}), {root: "done"})
        grants = [p for m, p in rpc.calls if m in {"thread/start", "thread/resume", "turn/start"}]
        self.assertEqual(len(grants), 4)
        for params in grants:
            self.assertEqual(params.get("permissions"), ":danger-full-access")
            self.assertEqual(params.get("approvalPolicy"), "on-request")
            self.assertEqual(params.get("approvalsReviewer"), "user")
            self.assertNotIn("sandbox", params)
            self.assertNotIn("sandboxPolicy", params)

    def test_coordinator_workspace_roots_on_start_resume_and_turn(self):
        extra = str(self.home / "shared")
        policy = {"type": "workspace-write", "writable_roots": [extra], "network_access": False,
                  "exclude_tmpdir_env_var": False, "exclude_slash_tmp": False}
        context = {**FULL_CONTEXT, "sandbox_policy": policy, "active_permission_profile": {"id": ":workspace"}}
        grant = {"type": "workspaceWrite", "writableRoots": [extra], "networkAccess": False,
                 "excludeTmpdirEnvVar": False, "excludeSlashTmp": False}
        with patch("peer_permissions._current_context", return_value=context):
            rpc = PermissionHost(self.home)
            rpc.root_sandbox, rpc.turn_context = grant, context
            root = rpc.start_root()
            rpc.resume_root(root)
            self.assertEqual(rpc.run_turns({root: "check"}), {root: "done"})
            self.assertEqual([m for m, _ in rpc.calls], ["thread/start", "thread/resume", "turn/start"])
            for method, params in rpc.calls:
                self.assertEqual(params.get("runtimeWorkspaceRoots"), [str(self.home), extra], method)
                self.assertEqual(params["permissions"], ":workspace")
            for field, value in (("writableRoots", []), ("writableRoots", [extra, str(self.home.parent)]),
                                 ("networkAccess", True), ("excludeTmpdirEnvVar", True)):
                with self.subTest(field=field, value=value):
                    rpc.root_sandbox = {**grant, field: value}
                    with self.assertRaisesRegex(PeerRPCError, field):
                        rpc.resume_root(root)

    def test_root_reported_read_only_does_not_satisfy_full_access(self):
        rpc = PermissionHost(self.home)
        rpc.root_sandbox = READ_ONLY
        with self.assertRaisesRegex(PeerRPCError, "dangerFullAccess.*readOnly"):
            rpc.start_root()
        self.assertFalse(rpc.roots)

    def test_turn_reported_read_only_does_not_satisfy_full_access(self):
        rpc = PermissionHost(self.home)
        root = rpc.start_root()
        rpc.turn_context = {**FULL_CONTEXT, "sandbox_policy": {"type": "read-only"},
                            "active_permission_profile": {"id": ":read-only"}}
        with self.assertRaisesRegex(PeerRPCError, "dangerFullAccess.*readOnly"):
            rpc.run_turns({root: "must have full access"})

    def test_exact_parent_turn_overrides_project_default_without_elevating(self):
        context = {**FULL_CONTEXT, "sandbox_policy": {"type": "read-only", "network_access": False},
                   "active_permission_profile": {"id": ":read-only"}, "approval_policy": "never"}
        path = self.home / "sessions" / (PARENT + ".jsonl")
        rollout(path, PARENT, context)
        with closing(sqlite3.connect(self.home / "state_5.sqlite")) as db, db:
            db.execute("create table threads(id text primary key, rollout_path text)")
            db.execute("insert into threads values (?, ?)", (PARENT, str(path)))
        with patch.dict(os.environ, {"CODEX_THREAD_ID": PARENT, "CODEX_PERMISSION_PROFILE": ":read-only"}):
            rpc = PermissionHost(self.home)
            with self.assertRaisesRegex(PeerRPCError, "readOnly.*dangerFullAccess"):
                rpc.start_root()
        start = [p for m, p in rpc.calls if m == "thread/start"][0]
        self.assertEqual(start.get("permissions"), ":read-only")
        self.assertEqual(start.get("approvalPolicy"), "never")

    def test_dsh_parent_mode_wins_over_more_permissive_codex_default(self):
        rpc = PermissionHost(self.home, host_mode="read-only")
        rpc.root_sandbox = READ_ONLY
        self.assertEqual(rpc.start_root(), PEER)
        start = [p for m, p in rpc.calls if m == "thread/start"][0]
        self.assertEqual(start.get("sandbox"), "read-only")

    def test_conflicting_parent_profile_cannot_fall_back_to_a_broader_project(self):
        with patch.dict(os.environ, {"CODEX_THREAD_ID": PARENT, "CODEX_PERMISSION_PROFILE": ":read-only"}):
            rpc = PermissionHost(self.home)
            with self.assertRaisesRegex(PeerRPCError, "Cannot verify the current coordinator turn"):
                rpc.start_root()
        self.assertFalse(any(method == "thread/start" for method, _ in rpc.calls))

    def test_dynamic_only_worker_cannot_satisfy_a_full_tool_grant(self):
        for host in (None, "danger-full-access"):
            for action in ("thread/start", "thread/resume"):
                for isolated in (True, 1, "false"):
                    with self.subTest(host=host, action=action, isolated=isolated):
                        rpc = PermissionHost(self.home, host_mode=host)
                        request = rpc._request

                        def limited(method, params, **options):
                            reply = request(method, params, **options)
                            if method == action:
                                reply["isolatedDynamicTools"] = isolated
                            return reply

                        rpc._request = limited
                        with self.assertRaisesRegex(PeerRPCError, "isolatedDynamicTools"):
                            rpc.start_root() if action == "thread/start" else rpc.resume_root(PEER)
                        self.assertFalse(rpc.roots)

    def test_configured_native_features_are_not_overridden(self):
        rpc = PermissionHost(self.home)
        self.assertNotIn("--enable", rpc._cli_options)
        self.assertNotIn("--disable", rpc._cli_options)

    def test_completed_turn_may_arrive_before_context_is_flushed(self):
        rpc = PermissionHost(self.home)
        root = rpc.start_root()
        rpc.delay_turn_context = True
        self.assertEqual(rpc.run_turns({root: "finish"}, timeout=3), {root: "done"})
        self.assertEqual(rpc.permissions[root]["last_verified_turn_id"], TURN)

    def test_standalone_implicit_policy_uses_observed_host_default(self):
        rpc = PermissionHost(self.home)
        rpc.root_sandbox = READ_ONLY
        rpc.config = {}
        self.assertEqual(rpc.start_root(), PEER)
        probe, worker = [params for method, params in rpc.calls if method == "thread/start"]
        self.assertTrue(probe["ephemeral"])
        self.assertFalse(worker["ephemeral"])
        self.assertEqual(worker["permissions"], ":read-only")

    @unittest.skipUnless(os.name == "nt", "Windows App Server can return a verbatim path on resume")
    def test_cold_resume_verifies_actual_turn_at_verbatim_windows_path(self):
        rpc = PermissionHost(self.home)
        rpc.cold_prefixed_path = True
        root = rpc.resume_root(PEER)
        self.assertEqual(rpc.run_turns({root: "complete the cold turn"}, timeout=4), {root: "done"})
        self.assertEqual(rpc.permissions[root]["last_verified_turn_id"], TURN)


if __name__ == "__main__":
    unittest.main()
