"""Turn evidence must isolate malformed plugin lists and conflicting sandbox aliases."""

from copy import deepcopy
from pathlib import Path
import sys
from unittest.mock import patch

from test_permission_evidence import PermissionFixture
from peer_permissions import PermissionGrant, effective_grant
from peer_rpc import PeerRPC


class PluginEvidence(PermissionFixture):
    def check_batch(self, required, fields, *, reject=False):
        report = deepcopy(self.context)
        if "sandbox_policy" in fields:
            policy = report["sandbox_policy"]
            del policy["network_access"]
            policy.update(fields["sandbox_policy"])
        else:
            report.update(fields)
        if reject:
            reason = "networkAccess" if "sandbox_policy" in fields else "disabled_plugin_ids"
            self.check_unverified(report, reason, disabled_plugins=required)
        else:
            replies = self.run_report(report, disabled_plugins=required)
            self.assertEqual(replies, {root: name + " answer" for name, root in self.ids.items()})
            self.assertEqual(self.rpc.permissions[self.ids["reported"]]["last_verified_turn_id"], "reported-turn")

    def test_malformed_plugin_lists_are_isolated(self):
        for required in ([], ["alpha"]):
            for value in (dict.fromkeys(required, True), "", None, 7, ["alpha", 1]):
                with self.subTest(required=required, value=value):
                    self.check_batch(required, {"disabled_plugin_ids": value}, reject=True)

    def test_compatible_plugin_records(self):
        self.check_batch(None, {})
        self.check_batch([], {})
        self.check_batch(["alpha", "beta"], {"disabled_plugin_ids": ["beta", "alpha"]})
        self.check_batch(None, {"disabled_plugin_ids": ["legacy"]})

    def test_network_aliases_must_agree_in_either_order(self):
        for first, last in (("network_access", "networkAccess"), ("networkAccess", "network_access")):
            for conflict in (False, True):
                with self.subTest(first=first, conflict=conflict):
                    policy = {first: conflict, last: False}
                    self.check_batch([], {"sandbox_policy": policy}, reject=conflict)

    def test_omitted_coordinator_defaults_still_constrain_workspace_grant(self):
        grant = PermissionGrant(None, "workspace-write", {"type": "workspaceWrite"},
                                "never", "user", "coordinator_turn")
        expected = {"sandbox": {"type": "workspaceWrite"}, "approvalPolicy": "never",
                    "approvalsReviewer": "user"}
        grant.verify(expected)
        for field, value in (("networkAccess", True), ("writableRoots", [str(Path.cwd())]),
                             ("excludeTmpdirEnvVar", True), ("excludeSlashTmp", 0)):
            with self.subTest(field=field), self.assertRaises(ValueError):
                grant.verify({**expected, "sandbox": {**expected["sandbox"], field: value}})

    def test_coordinator_cannot_send_a_malformed_plugin_configuration(self):
        context = {"sandbox_policy": {"type": "danger-full-access"}, "approval_policy": "never",
                   "approvals_reviewer": "user", "disabled_plugin_ids": {"unexpected": True}}
        with patch("peer_permissions._current_context", return_value=context), self.assertRaises(ValueError):
            effective_grant(None, Path.cwd(), None, 10, lambda read, *args: read())

    def test_conflicting_primary_and_legacy_sandbox_must_not_certify_a_root(self):
        grant = PermissionGrant(None, "workspace-write", {"type": "workspaceWrite"},
                                "never", "user", "coordinator_turn")
        report = {"sandbox": {"type": "workspaceWrite"}, "approvalPolicy": "never",
                  "approvalsReviewer": "user"}
        grant.verify({**report, "sandboxPolicy": {"type": "workspace-write", "network_access": False}})
        for alias in ({"type": "dangerFullAccess"}, {"type": "workspaceWrite", "networkAccess": True},
                      {"type": "workspaceWrite", "networkAccess": 0}, [], "", False):
            with self.subTest(alias=alias), self.assertRaises(ValueError):
                grant.verify({**report, "sandboxPolicy": alias})

    def test_legacy_root_permission_report_uses_the_verified_sandbox(self):
        root = "88888888-8888-4888-8888-888888888888"
        for fields in ({}, {"sandbox": None}):
            with self.subTest(fields=fields):
                rpc = PeerRPC(Path.cwd(), codex=sys.executable, team_members=True)
                self.addCleanup(rpc.close)
                rpc.host_permissions = PermissionGrant(
                    None, "danger-full-access", {"type": "dangerFullAccess"}, "never", "user", "test")
                rpc._register_root({**fields, "thread": {"id": root, "sessionId": root, "ephemeral": False},
                                    "sandboxPolicy": {"type": "danger-full-access"},
                                    "approvalPolicy": "never", "approvalsReviewer": "user"})
                self.assertEqual(rpc.permissions[root]["sandbox"], "dangerFullAccess")
