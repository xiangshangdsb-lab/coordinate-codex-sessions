"""Offline regression tests for V1 test receipts and V2 worker registration.

Run from the repository root. All IDs and workspaces are synthetic. The
launcher and DSH driver run in process, with no Codex or DSH installation.
"""

from contextlib import ExitStack, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import dsh_work
import test_cleanup as launcher
import test_session_store as store
from peer_rpc import PeerRPC


class SessionFlowTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.base = Path(stack.enter_context(TemporaryDirectory())).resolve()
        self.work = self.base / "fixture"
        self.work.mkdir()
        self.receipts = self.base / "receipts"
        self.v1_id = str(UUID(int=1, version=4))
        self.v2_ids = []
        self.run_dsh = False
        self.exit_code = 7
        stack.enter_context(patch.dict(os.environ, {
            "CODEX_HOME": str(self.base / "home"),
            "CODEX_SQLITE_HOME": str(self.base / "home"),
            "CODEX_THREAD_ID": "",
            "CODEX_TEAM_TEST_RUN": "",
            "CODEX_TEAM_TEST_TOKEN": "",
            "COORDINATE_CODEX_BIN": sys.executable,
        }))
        # Prevent subprocesses even if a mocked entry point changes.
        stack.enter_context(patch.object(
            subprocess, "Popen", side_effect=AssertionError("Unexpected subprocess")))
        self.backend = Mock(return_value={"status": "complete", "results": {}})
        stack.enter_context(patch.object(launcher, "clean_registered", self.backend))
        stack.enter_context(patch.object(store, "clean_registered", self.backend))
        self.harness = stack.enter_context(patch.object(
            launcher, "_run_command", side_effect=self._run_fixture))

    def _run_fixture(self, command, workspace, env):
        with patch.dict(os.environ, env):
            launcher.record_created(workspace, self.v1_id)
            if self.run_dsh:
                self._run_dsh_wave(workspace)
        return {"status": "failed" if self.exit_code else "passed", "exit_code": self.exit_code}

    def _run_dsh_wave(self, workspace):
        # Use the real V2 constructor, start_root and registration path.
        # Stub only the host connection, model setup and worker replies.
        def start_thread(method, params, **kwargs):
            self.assertEqual(method, "thread/start")
            tid = str(UUID(int=len(self.v2_ids) + 2, version=4))
            self.v2_ids.append(tid)
            return {"thread": {"id": tid, "sessionId": tid, "ephemeral": False}}

        def answers(rpc, prompts, deadline, schema, directory, stage, turn_number):
            if stage == "authors":
                reply = {"outcome": "satisfied", "summary": "Fixture text already matches", "edits": []}
            else:
                self.assertEqual(stage, "reviews")
                reply = {"approved": True, "reason": "Checked fixture text"}
            return {tid: json.dumps(reply) for tid in prompts}

        tasks = []
        for name in ("left", "right"):
            file_name = name + ".txt"
            (workspace / file_name).write_text(name, encoding="utf-8")
            tasks.append({"id": name, "goal": "Check " + name, "files": [file_name]})
        plan = self.base / "plan.json"
        plan.write_text(json.dumps({"goal": "Check fixture", "tasks": tasks}), encoding="utf-8")
        directory = self.base / "dsh"
        with ExitStack() as stack:
            stack.enter_context(patch.object(PeerRPC, "__enter__", lambda rpc: rpc))
            stack.enter_context(patch.object(PeerRPC, "__exit__", lambda *args: False))
            stack.enter_context(patch.object(PeerRPC, "_profile", return_value=None))
            stack.enter_context(patch.object(PeerRPC, "_permissions", return_value={}))
            stack.enter_context(patch.object(PeerRPC, "_request", side_effect=start_thread))
            stack.enter_context(patch.object(dsh_work, "collect_answers", side_effect=answers))
            output = stack.enter_context(redirect_stdout(io.StringIO()))
            stack.enter_context(redirect_stderr(output))
            code = dsh_work.main(["--workspace", str(workspace), "--run-dir", str(directory),
                                  "--plan", str(plan)])
        self.assertEqual(code, 0, output.getvalue())
        workers = json.loads((directory / "result.json").read_text(encoding="utf-8"))["workers"]
        self.assertEqual(len(self.v2_ids), 2)
        self.assertCountEqual([worker["thread_id"] for worker in workers], self.v2_ids)

    def _invoke(self, action):
        argv = [action, "--run-dir", str(self.receipts)]
        if action == "run":
            argv.extend(["--workspace", str(self.work), "--cli-only", "--", "fixture-test"])
        with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
            code = launcher.main(argv)
        return code, json.loads(output.getvalue() or errors.getvalue())

    def test_C01_dsh_workers_are_excluded_from_v1_cleanup(self):
        self.run_dsh = True
        self.exit_code = 0
        code, result = self._invoke("run")
        self.assertEqual(code, 0, result)
        self.backend.assert_called_once()
        sealed = json.loads((self.receipts / "seal.json").read_text(encoding="utf-8"))
        labels = {self.v1_id: "V1", self.v2_ids[0]: "DSH-left", self.v2_ids[1]: "DSH-right"}
        recorded = {key: [labels.get(tid, tid) for tid in ids] for key, ids in (
            ("seal", sealed["roots"]), ("backend", self.backend.call_args.args[2]))}
        self.assertEqual(recorded, {"seal": ["V1"], "backend": ["V1"]})

    def test_C02_missing_cli_home_preserves_sealed_exit_and_records_pending(self):
        code, original = self._invoke("run")
        self.assertEqual((code, original["cleanup"]["status"]), (7, "complete"))
        original_home = self.receipts / "cli-home"
        offline_home = self.base / "offline-home"
        original_home.rename(offline_home)
        code, response = self._invoke("finish")
        saved = json.loads((self.receipts / "result.json").read_text(encoding="utf-8"))
        self.harness.assert_called_once()
        self.backend.assert_called_once()
        expected_test = {"status": "failed", "exit_code": 7}
        self.assertEqual(
            (code, response["test"], response["cleanup"]["status"],
             saved["test"], saved["cleanup"]["status"]),
            (7, expected_test, "pending", expected_test, "pending"),
        )
        # A fresh directory with the same name must not be used for cleanup.
        original_home.mkdir()
        code, replacement = self._invoke("finish")
        self.assertEqual((code, replacement["cleanup"]["status"]), (7, "pending"))
        self.backend.assert_called_once()
        original_home.rmdir()
        offline_home.rename(original_home)
        code, restored = self._invoke("finish")
        self.assertEqual((code, restored["cleanup"]["status"]), (7, "complete"))
        self.assertEqual(self.backend.call_count, 2)
        self.harness.assert_called_once()

    def test_seal_write_failure_keeps_test_outcome_for_finish_without_cleanup(self):
        save = launcher.write_json

        def fail_seal(path, payload):
            if path.name == "seal.json":
                raise OSError("seal temporarily unavailable")
            save(path, payload)

        with patch.object(launcher, "write_json", side_effect=fail_seal):
            code, result = self._invoke("run")
        self.assertEqual((code, result["cleanup"]["status"]), (7, "pending"))
        self.assertFalse((self.receipts / "seal.json").exists())
        code, retried = self._invoke("finish")
        self.assertEqual((code, retried["test"], retried["cleanup"]["status"]),
                         (7, result["test"], "pending"))
        self.assertEqual(launcher.load(self.receipts / "result.json"), retried)
        self.harness.assert_called_once()
        self.backend.assert_not_called()

    def test_invalid_sealed_test_preserves_prior_outcome_without_backend(self):
        code, original = self._invoke("run")
        self.assertEqual(code, 7)
        path = self.receipts / "seal.json"
        seal = launcher.load(path)
        for test in (None, {}, {"status": "failed", "exit_code": "7"},
                     {"status": "failed", "exit_code": 0}, {"status": "failed", "exit_code": None},
                     {"status": "passed", "exit_code": 7}, {"status": "passed", "exit_code": False}):
            with self.subTest(test=test):
                launcher.write_json(path, {**seal, "test": test})
                code, retried = self._invoke("finish")
                self.assertEqual((code, retried["test"], retried["cleanup"]["status"]),
                                 (7, original["test"], "pending"))
                self.assertEqual(launcher.load(self.receipts / "result.json"), retried)
                self.backend.assert_called_once()
        launcher.write_json(path, seal)
        self.assertEqual(self._invoke("finish"), (7, original))
        self.harness.assert_called_once()
        self.assertEqual(self.backend.call_count, 2)

    def test_missing_test_without_prior_outcome_stays_unverified(self):
        self._invoke("run")
        path = self.receipts / "seal.json"
        seal = launcher.load(path)
        del seal["test"]
        launcher.write_json(path, seal)
        (self.receipts / "result.json").unlink()
        code, retried = self._invoke("finish")
        self.assertEqual((code, retried["test"]["status"], retried["cleanup"]["status"]),
                         (1, "unverified", "pending"))
        self.assertFalse((self.receipts / "result.json").exists())
        self.backend.assert_called_once()

    def test_launch_failure_with_no_exit_code_is_still_a_known_test_failure(self):
        failure = {"status": "failed", "exit_code": None, "reason": "fixture could not start"}
        self.harness.side_effect = None
        self.harness.return_value = failure
        code, result = self._invoke("run")
        self.assertEqual((code, result["test"]), (1, failure))
        (self.receipts / "seal.json").unlink()
        code, retried = self._invoke("finish")
        self.assertEqual((code, retried["test"], retried["cleanup"]["status"]), (1, failure, "pending"))
        self.harness.assert_called_once()
        self.backend.assert_not_called()

    def test_interrupted_wait_with_zero_exit_remains_failed(self):
        failure = {"status": "failed", "exit_code": 0, "reason": "interrupted wait"}
        self.harness.side_effect = None
        self.harness.return_value = failure
        for action in ("run", "finish"):
            code, result = self._invoke(action)
            self.assertEqual((code, result["test"], result["cleanup"]["status"]), (1, failure, "complete"))
        self.harness.assert_called_once()
        self.backend.assert_not_called()

    def test_control_finish_rechecks_registered_root_without_rerunning_test(self):
        for action in ("run", "finish"):
            code, response = self._invoke(action)
            self.assertEqual(code, 7)
            self.assertEqual(response["test"], {"status": "failed", "exit_code": 7})
            self.assertEqual(response["cleanup"]["status"], "complete")
        self.harness.assert_called_once()
        self.assertEqual(self.backend.call_count, 2)
        for call in self.backend.call_args_list:
            self.assertEqual(call.args[2], [self.v1_id])


if __name__ == "__main__":
    unittest.main()
