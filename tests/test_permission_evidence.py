"""Malformed host JSON cannot certify a peer's effective permission grant."""

from copy import deepcopy
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from peer_permissions import PermissionGrant
from peer_rpc import PeerRPC, PeerRPCError


class PermissionFixture(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        environment = patch.dict(os.environ, CODEX_HOME=str(self.home))
        environment.start()
        self.addCleanup(environment.stop)
        self.approval = {"granular": {"sandbox_approval": True, "rules": False, "mcp_elicitations": False}}
        self.sandbox = {"type": "workspaceWrite", "writableRoots": [str(self.home / "docs")],
                        "networkAccess": False, "excludeTmpdirEnvVar": False, "excludeSlashTmp": False}
        self.context = {
            "sandbox_policy": {"type": "workspace-write", "writable_roots": [str(self.home / "docs")],
                               "network_access": False, "exclude_tmpdir_env_var": False, "exclude_slash_tmp": False},
            "approval_policy": self.approval, "approvals_reviewer": "user",
            "active_permission_profile": {"id": ":workspace"},
        }

    def run_report(self, reported, *, reviewer="user", profile=":workspace", mode="workspace-write",
                   disabled_plugins=None, ledger=None):
        self.rpc = PeerRPC(self.home, codex=sys.executable, team_members=True, register_v1_roots=False,
                           run_directory=ledger)
        self.addCleanup(self.rpc.close)
        self.rpc.host_permissions = PermissionGrant(profile, mode, deepcopy(self.sandbox),
                                                   deepcopy(self.approval), reviewer, "test", disabled_plugins)
        self.ids = {name: str(uuid4()) for name in ("valid", "reported")}
        self.rpc.roots.update(self.ids.values())
        self.rpc.permissions = {root: {} for root in self.ids.values()}
        self.rpc._send = Mock()
        correct = deepcopy(self.context)
        if disabled_plugins is not None:
            correct["disabled_plugin_ids"] = disabled_plugins
        correct["approvals_reviewer"] = reviewer
        correct["active_permission_profile"] = {"id": profile} if profile else None
        for number, (name, context) in enumerate((("valid", correct), ("reported", reported)), 1):
            root = self.ids[name]
            turn_id = name + "-turn"
            path = self.home / "sessions" / (root + ".jsonl")
            path.parent.mkdir(exist_ok=True)
            rows = [{"type": "session_meta", "payload": {"id": root}},
                    {"type": "turn_context", "payload": {**context, "turn_id": turn_id}}]
            if ledger:
                payload = {"thread_id": root, "turn_id": turn_id, "response_id": "private-" + name,
                           "session_id": root, "usage": {"input_tokens": 10, "cached_input_tokens": 4,
                           "output_tokens": 2, "reasoning_output_tokens": 1, "total_tokens": 12}}
                rows.extend([{"type": "token_usage_record", "payload": payload},
                             {"type": "token_usage_record", "payload": dict(
                                 payload, response_id="disputed")},
                             {"type": "token_usage_record", "payload": dict(
                                 payload, response_id="disputed", metadata="turn_context",
                                 usage=dict(payload["usage"], cached_input_tokens=3))},
                             {"type": "token_usage_record", "payload": dict(payload, turn_id="old",
                                                                            response_id="wrong-turn")},
                             {"type": "token_usage_record", "payload": dict(payload, session_id="other",
                                                                            response_id="wrong-session")},
                             {"type": "token_usage_record", "payload": dict(
                                 payload, response_id="bad-cache-write",
                                 usage=dict(payload["usage"], cache_write_input_tokens=False))},
                             {"type": "response_item", "payload": dict(payload, response_id="quoted")}])
            path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
            self.rpc.rollout_paths[root] = str(path)
            self.rpc.messages.put({"id": number, "result": {"turn": {"id": turn_id}}})
            self.rpc.messages.put({"method": "turn/completed", "params": {
                "threadId": root, "turn": {"id": turn_id, "status": "completed", "items": [
                    {"type": "agentMessage", "phase": "final_answer", "text": name + " answer"}]},
            }})
        return self.rpc.run_turns(dict.fromkeys(self.ids.values(), "Inspect"), timeout=5)

    def check_unverified(self, report, reason, **options):
        with self.assertRaises(PeerRPCError) as caught:
            self.run_report(report, **options)
        error = caught.exception
        self.assertEqual(error.completed_replies, {self.ids["valid"]: "valid answer"})
        self.assertEqual(set(error.failed_turns), {self.ids["reported"]})
        self.assertIn(reason, error.failed_turns[self.ids["reported"]])
        self.assertEqual(error.unverified_replies[self.ids["reported"]]["text"], "reported answer")
        self.assertEqual(self.rpc.permissions[self.ids["valid"]]["last_verified_turn_id"], "valid-turn")
        self.assertNotIn("last_verified_turn_id", self.rpc.permissions[self.ids["reported"]])
        self.assertEqual([call.args[0]["method"] for call in self.rpc._send.call_args_list],
                         ["turn/start", "turn/start"])


class PermissionEvidence(PermissionFixture):
    def test_only_explicitly_enabled_verified_local_records_are_counted(self):
        from peer_usage import usage_summary
        for raw, local in (("0", "0"), ("1", "0"), ("0", "1"), ("1", "true"), ("1", "1")):
            with self.subTest(raw=raw, local=local), patch.dict(
                    os.environ, COORDINATE_HOST_USAGE=raw, COORDINATE_ROLLOUT_USAGE=local):
                directory = self.home / (raw + "-" + local)
                directory.mkdir()
                with self.assertRaises(PeerRPCError) as rejected:
                    self.run_report(dict(self.context, approval_policy="never"), ledger=directory)
                self.assertEqual(rejected.exception.completed_replies, {self.ids["valid"]: "valid answer"})
                self.assertIn(self.ids["reported"], rejected.exception.failed_turns)
                summary = usage_summary(directory)
                self.assertEqual(summary["bound_turns"], 2 if raw == "1" else 0)
                if raw == local == "1":
                    self.assertEqual((summary["source"], summary["coverage"]), ("token_usage_record", "partial"))
                    self.assertEqual((summary["responses"], summary["tokens"]["total"]), (1, 12))
                    self.assertEqual(summary["conflicts"], 1)
                    self.assertNotIn(b"private-", (directory / "usage.sqlite3").read_bytes())
                else:
                    self.assertEqual(summary["coverage"], "unknown")
                    self.assertIsNone(summary["tokens"]["total"])
                self.assertIsNone(self.rpc._child_environment().get("COORDINATE_ROLLOUT_USAGE"))

    def test_numeric_sandbox_flags_cannot_verify_as_booleans(self):
        for field, reason in (("network_access", "networkAccess"),
                              ("exclude_tmpdir_env_var", "excludeTmpdirEnvVar"),
                              ("exclude_slash_tmp", "excludeSlashTmp")):
            for value in (0, 0.0):
                with self.subTest(field=field, value=value):
                    report = deepcopy(self.context)
                    report["sandbox_policy"][field] = value
                    self.check_unverified(report, reason)

    def test_nested_numeric_approval_flags_cannot_verify_as_booleans(self):
        for field, value in (("sandbox_approval", 1), ("rules", 0), ("mcp_elicitations", 0.0)):
            with self.subTest(field=field, value=value):
                report = deepcopy(self.context)
                report["approval_policy"]["granular"][field] = value
                self.check_unverified(report, "approval policy")

    def test_writable_roots_require_a_json_array_of_paths(self):
        for roots in ({str(self.home / "docs"): True}, str(self.home / "docs"), [1], None):
            with self.subTest(writable_roots=roots):
                report = deepcopy(self.context)
                report["sandbox_policy"]["writable_roots"] = roots
                self.check_unverified(report, "writableRoots")

    def test_sandbox_requires_an_object_with_a_string_type(self):
        for sandbox in ("workspace-write", ["workspace-write"], True,
                        {"type": ["workspace-write"]}, {"type": {"name": "workspace-write"}}):
            with self.subTest(sandbox=sandbox):
                report = deepcopy(self.context)
                report["sandbox_policy"] = sandbox
                self.check_unverified(report, "sandbox")

    def test_explicit_false_or_empty_reviewer_cannot_certify_user_review(self):
        for value in (False, 0, "", [], {}):
            with self.subTest(reviewer=value):
                report = deepcopy(self.context)
                report["approvals_reviewer"] = value
                self.check_unverified(report, "reviewer")

    def test_existing_defaults_aliases_and_optional_profile_null_still_verify(self):
        report = deepcopy(self.context)
        for field in ("network_access", "exclude_tmpdir_env_var", "exclude_slash_tmp"):
            del report["sandbox_policy"][field]
        report["sandbox_policy"]["writable_roots"] = [str(self.home / "docs" / ".." / "docs"),
                                                       str(self.home / "docs")]
        report["approval_policy"] = {"granular": dict(reversed(list(self.approval["granular"].items())))}
        report["approvals_reviewer"] = "guardian_subagent"
        report["active_permission_profile"] = None
        replies = self.run_report(report, reviewer="auto_review", profile=None)
        self.assertEqual(replies, {self.ids["valid"]: "valid answer", self.ids["reported"]: "reported answer"})
        self.assertEqual(self.rpc.permissions[self.ids["reported"]]["last_verified_turn_id"], "reported-turn")

    def test_external_sandbox_string_network_and_omitted_default_verify(self):
        for network in ("enabled", "restricted", None):
            with self.subTest(network_access=network):
                self.sandbox = {"type": "externalSandbox", "networkAccess": network or "restricted"}
                self.context["sandbox_policy"] = {"type": "external-sandbox", "network_access": network or "restricted"}
                self.context["active_permission_profile"] = {"id": ":custom-external"}
                report = deepcopy(self.context)
                if network is None:
                    del report["sandbox_policy"]["network_access"]
                replies = self.run_report(report, profile=":custom-external", mode="external-sandbox")
                self.assertEqual(replies, {self.ids["valid"]: "valid answer", self.ids["reported"]: "reported answer"})

    def test_omitted_empty_roots_and_sandbox_policy_alias_verify(self):
        sandbox = {**self.sandbox, "writableRoots": []}
        grant = PermissionGrant(None, "workspace-write", sandbox, self.approval, "user", "test")
        observed = {"type": "workspace-write"}
        grant.verify({"sandboxPolicy": observed, "approvalPolicy": self.approval,
                      "approvalsReviewer": "user", "activePermissionProfile": None})
        grant.verify({"sandbox": None, "sandboxPolicy": observed, "approvalPolicy": self.approval,
                      "approvalsReviewer": "user", "activePermissionProfile": None})

    def test_explicit_invalid_primary_sandbox_cannot_fall_back_to_alias(self):
        grant = PermissionGrant(None, "workspace-write", self.sandbox, self.approval, "user", "test")
        for value in (False, 0, "", []):
            with self.subTest(sandbox=value), self.assertRaisesRegex(ValueError, "sandbox"):
                grant.verify({"sandbox": value, "sandboxPolicy": self.sandbox,
                              "approvalPolicy": self.approval, "approvalsReviewer": "user"})


if __name__ == "__main__":
    unittest.main()
