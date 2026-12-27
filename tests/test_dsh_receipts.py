import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from auto import write_json
import dsh_bridge
import dsh_headless


class HeadlessDeadlineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name).resolve()

    def run_fixture(self, source, prompt="goal", *, account_source=None, timeout=1):
        output = io.StringIO()
        argv = ["dsh_headless.py", "--workspace", str(self.project), "--runs-root", str(self.project / "runs"),
                "--goal", "-", "--timeout", str(timeout)]
        stdin = io.TextIOWrapper(io.BytesIO(prompt.encode("utf-8")))

        def command(executable, install, account, env):
            return [sys.executable, "-u", "-c", account_source if account else source]

        # The command may return at its deadline while Windows still holds its
        # working directory. Reap only this fixture's processes before removing
        # their directory, outside the measured deadline and its assertions.
        popen = subprocess.Popen

        def launch(*args, **kwargs):
            process = popen(*args, **kwargs)
            self.addCleanup(process.wait, timeout=1)
            return process

        started = time.monotonic()
        with patch.object(dsh_headless.subprocess, "Popen", launch), \
             patch.object(sys, "argv", argv), patch.object(sys, "stdin", stdin), \
             patch.object(sys, "stdout", output), patch.object(sys, "stderr", io.StringIO()), \
             patch.object(dsh_headless.shutil, "which", return_value=sys.executable), \
             patch.object(dsh_headless, "command", side_effect=command):
            code = dsh_headless.main()
        elapsed = time.monotonic() - started
        result = json.loads(output.getvalue())
        self.assertEqual(result, json.loads((Path(result["record_dir"]) / "session.json").read_bytes()))
        return code, result, elapsed

    def test_blocked_stdin_preserves_partial_events_in_failed_receipt(self):
        source = """
import json, time
print(json.dumps({'type': 'session', 'sessionId': 'blocked-input'}), flush=True)
print(json.dumps({'type': 'tool_call', 'tool': 'codex_delegate', 'callId': 'one'}), flush=True)
time.sleep(6)
"""
        code, result, elapsed = self.run_fixture(source, "a" * (8 * 1024 * 1024), timeout=2)
        self.assertEqual(code, 1)
        self.assertLess(elapsed, 3)
        self.assertTrue(result["timed_out"])
        self.assertIn("timed out", result["error"].lower())
        self.assertEqual(result["session_id"], "blocked-input")
        self.assertEqual(result["tool_calls"], {"codex_delegate": 1})

    def test_wait_for_process_does_not_discard_completed_observations(self):
        source = """
import json, sys, time
goal = sys.stdin.read()
print(json.dumps({'type': 'final', 'text': goal}), flush=True)
print(json.dumps({'type': 'tool_call', 'tool': 'codex_delegate', 'callId': 'edit'}), flush=True)
print(json.dumps({'type': 'tool_result', 'callId': 'edit',
                  'result': json.dumps({'status': 'applied', 'run_id': 'changed-code'})}), flush=True)
print(json.dumps({'type': 'tool_call', 'tool': 'pwsh', 'callId': 'check',
                  'input': {'command': 'python dsh_check.py', 'description': 'Project test'}}), flush=True)
time.sleep(6)
"""
        code, result, elapsed = self.run_fixture(source, timeout=2)
        self.assertEqual(code, 1)
        self.assertLess(elapsed, 3)
        self.assertTrue(result["timed_out"])
        self.assertEqual(result["answer"], "/dsh-codex-task goal")
        self.assertEqual(result["project_checks"], [])
        self.assertEqual(result["unverified_checks"], [{"description": "Project test", "after_runs": ["changed-code"]}])

    def test_child_inheriting_stdout_is_stopped_after_process_exits(self):
        child = """
from pathlib import Path
import time
Path('started.txt').touch()
for i in range(160):
    if Path('continue.txt').exists():
        Path('leaked.txt').touch()
        break
    time.sleep(0.05)
"""
        source = f"""
import json, subprocess, sys, time
from pathlib import Path
sys.stdin.read()
subprocess.Popen([sys.executable, '-c', {child!r}], close_fds=False)
for i in range(60):
    if Path('started.txt').exists():
        break
    time.sleep(0.05)
print(json.dumps({{'type': 'session', 'sessionId': 'child-stdout'}}), flush=True)
"""
        code, result, elapsed = self.run_fixture(source, timeout=4)
        self.assertEqual(code, 1)
        self.assertTrue((self.project / "started.txt").is_file())
        self.assertLess(elapsed, 5)
        self.assertTrue(result["timed_out"])
        self.assertEqual(result["session_id"], "child-stdout")
        (self.project / "continue.txt").touch()
        time.sleep(0.2)
        self.assertFalse((self.project / "leaked.txt").exists())

    def test_credentials_fallback_uses_original_deadline_and_preserves_observations(self):
        profile = """
import json, sys, time
sys.stdin.read()
print(json.dumps({'type': 'session', 'sessionId': 'profile-attempt'}), flush=True)
time.sleep(1.6)
print(json.dumps({'type': 'status', 'phase': 'turn_end',
                  'reason': {'kind': 'error', 'error': {'code': 'MISSING_CREDENTIAL'}}}), flush=True)
"""
        account = """
import json, sys, time
sys.stdin.read()
print(json.dumps({'type': 'session', 'sessionId': 'account-attempt'}), flush=True)
time.sleep(7)
"""
        code, result, elapsed = self.run_fixture(profile, account_source=account, timeout=4)
        self.assertEqual(code, 1)
        self.assertLess(elapsed, 4.75)
        self.assertTrue(result["timed_out"])
        self.assertEqual(result["session_id"], "account-attempt")
        self.assertEqual(result["profile_attempt"]["session_id"], "profile-attempt")
        self.assertEqual(result["profile_attempt"]["error_code"], "MISSING_CREDENTIAL")


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        self.session = "one-dsh-session"
        scope = hashlib.sha256(self.session.encode()).hexdigest()[:24]
        self.directory = self.root / "runs" / scope / str(uuid4())
        self.directory.mkdir(parents=True)
        a, b = str(uuid4()), str(uuid4())
        self.receipt = {"workspace": str(self.project), "mode": "edit", "run_id": self.directory.name,
                        "status": "applied", "workers": [{"task": "a", "thread_id": a, "reviewer_thread_id": b},
                        {"task": "b", "thread_id": b, "reviewer_thread_id": a}],
                        "evidence": {"a": {"approved": True}, "b": {"approved": True}}}

    def inspect(self):
        write_json(self.directory / "receipt.json", self.receipt)
        return dsh_headless.inspect_runs(self.root / "runs", self.project, self.session)

    def test_session_scoped_receipt(self):
        self.assertEqual(self.inspect()[0]["run_id"], self.directory.name)
        with self.assertRaises(ValueError):
            dsh_headless.inspect_runs(self.root / "runs", self.project, "other-dsh-session")

    def test_wrong_workspace(self):
        self.receipt["workspace"] = str(self.root)
        with self.assertRaises(ValueError):
            self.inspect()

    def test_self_review_rejected(self):
        row = self.receipt["workers"][0]
        row["reviewer_thread_id"] = row["thread_id"]
        with self.assertRaises(ValueError):
            self.inspect()

    def test_interrupted_bridge_is_terminal(self):
        self.receipt["status"] = "running"
        write_json(self.directory / "receipt.json", self.receipt)
        self.assertEqual(dsh_bridge.status(self.project, self.directory)["status"], "interrupted")

    def test_failed_worker_evidence_survives_the_bridge(self):
        def fail(_, **_options):
            child = self.directory / "work"
            child.mkdir()
            write_json(child / "result.json", {**self.receipt, "status": "failed", "error": "Review refused"})
            return 1
        with patch("dsh_work.main", side_effect=fail):
            result = dsh_bridge.start(self.project, self.directory, {"mode": "edit", "goal": "Fix two files",
                "tasks": [{"id": label, "goal": "Check this file", "files": [label + ".py"]} for label in "ab"]})
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["workers"], self.receipt["workers"])
        self.assertEqual(result["error"], "Review refused")

    def test_failed_research_wave_keeps_its_completed_results_discoverable(self):
        result_path = self.directory / "research.json"
        report_path = self.directory / "research.md"
        contact = {"alias": "a", "thread_id": self.receipt["workers"][0]["thread_id"]}
        write_json(result_path, {"status": "peer_failed", "peers": [contact],
                                 "routes": [{"id": "completed", "submission": {"findings": "Retained"}}]})
        report_path.write_text("Retained", encoding="utf-8")
        summary = {"status": "peer_failed", "message": "Other turn interrupted", "result_file": str(result_path),
                   "report_file": str(report_path)}
        with patch("auto.main", return_value=(1, summary)):
            result = dsh_bridge.start(self.project, self.directory, {"mode": "research", "goal": "Compare two routes"})
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"], "Other turn interrupted")
        self.assertEqual(result["workers"], [contact])
        self.assertEqual(result["result_file"], str(result_path))
        self.assertEqual(result["report_file"], str(report_path))

    def check_observation(self, tool, command, output, *, all_checks=False, truncated=None):
        def shell(call):
            return {"type": "tool_call", "tool": tool, "callId": call, "input": {"command": command}}
        def response(call, value):
            return {"type": "tool_result", "status": "completed", "callId": call, "result": value}
        events = [shell("before"), response("before", "DSH_CHECK_EXIT=1"),
                  {"type": "tool_call", "tool": "codex_delegate", "callId": "work"},
                  response("work", json.dumps(self.receipt)), shell("after"),
                  response("wrong", "DSH_CHECK_EXIT=0"), response("after", output),
                  {"type": "final", "text": "DSH_CHECK_EXIT=0"}]
        for event in events:
            if event.get("callId") == "after" and event["type"] == truncated:
                event["truncated"] = True
        observation = {"tool_calls": {}}
        verifier = Path(__file__).resolve().parents[1] / "scripts/dsh_check.py"
        dsh_headless.collect(io.BytesIO(b"startup log\n" + b"\n".join(json.dumps(e).encode() for e in events)),
                             observation, verifier=verifier, project=self.project)
        return observation if all_checks else observation["project_checks"]

    def test_truncated_test_event_cannot_certify_a_visible_success_prefix(self):
        verifier = Path(__file__).resolve().parents[1] / "scripts/dsh_check.py"
        command = f"python -X utf8 '{verifier}' -- python check.py"
        receipt = "DSH_CHECK_RECEIPT=" + json.dumps({
            "verification": "process_exit", "exit": 0, "workspace": str(self.project),
            "argv": ["python", "check.py"]})
        for kind in ("tool_call", "tool_result"):
            with self.subTest(kind=kind):
                observation = self.check_observation("pwsh", command, receipt, all_checks=True, truncated=kind)
                self.assertEqual(observation["project_checks"], [])
                self.assertTrue(observation["unverified_checks"][0]["reason"])

    def test_pipeline_shell_status_cannot_count_as_passed_process(self):
        command = 'python failing.py | tee test.log\nrc=$?\nprintf "DSH_CHECK_EXIT=%s\\n" "$rc"\nexit "$rc"'
        self.assertEqual(self.check_observation("bash", command, "DSH_CHECK_EXIT=0\n"), [])

    def test_post_edit_check_binds_the_actual_process_exit_and_invocation(self):
        verifier = Path(__file__).resolve().parents[1] / "scripts/dsh_check.py"
        argv = [sys.executable, "-c", "raise SystemExit(7)"]
        result = subprocess.run([sys.executable, "-X", "utf8", str(verifier), "--", *argv],
                                cwd=self.project, capture_output=True, text=True, encoding="utf-8", check=False)
        self.assertEqual(result.returncode, 7)
        command = f"python -X utf8 '{verifier}' -- " + " ".join(f"'{part}'" for part in argv)
        self.assertEqual([c["exit"] for c in self.check_observation("pwsh", command, result.stdout)], [7])
        self.assertEqual(self.check_observation("pwsh", command + " | Tee-Object log.txt", result.stdout), [])
        self.assertEqual(self.check_observation("pwsh", command.replace("Exit(7)", "Exit(0)"), result.stdout), [])

    def test_nested_pipeline_runs_without_counting_its_shell_exit_as_test_evidence(self):
        verifier = Path(__file__).resolve().parents[1] / "scripts/dsh_check.py"
        if os.name == "nt":
            shell = shutil.which("pwsh") or shutil.which("powershell.exe")
            argv = [shell, "-NoProfile", "-Command", "cmd /d /c exit 7 | Out-File pipeline-ran.txt; exit 0"]
            tool = "pwsh"
        else:
            shell = shutil.which("sh")
            argv = [shell, "-c", "false | cat > pipeline-ran.txt"]
            tool = "bash"
        if shell is None:
            self.skipTest("No platform shell was available")
        result = subprocess.run([sys.executable, "-X", "utf8", str(verifier), "--", *argv],
                                cwd=self.project, capture_output=True, text=True, encoding="utf-8", check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.project / "pipeline-ran.txt").is_file())
        command = f"python -X utf8 '{verifier}' -- " + " ".join(f"'{part}'" for part in argv)
        observation = self.check_observation(tool, command, result.stdout, all_checks=True)
        self.assertEqual(observation["project_checks"], [])
        [unverified] = observation["unverified_checks"]
        self.assertEqual(unverified["wrapper_exit"], 0)
        self.assertTrue(unverified["reason"])

    @unittest.skipIf(os.name == "nt", "POSIX executable scripts use shebangs")
    def test_extensionless_scripts_distinguish_shell_from_direct_test_process(self):
        verifier = Path(__file__).resolve().parents[1] / "scripts/dsh_check.py"
        for name, source, exit_code, verification in (
            ("shell-wrapper", "#!/usr/bin/env sh\nfalse | cat\n", 0, "unverified"),
            ("direct-check", "#!/usr/bin/env python3\nraise SystemExit(7)\n", 7, "process_exit"),
        ):
            with self.subTest(name=name):
                script = self.project / name
                script.write_text(source, encoding="utf-8")
                script.chmod(0o700)
                result = subprocess.run([sys.executable, "-X", "utf8", str(verifier), "--", str(script)],
                                        cwd=self.project, capture_output=True, text=True, encoding="utf-8", check=False)
                self.assertEqual(result.returncode, exit_code, result.stderr)
                receipt = json.loads(result.stdout.split("DSH_CHECK_RECEIPT=")[-1])
                self.assertEqual(receipt["verification"], verification)


if __name__ == "__main__":
    unittest.main()
