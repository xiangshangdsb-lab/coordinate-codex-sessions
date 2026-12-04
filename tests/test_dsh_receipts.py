import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from auto import write_json
import dsh_bridge
import dsh_headless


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

    def check_observation(self, tool, command, output, *, all_checks=False):
        def shell(call):
            return {"type": "tool_call", "tool": tool, "callId": call, "input": {"command": command}}
        def response(call, value):
            return {"type": "tool_result", "status": "completed", "callId": call, "result": value}
        events = [shell("before"), response("before", "DSH_CHECK_EXIT=1"),
                  {"type": "tool_call", "tool": "codex_delegate", "callId": "work"},
                  response("work", json.dumps(self.receipt)), shell("after"),
                  response("wrong", "DSH_CHECK_EXIT=0"), response("after", output),
                  {"type": "final", "text": "DSH_CHECK_EXIT=0"}]
        observation = {"tool_calls": {}}
        verifier = Path(__file__).resolve().parents[1] / "scripts/dsh_check.py"
        dsh_headless.collect(io.BytesIO(b"startup log\n" + b"\n".join(json.dumps(e).encode() for e in events)),
                             observation, verifier=verifier, project=self.project)
        return observation if all_checks else observation["project_checks"]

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
