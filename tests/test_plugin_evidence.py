"""Turn evidence must isolate malformed plugin lists and conflicting sandbox aliases."""

from copy import deepcopy
import os
from pathlib import Path
import sys
from unittest.mock import patch

from test_permission_evidence import PermissionFixture
from peer_permissions import PermissionGrant, effective_grant
from peer_rpc import PeerRPC, PeerRPCError


class ParentToolEvidence(PermissionFixture):
    plugin = "codex-app-tools@openai-bundled"
    observed = '["mcp__codex_app__write","mcp__codex_app__read","mcp__codex_app__search"]'

    def delta(self, *, tools=observed, server=None, enabled=True, disabled=(), features=None,
              team=True, inherit=True, host_mode=None, context=True, cached=False, **environment):
        config = {"sandbox_mode": "read-only", "features": features or {}, "plugins": {
            self.plugin: {"enabled": enabled, "mcp_servers": {"codex_app": server or {}}},
            "external@vendor": {"enabled": True, "mcp_servers": {"other": {"enabled": True}}},
        }}
        original = deepcopy(config)
        env = dict(CODEX_THREAD_ID="77777777-7777-4777-8777-777777777777",
                   CODEX_INTERNAL_ORIGINATOR_OVERRIDE="Codex Desktop",
                   CODEX_APP_TOOLS_PIPE_PATH="mock-pipe", CODEX_TEAM_PARENT_TOOLS=tools)
        env.update(environment)
        turn = dict(self.context, disabled_plugin_ids=list(disabled)) if context else None

        def request(method, params, *args, **kwargs):
            self.assertEqual(method, "config/read")
            return {"config": config}

        with patch.dict(os.environ, clear=False), patch("peer_permissions._current_context", return_value=turn):
            os.environ.pop("CODEX_PERMISSION_PROFILE", None)
            for key, value in env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            rpc = PeerRPC(self.home, codex=sys.executable, team_members=team,
                          inherit_permissions=inherit, host_mode=host_mode)
            self.addCleanup(rpc.close)
            if cached:
                rpc.host_permissions = PermissionGrant(None, "read-only", {"type": "readOnly"},
                                                       "never", "user", "project_config", [])
            rpc._request = request
            params = rpc._permissions({"model": "gpt-6.3-astra", "effort": "low"})
        self.assertEqual(config, original)
        delta = params["config"]
        self.assertEqual(delta["model_reasoning_effort"], "low")
        self.assertNotIn("external@vendor", delta.get("plugins", {}))
        return delta

    def test_observation_respects_allowlist_and_denials(self):
        delta = self.delta(server={"enabled_tools": ["read", "write", "unseen"],
                                   "disabled_tools": ["write"]})
        server = delta.get("plugins", {}).get(self.plugin, {}).get("mcp_servers", {}).get("codex_app", {})
        self.assertIs(server.get("enabled"), True)
        self.assertEqual(server["enabled_tools"], ["read"])

    def test_plugin_and_server_denials(self):
        for options in ({"enabled": False}, {"server": {"enabled": False}},
                        {"disabled": [self.plugin]}, {"server": {"enabled_tools": []}},
                        {"server": {"enabled_tools": ["unseen"]}},
                        {"server": {"disabled_tools": ["read", "write", "search"]}}):
            with self.subTest(options=options):
                self.assertNotIn(self.plugin, self.delta(**options).get("plugins", {}))

    def test_explicit_plugin_feature_and_server_policy_are_respected(self):
        self.assertNotIn(self.plugin, self.delta(features={"plugins": False}).get("plugins", {}))
        self.assertNotIn(self.plugin, self.delta(disabled=["codex-app-tools"]).get("plugins", {}))
        # A server can have a per-tool approval policy without denying all tools.
        policy = {"default_tools_approval_mode": "prompt", "tools": {"read": {"approval_mode": "prompt"}},
                  "enabled_tools": ["read", "confirm"], "disabled_tools": ["write"]}
        delta = self.delta(server=policy)
        server = delta.get("plugins", {}).get(self.plugin, {}).get("mcp_servers", {}).get("codex_app", {})
        self.assertEqual(server.get("enabled_tools"), ["read"])
        self.assertNotIn("default_tools_approval_mode", server)
        self.assertNotIn("tools", server)

    def test_permission_feature_respects_explicit_false(self):
        tools = '["permissions__request_permissions"]'
        delta = self.delta(tools=tools, features={"request_permissions_tool": False})
        self.assertNotIn("request_permissions_tool", delta.get("features", {}))
        self.assertIs(self.delta(tools=tools).get("features", {}).get("request_permissions_tool"), True)

    def test_unverified_tool_sources_do_not_inject_config(self):
        tools = '["mcp__codex_app__read","permissions__request_permissions"]'
        for options in ({"CODEX_INTERNAL_ORIGINATOR_OVERRIDE": "CLI"}, {"CODEX_THREAD_ID": None},
                        {"CODEX_APP_TOOLS_PIPE_PATH": ""}, {"host_mode": "read-only"},
                        {"cached": True}, {"team": False}, {"inherit": False}, {"team": False, "inherit": False},
                        {"context": False, "CODEX_THREAD_ID": None}):
            with self.subTest(options=options):
                self.assertEqual(self.delta(tools=tools, **options), {"model_reasoning_effort": "low"})
        with self.assertRaisesRegex(PeerRPCError, "Cannot verify"):
            self.delta(tools=tools, context=False)

    def test_missing_or_invalid_observations_do_not_inject_config(self):
        for tools in (None, "", "[]", "[", '{"mcp__codex_app__read":true}', '"mcp__codex_app__read"',
                      '["mcp__codex_app__read",1]', '["mcp__codex_app__"]', '["mcp__codex_app__Read"]',
                      '["mcp__codex_app__read.all"]', '["mcp__other__read"]', '["permissions__other"]'):
            with self.subTest(tools=tools):
                self.assertEqual(self.delta(tools=tools), {"model_reasoning_effort": "low"})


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
