"""No real host, history, account, or credential access in these tests."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import develop
import host_probe as hp
from peer_rpc import PeerRPCError, PeerRPC


class PublicProbe(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        env = patch.dict(os.environ, CODEX_INTERNAL_ORIGINATOR_OVERRIDE="cli")
        env.start()
        self.addCleanup(env.stop)
        block = patch("subprocess.Popen", side_effect=AssertionError("Unexpected process"))
        block.start()
        self.addCleanup(block.stop)
        db = patch("sqlite3.connect", side_effect=AssertionError("Unexpected permission lookup"))
        db.start()
        self.addCleanup(db.stop)

    def cli(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            code = develop.main(["--workspace", str(self.base), "--codex", sys.executable, *args])
        return code, json.loads(out.getvalue())

    def test_work_surface_denies_before_any_host_or_run_even_with_explicit_stdio(self):
        with patch.dict(os.environ, CODEX_INTERNAL_ORIGINATOR_OVERRIDE="codex_work_desktop"):
            for name in ("auto", "stdio"):
                code, report = self.cli("--probe-host", "--host", name, "--allow-local-init")
                self.assertEqual(code, 2)
                self.assertEqual(report["reason"], "managed_surface_unverified")
                self.assertFalse(report["can_dispatch"])
                self.assertIsNone(report["tokens"])
                with self.assertRaisesRegex(PeerRPCError, "managed_surface_unverified"):
                    hp.require_transport(name)
            code, result = self.cli("--plan", "-", "--host", "stdio", "--run-dir", str(self.base / "absent"))
            self.assertEqual(code, 1)
            self.assertIn("managed_surface_unverified", result["error"])
            self.assertFalse(list(self.base.iterdir()))

    def test_unsupported_routes_and_default_do_not_try_another_transport(self):
        for name in ("cloud", "desktop", "stdio", "auto"):
            code, report = self.cli("--probe-host", "--host", name)
            self.assertEqual(code, 2)
            self.assertEqual(report["status"], "blocked")
            self.assertFalse(report["can_dispatch"])
            self.assertEqual(report["capabilities"]["effective_grant"], "unknown")
        for name in ("cloud", "desktop", "schema"):
            code, result = self.cli("--plan", "-", "--host", name, "--run-dir", str(self.base/"run"))
            self.assertNotEqual(code, 0)
            self.assertIn("probe_only", result["error"])
            self.assertFalse((self.base/"run").exists())

    def test_schema_uses_method_declarations_only_and_does_not_grant_execution(self):
        def write(filename, methods):
            doc = {"oneOf": [{"properties": {"method": {"enum": [m]}}} for m in methods],
                   "description": "thread/resume turn/steer fake secret"}
            (self.base/filename).write_text(json.dumps(doc), encoding="utf-8")
        write("ClientRequest.json", ["thread/start", "turn/start", "permissionProfile/list"])
        write("ServerNotification.json", ["turn/completed", "thread/tokenUsage/updated"])
        write("ServerRequest.json", ["item/tool/call"])
        code, report = self.cli("--probe-host", "--schema-dir", str(self.base))
        self.assertEqual(code, 0)
        self.assertFalse(report["can_dispatch"])
        self.assertEqual(report["adapter"], "schema")
        self.assertEqual(report["declared"]["thread/start"], True)
        self.assertEqual(report["declared"]["thread/resume"], False)
        self.assertEqual(report["declared"]["item/tool/call"], True)
        self.assertNotIn("fake secret", json.dumps(report))
        self.assertEqual(set(report["capabilities"].values()), {"unknown"})
        self.assertIsNone(report["tokens"])
        (self.base/"ClientRequest.json").write_text("not json", encoding="utf-8")
        self.assertEqual(self.cli("--probe-host", "--schema-dir", str(self.base))[0], 2)

    def test_paginated_catalog_no_permissions_or_model_fallback_and_no_sensitive_output(self):
        model = dict(model="sample", id="alias", supportedReasoningEfforts=[dict(reasoningEffort="medium")])
        with patch.object(hp.CatalogRPC, "__enter__", return_value=Mock()) as start:
            rpc = start.return_value
            rpc._request.side_effect = [
                dict(data=[], nextCursor="next-private"),
                dict(data=[model]),
                dict(data=[dict(id="private-name", allowed=True), dict(id="restricted", allowed=False)])]
            code, report = self.cli("--probe-host", "--host", "stdio", "--allow-local-init",
                                    "--model", "sample", "--effort", "medium")
            self.assertEqual(code, 0)
            self.assertEqual([c.args[0] for c in rpc._request.call_args_list],
                             ["model/list", "model/list", "permissionProfile/list"])
            self.assertEqual(rpc._request.call_args_list[1].args[1]["cursor"], "next-private")
            self.assertNotIn("private", json.dumps(report))
            self.assertTrue(report["profile_supported"])
            self.assertEqual(report["allowed_profile_count"], 1)
            self.assertEqual(report["capabilities"]["effective_grant"], "unknown")
            self.assertFalse(report["can_dispatch"])
            rpc._request.side_effect = [dict(data=[model])]
            code, report = self.cli("--probe-host", "--host", "stdio", "--allow-local-init",
                                    "--model", "sample", "--effort", "ultra")
            self.assertEqual(code, 2)
            self.assertEqual(report["reason"], "profile_not_advertised")

    def test_repeated_cursor_errors_and_malformed_catalog_fail_closed_without_leaks(self):
        inputs = [[dict(data=[], nextCursor="x")]*2, [dict(data=None)],
                  [PeerRPCError("private response text")], [dict(data=[dict(id="bad")])]]
        for rows in inputs:
            with self.subTest(rows=rows), patch.object(hp.CatalogRPC, "__enter__", return_value=Mock()) as start:
                start.return_value._request.side_effect = rows
                code, report = self.cli("--probe-host", "--host", "stdio", "--allow-local-init")
                self.assertEqual(code, 2)
                self.assertFalse(report["can_dispatch"])
                self.assertEqual(report["reason"], "model_catalog_failed")
                self.assertNotIn("private", json.dumps(report))

    def test_start_error_and_permission_query_failure_preserve_unknown_without_fallback(self):
        with patch.object(hp.CatalogRPC, "__enter__", side_effect=PeerRPCError("secret host message")) as start:
            code, report = self.cli("--probe-host", "--host", "stdio", "--allow-local-init")
            self.assertEqual((code, report["reason"]), (2, "initialize_failed"))
            self.assertNotIn("secret", json.dumps(report))
            self.assertEqual(start.call_count, 1)
        with patch.object(hp.CatalogRPC, "__enter__", return_value=Mock()) as start:
            rpc = start.return_value
            rpc._request.side_effect = [
                dict(data=[dict(model="m", id="m", supportedReasoningEfforts=[dict(reasoningEffort="low")])]),
                dict(data=[dict(id="hidden", allowed=1)])]
            code, report = self.cli("--probe-host", "--allow-local-init", "--model", "m", "--effort", "low")
            self.assertEqual((code, report["reason"]), (2, "permission_catalog_failed"))
            self.assertTrue(report["profile_supported"])
            self.assertNotIn("allowed_profile_count", report)
            self.assertFalse(report["can_dispatch"])
            self.assertEqual(rpc._request.call_count, 2)

    def test_rpc_wire_has_small_allowlist_even_if_caller_or_server_asks_for_more(self):
        rpc = hp.CatalogRPC(self.base, codex=sys.executable)
        with patch.object(PeerRPC, "_send") as send:
            for method in ("thread/start", "turn/start", "thread/read", "config/read", "account/read",
                           "mcpServerStatus/list", "item/tool/call", "account/chatgptAuthTokens/refresh"):
                with self.assertRaises(PeerRPCError):
                    rpc._send({"method": method, "id": 1})
            with self.assertRaises(PeerRPCError):
                rpc._send({"id": 1, "result": {}})
            send.assert_not_called()
        rpc.messages.put({"id": 2, "method": "item/tool/call", "params": {}})
        with patch.object(rpc, "_tool_response", side_effect=AssertionError):
            with self.assertRaises(PeerRPCError):
                rpc._receive(float("inf"))
