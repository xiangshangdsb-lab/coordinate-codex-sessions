import hashlib
import io
import json
from pathlib import Path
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
        def fail(_):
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

    def check_observation(self, tool, command, output):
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
        return observation["project_checks"]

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


if __name__ == "__main__":
    unittest.main()
