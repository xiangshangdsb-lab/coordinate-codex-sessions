"""Exercise V1 root registration and exact-turn evidence without starting a host."""
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from develop_roots import DevelopmentRPC
from peer_permissions import PermissionGrant
from peer_rpc import PeerRPCError


class RootEvidence(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        self.project = self.home / "work"
        self.project.mkdir()
        self.owner, self.root, self.turn = (str(uuid4()) for _ in range(3))
        env = patch.dict(os.environ, CODEX_HOME=str(self.home), CODEX_THREAD_ID=self.owner,
                         CODEX_TEAM_PARENT_TOOLS="", CODEX_TEAM_TEST_RUN="")
        env.start()
        self.addCleanup(env.stop)
        self.profile = {"model": "example", "effort": "medium"}
        self.thread = dict(id=self.root, sessionId=self.root, ephemeral=False, cwd=str(self.project),
                           parentThreadId=None, source="cli", turns=[])
        self.reply = dict(thread=self.thread, sandbox={"type": "readOnly"}, approvalPolicy="on-request",
                          approvalsReviewer="user", activePermissionProfile={"id": ":read-only"},
                          model="example", reasoningEffort="medium", isolatedDynamicTools=False)
        self.rpc = DevelopmentRPC(self.project, codex=sys.executable, team_members=True,
                                  inherit_permissions=True, worker_profile=self.profile)
        self.rpc.catalog = {"example": {"medium"}}
        self.rpc.host_permissions = PermissionGrant(":read-only", "read-only", {"type": "readOnly"},
                                                    "on-request", "user", "coordinator_turn", ["disabled"])
        self.rpc._request = Mock(return_value=self.reply)
        self.rpc.require_root_evidence = True

    def test_indexed_tool_uses_neighbor_offset_without_changing_small_wave_or_shared_schema(self):
        from peer_rpc import PeerRPC
        from review_context import REVIEW_TOOL
        original = json.dumps(REVIEW_TOOL)
        self.rpc.review_enabled = True
        del self.rpc._request
        with patch.object(PeerRPC, "_request", return_value=self.reply) as send:
            for n in (10, 2):
                self.rpc.prepare_wave([{}] * n)
                uid = str(uuid4())
                with patch.dict(self.thread, id=uid, sessionId=uid):
                    self.rpc.start_root()
                params = send.call_args.args[1]
                tool, = [t for t in params["dynamicTools"] if t["name"] == "review_read"]
                if n == 10:
                    fields = tool["inputSchema"]["properties"]
                    self.assertIn("index_sha256", fields["sha256"]["description"])
                    self.assertIn("neighbor", fields["offset"]["description"])
                    self.assertIn("next_offset", fields["offset"]["description"])
                    self.assertNotIn("Start at 0", json.dumps(tool))
                else:
                    self.assertEqual(json.dumps(tool), original)
                self.assertEqual(json.dumps(REVIEW_TOOL), original)

    def test_preflight_checks_last_profile_before_any_start_and_reuses_catalog(self):
        self.rpc.catalog = None
        tasks = [{} for _ in range(10)]
        tasks[-1] = {"profile": {"model": "other", "effort": "low"}}
        self.rpc._request.return_value = {
            "data": [dict(id="example", model="example", supportedReasoningEfforts=[dict(reasoningEffort="medium")])]}
        with self.assertRaisesRegex(ValueError, "advertise"):
            self.rpc.prepare_wave(tasks)
        self.assertFalse(self.rpc.roots)
        self.assertEqual([c.args[0] for c in self.rpc._request.call_args_list], ["model/list"])
        tasks[-1] = {}
        self.rpc.prepare_wave(tasks)
        self.assertTrue(self.rpc.require_root_evidence)
        self.rpc._request.return_value = self.reply
        self.rpc.start_root()
        self.assertEqual([c.args[0] for c in self.rpc._request.call_args_list], ["model/list", "thread/start"])

    def test_large_preflight_no_standalone_permission_probe_and_no_unverified_plugins(self):
        tasks = [{} for _ in range(9)]
        self.rpc.host_permissions = None
        for owner in ("", "invalid"):
            with self.subTest(owner=owner), patch.dict(os.environ, CODEX_THREAD_ID=owner):
                with self.assertRaises(PeerRPCError):
                    self.rpc.prepare_wave(tasks)
        self.rpc._request.assert_not_called()
        for source, plugins in (("project_config", []), ("coordinator_turn", None)):
            self.rpc.host_permissions = PermissionGrant(":read-only", "read-only", {"type": "readOnly"},
                                                        "on-request", "user", source, plugins)
            with self.subTest(source=source), self.assertRaises(PeerRPCError):
                self.rpc.prepare_wave(tasks)
        self.rpc._request.assert_not_called()
        self.rpc.host_permissions = None
        with patch.dict(os.environ, CODEX_THREAD_ID=""):
            self.rpc.prepare_wave(tasks[:8])
        self.assertFalse(self.rpc.require_root_evidence)
        self.rpc._request.assert_not_called()

    def rejected(self, *, resume=False):
        with self.assertRaises(PeerRPCError):
            if resume:
                self.rpc.resume_root(self.root)
            else:
                self.rpc.start_root(title="Not assigned")
        self.assertFalse(self.rpc.roots)
        self.assertFalse(self.rpc.root_evidence)
        self.assertTrue(all(c.args[0] in ("thread/start", "thread/resume")
                            for c in self.rpc._request.call_args_list))

    def test_start_and_cold_resume_keep_evidence_separate_from_fixed_workers(self):
        self.thread["preview"] = "private-prompt"
        self.assertEqual(self.rpc.start_root(), self.root)
        evidence = self.rpc.root_evidence[self.root]
        self.assertTrue(evidence["parentless"])
        self.assertTrue(evidence["workspace_match"])
        self.assertTrue(evidence["coordinator_grant"])
        self.assertIs(evidence["isolated_dynamic_tools"], False)
        self.assertNotIn("private-prompt", json.dumps(evidence))
        self.assertNotIn("parentless", self.rpc.permissions[self.root])
        self.thread["turns"] = [{"id": self.turn}]
        self.assertEqual(self.rpc.resume_root(self.root), self.root)
        self.assertEqual([c.args[0] for c in self.rpc._request.call_args_list],
                         ["thread/start", "thread/resume"])

    def test_first_registration_cannot_reuse_a_root_or_preexisting_history(self):
        with patch.dict(self.thread, turns=[{"id": self.turn}]):
            self.rejected()
        self.rpc.start_root()
        with self.assertRaises(PeerRPCError):
            self.rpc.start_root()

    def test_explicit_conflicts_are_rejected_even_for_small_batches(self):
        self.rpc.require_root_evidence = False
        for changes in (dict(parentThreadId=self.owner), dict(parentThreadId=""),
                        dict(id=self.owner, sessionId=self.owner), dict(sessionId=self.owner),
                        dict(source={"subAgent": {"threadSpawn": {"parentThreadId": self.owner}}}),
                        dict(source={"subagent": {"thread_spawn": {}}}), dict(source="subAgent"),
                        dict(agentPath="/root/child"), dict(forkedFromId=self.owner),
                        dict(agentNickname="Helper"), dict(agentRole="reviewer"), dict(attachedToThreadId=self.owner),
                        dict(threadId=self.owner), dict(ephemeral=True), dict(cwd="."), dict(cwd=None),
                        dict(cwd=str(self.home)), dict(isolatedDynamicTools=True)):
            with self.subTest(changes=changes), patch.dict(self.thread, changes):
                self.rejected()
        with patch.dict(os.environ, CODEX_THREAD_ID=self.root.upper()):
            self.rejected()
        with patch.dict(self.reply, cwd=str(self.home)):
            self.rejected()

    def test_resume_checks_parent_and_workspace_before_restoring_titles(self):
        for changes in (dict(parentThreadId=self.owner), dict(cwd=str(self.home)),
                        dict(id=self.owner, sessionId=self.owner)):
            with self.subTest(changes=changes), patch.dict(self.thread, changes):
                self.rejected(resume=True)

    def test_optional_fields_on_start_and_resume_follow_the_app_server_contract(self):
        del self.thread["parentThreadId"], self.reply["isolatedDynamicTools"]
        self.reply["cwd"] = str(self.project)
        for source in ("cli", "vscode", "exec", "appServer"):
            with self.subTest(source=source):
                self.thread["source"] = source
                self.assertEqual(self.rpc.start_root() if not self.rpc.roots else self.rpc.resume_root(self.root),
                                 self.root)
                evidence = self.rpc.root_evidence[self.root]
                self.assertIsNone(evidence["isolated_dynamic_tools"])
                self.assertIsNone(evidence["parentless"])
                self.assertEqual(evidence["root_source"], source)

    def test_missing_parent_evidence_needs_a_recognized_root_source_in_large_waves(self):
        with patch.dict(self.thread, {}):
            del self.thread["cwd"]
            self.rejected()
        del self.thread["parentThreadId"]
        for source in ("unknown", {"custom": "other"}, None):
            with self.subTest(source=source), patch.dict(self.thread, source=source):
                self.rejected()
        del self.thread["source"]
        self.rejected()
        self.rpc.require_root_evidence = False
        del self.thread["cwd"], self.reply["isolatedDynamicTools"]
        self.rpc.start_root()
        evidence = self.rpc.root_evidence[self.root]
        for key in ("parentless", "workspace_match", "isolated_dynamic_tools"):
            self.assertIsNone(evidence[key])

    def test_strict_requires_a_coordinator_and_preserves_the_original_grant(self):
        with patch.dict(os.environ, CODEX_THREAD_ID=""):
            self.rejected()
        with patch.object(self.rpc, "host_permissions",
                          PermissionGrant(":read-only", "read-only", {"type": "readOnly"},
                                          "on-request", "user", "project_config")):
            self.rejected()
        for changes in (dict(sandbox={"type": "dangerFullAccess"}), dict(approvalsReviewer="auto_review"),
                        dict(approvalPolicy="never"), dict(reasoningEffort="low"), dict(model="other"),
                        dict(isolatedDynamicTools=True), dict(isolatedDynamicTools=0)):
            with self.subTest(changes=changes), patch.dict(self.reply, changes):
                self.rejected()

    @unittest.skipUnless(os.name == "nt", "Windows verbatim paths")
    def test_windows_verbatim_workspace(self):
        self.thread["cwd"] = "\\\\?\\" + str(self.project)
        self.assertEqual(self.rpc.start_root(), self.root)

    def test_ten_independent_roots_verify_each_profile_without_usage_or_extra_requests(self):
        self.rpc.catalog["other"] = {"low"}
        self.rpc.prepare_wave([{"profile": {"model": "other", "effort": "low"}} if n % 2 else {}
                               for n in range(10)])
        sessions = self.home / "sessions"
        sessions.mkdir()
        self.assertIsNone(self.rpc.usage)
        for index in range(10):
            uid = str(uuid4())
            choice = self.profile if index % 2 == 0 else dict(model="other", effort="low")
            with patch.dict(self.thread, id=uid, sessionId=uid), patch.dict(
                    self.reply, model=choice["model"], reasoningEffort=choice["effort"]):
                self.assertEqual(self.rpc.start_root(profile=choice), uid)
        self.assertEqual(len(self.rpc.root_evidence), 10)
        self.assertEqual(self.rpc._request.call_count, 10)
        for uid, profile in self.rpc.profiles.items():
            path = sessions / (uid + ".jsonl")
            context = dict(model=profile["model"], effort=profile["effort"], turn_id=self.turn,
                           sandbox_policy={"type": "read-only"}, active_permission_profile={"id": ":read-only"},
                           approval_policy="on-request", approvals_reviewer="user", disabled_plugin_ids=["disabled"])
            path.write_text(json.dumps(dict(type="session_meta", payload={"id": uid})) + "\n"
                            + json.dumps(dict(type="turn_context", payload=context)), encoding="utf-8")
            self.assertTrue(self.rpc._check_rollout_permissions((uid, self.turn), path, time.monotonic() + 5))
            self.assertEqual(self.rpc.permissions[uid]["last_verified_turn_id"], self.turn)
        self.assertEqual(self.rpc._request.call_count, 10)

    def test_exact_turn_model_and_grant_share_the_usage_read(self):
        self.rpc.start_root()
        path = self.home / "sessions" / "run.jsonl"
        path.parent.mkdir()
        context = dict(self.profile, turn_id=self.turn, sandbox_policy={"type": "read-only"},
                       active_permission_profile={"id": ":read-only"}, approval_policy="on-request",
                       approvals_reviewer="user", disabled_plugin_ids=["disabled"])
        self.rpc.local_usage = True
        self.rpc.usage = Mock()
        original = Path.open
        reads = []

        def track(file, *args, **kwargs):
            reads.append(file)
            return original(file, *args, **kwargs)

        def check(*rows):
            records = [{"type": "session_meta", "payload": {"id": self.root}},
                       {"type": "token_usage_record", "payload": dict(
                           thread_id=self.root, turn_id=self.turn, response_id="r1",
                           usage=dict(input_tokens=4, output_tokens=1, total_tokens=5,
                                      cached_input_tokens=0, reasoning_output_tokens=0))}]
            records.extend({"type": "turn_context", "payload": row} for row in rows)
            path.write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")
            with patch.object(Path, "open", track):
                return self.rpc._check_rollout_permissions((self.root, self.turn), path, time.monotonic() + 5)

        other = dict(context, turn_id=str(uuid4()), model="other")
        self.assertFalse(check(other))
        for change in (dict(effort="low"), dict(model="other"), dict(effort=None),
                       dict(approval_policy="never"), dict(disabled_plugin_ids=[])):
            with self.subTest(change=change), self.assertRaises(PeerRPCError):
                check(context, dict(context, **change), other)
        self.rpc.usage.record_rollout.assert_not_called()
        self.assertNotIn("last_verified_turn_id", self.rpc.permissions[self.root])
        reads.clear()
        self.assertTrue(check(dict(context, model="old"), context, other))
        self.assertEqual(reads, [path])
        self.rpc.usage.record_rollout.assert_called_once()
        self.assertEqual(len(self.rpc.usage.record_rollout.call_args.args[2].samples), 1)
