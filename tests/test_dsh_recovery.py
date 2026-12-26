"""DSH receipt and recovery regressions using an offline host."""

from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import auto
import dsh_bridge as bridge
import dsh_headless as headless
import dsh_work as work
from auto import load, run_lock
from peer_interaction import MCP, publish_request


class SimulatedStop(BaseException):
    """Stop before the bridge has time to publish its final receipt."""


class WaveTests(unittest.TestCase):
    session = "offline-dsh-fixture"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.workspace = self.base / "project"
        self.workspace.mkdir()
        self.runs = self.base / "waves"
        self.worker_ids = [str(uuid4()), str(uuid4())]
        self.run_id = str(uuid4())
        self.plan = {
            "mode": "edit",
            "goal": "Update two invoice rules",
            "tasks": [
                {"id": key, "goal": "Update " + key, "files": [key + ".txt"]}
                for key in ("a", "b")
            ],
        }
        for name in ("a.txt", "b.txt"):
            (self.workspace / name).write_text("old", encoding="utf-8")

    @property
    def run_dir(self):
        scope = hashlib.sha256(self.session.encode()).hexdigest()[:24]
        return self.runs / scope / self.run_id

    @staticmethod
    def replies(prompts, timeout, schema):
        if schema == work.REVIEW:
            return dict.fromkeys(prompts, json.dumps({"approved": True, "reason": "Checked both rules"}))
        answers = {}
        for peer, prompt in prompts.items():
            assignment = json.loads(prompt.split("\n", 1)[1])["your_assignment"]
            answers[peer] = json.dumps({
                "outcome": "edit", "summary": "Updated rule",
                "edits": [{"path": assignment["files"][0], "before": "old", "after": "new"}],
            })
        return answers

    def start_wave(self, *, fail_second=False):
        self.run_dir.mkdir(parents=True)
        with patch.object(work, "PeerRPC") as transport, redirect_stderr(io.StringIO()):
            rpc = transport.return_value.__enter__.return_value
            roots = list(self.worker_ids)
            if fail_second:
                roots[1] = work.PeerRPCError("Second worker unavailable")
            rpc.start_root.side_effect = roots
            rpc.run_turns.side_effect = self.replies
            rpc.profiles = {}
            rpc.permissions = {}
            with run_lock(self.run_dir):
                return bridge.start(self.workspace, self.run_dir, self.plan)

    def inspect(self):
        return headless.inspect_runs(self.runs, self.workspace, self.session)[0]["status"]

    def research_wave(self, goal="Compare invoice rules", *, retry=False):
        self.run_dir.mkdir(parents=True)
        stages = []

        def turns(prompts, *, timeout, output_schema):
            if output_schema == auto.PLAN_SCHEMA:
                stage = "plan"
                reply = {"acceptance": "Check", "routes": [{"id": "first", "question": "Which rule?",
                         "acceptance": "Check", "depends": [], "deliverable": "Evidence"}]}
            elif output_schema == auto.SUMMARY_SCHEMA:
                stage = "summary"
                reply = {"conclusion": "Use the new rule", "limits": [],
                         "basis": [{"route": "first", "finding": "Confirmed"}]}
                if retry and stages.count("summary") < 2:
                    reply["basis"] = []
            elif "verdict" in output_schema["properties"]:
                stage = "review"
                reply = {"verdict": "accept", "note": "Checked", "inputs_used": [],
                         "checks": [{"check": "Rule", "status": "reasoned", "evidence": "Matched"}]}
            else:
                stage = "work"
                reply = {"findings": "New rule", "disposition": "adopt", "handoffs": [], "inputs_used": [],
                         "evidence": [{"reference": "Fixture", "observation": "New rule"}]}
            stages.append(stage)
            return dict.fromkeys(prompts, json.dumps(reply))

        with patch("peer_rpc.PeerRPC") as host, redirect_stderr(io.StringIO()):
            rpc = host.return_value.__enter__.return_value
            rpc.start_root.side_effect = [str(uuid4()), *self.worker_ids]
            rpc.find_turn.return_value = None
            rpc.run_turns.side_effect = turns
            rpc.profiles = rpc.permissions = {}
            with run_lock(self.run_dir):
                initial = bridge.start(self.workspace, self.run_dir, {"mode": "research", "goal": goal})
            child = Path(initial["result_file"]).parent
            self.assertEqual(load(child / "request.json")["goal"], goal)
            if retry:
                self.assertEqual(initial["status"], "failed")
                self.assertEqual(load(child / "result.json")["status"], "synthesis_failed")
                code, result = auto.main(["--resume", str(child), "--retry-synthesis"])
                self.assertEqual((code, result["status"]), (0, "completed"))
            self.assertEqual(stages, ["plan", "work", "review"] + ["summary"] * (3 if retry else 1))
        return child

    def test_research_accepts_option_like_literal_goals(self):
        self.research_wave("--help")
        self.assertEqual(self.inspect(), "completed")

    def test_research_summary_retry_reaches_parent_and_headless_after_unlock(self):
        child = self.research_wave(retry=True)
        path = self.run_dir / "receipt.json"
        for owner in (self.run_dir, child):
            with run_lock(owner):
                active = bridge.status(self.workspace, self.run_dir)
                self.assertEqual(active["status"], "running")
                self.assertNotIn("error", active)
                self.assertEqual(load(path)["status"], "failed")
        self.assertEqual(self.inspect(), "completed")
        restored = load(path)
        self.assertEqual(restored["conclusion"], "Use the new rule")
        self.assertNotIn("error", restored)
        self.assertEqual(bridge.status(self.workspace, self.run_dir), restored)

    def test_research_recovery_requires_the_matching_board(self):
        child = self.research_wave()
        path = self.run_dir / "receipt.json"
        auto.write_json(path, {"status": "running", "workspace": str(self.workspace), "mode": "research",
                               "workers": [], "run_id": self.run_id})
        result_path = child / "result.json"
        result = load(result_path)
        auto.write_json(result_path, {**result, "peers": list(reversed(result["peers"]))})
        self.assertNotEqual(bridge.status(self.workspace, self.run_dir)["status"], "completed")
        auto.write_json(result_path, result)
        self.assertEqual(bridge.status(self.workspace, self.run_dir)["status"], "completed")

    def test_research_never_claims_completion_with_an_older_pending_report(self):
        child = self.research_wave(retry=True)
        report = child / "report.md"
        original = report.read_bytes()
        report.write_text(auto.report({**load(child / "result.json"), "status": "synthesis_pending"}),
                          encoding="utf-8")
        self.assertNotEqual(bridge.status(self.workspace, self.run_dir)["status"], "completed")
        report.write_bytes(original)
        self.assertEqual(self.inspect(), "completed")

    def test_normal_wave_reaches_all_receipts(self):
        self.assertEqual(self.start_wave()["status"], "applied")
        self.assertEqual(bridge.status(self.workspace, self.run_dir)["status"], "applied")
        self.assertEqual(self.inspect(), "applied")

    def test_D02_resumed_transaction_reaches_bridge_and_headless(self):
        original = work.install_one

        def stop_before_second(root, relative, *args):
            if relative == "b.txt":
                raise SimulatedStop()
            return original(root, relative, *args)

        with patch.object(work, "install_one", side_effect=stop_before_second):
            with self.assertRaises(SimulatedStop):
                self.start_wave()
        self.assertEqual((self.workspace / "a.txt").read_bytes(), b"new")
        self.assertEqual((self.workspace / "b.txt").read_bytes(), b"old")
        child = self.run_dir / "work"
        with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
            code = work.main(["--workspace", str(self.workspace), "--run-dir", str(child), "--resume"])
        self.assertEqual(code, 0)
        self.assertEqual((self.workspace / "b.txt").read_bytes(), b"new")
        self.assertEqual(load(child / "transaction.json")["phase"], "committed")
        self.assertEqual(load(child / "result.json")["status"], "applied")

        self.assertEqual(load(self.run_dir / "receipt.json")["status"], "applied")
        status = bridge.status(self.workspace, self.run_dir)
        try:
            inspected = self.inspect()
        except ValueError as exc:
            inspected = str(exc).replace(self.run_id, "<run>")
        observed = {
            "query": status["status"],
            "receipt": load(self.run_dir / "receipt.json")["status"],
            "headless": inspected,
        }
        self.assertEqual(observed, dict.fromkeys(observed, "applied"))

    def pending_receipt(self):
        self.start_wave()
        receipt = self.run_dir / "receipt.json"
        # Stop after child commit, but before the bridge's last atomic write.
        receipt.write_text(json.dumps({"workspace": str(self.workspace), "mode": "edit",
                                       "run_id": self.run_id, "status": "running", "workers": []}))
        return receipt

    def test_headless_recovers_a_completed_child_only_after_both_owners_exit(self):
        receipt = self.pending_receipt()
        for owner in (self.run_dir, self.run_dir / "work"):
            with run_lock(owner):
                with self.assertRaises(ValueError):
                    self.inspect()
                self.assertEqual(load(receipt)["status"], "running")
        self.assertEqual(self.inspect(), "applied")
        self.assertEqual(load(receipt)["status"], "applied")

    def test_recovery_requires_the_original_reviewed_proposals(self):
        receipt = self.pending_receipt()
        proposals = self.run_dir / "work" / "proposals-1.json"
        data = load(proposals)
        data["a"]["summary"] = "Changed since approval"
        proposals.write_text(json.dumps(data), encoding="utf-8")
        status = bridge.status(self.workspace, self.run_dir)
        self.assertEqual(status["status"], "interrupted")
        self.assertIn("Independent review", status["error"])
        self.assertEqual(load(receipt)["status"], "running")
        self.assertEqual((self.workspace / "a.txt").read_bytes(), b"new")

    def test_recovery_refuses_to_republish_a_stale_workspace(self):
        self.pending_receipt()
        changed = self.workspace / "a.txt"
        changed.write_bytes(b"user change")
        with self.assertRaises(ValueError):
            self.inspect()
        self.assertNotEqual(bridge.status(self.workspace, self.run_dir)["status"], "applied")
        self.assertEqual(changed.read_bytes(), b"user change")

    def test_D03_failed_second_start_retains_first_worker(self):
        result = self.start_wave(fail_second=True)
        self.assertEqual(result["status"], "failed")
        self.assertIn("Second worker unavailable", result["error"])
        self.assertEqual((self.workspace / "a.txt").read_bytes(), b"old")
        saved = load(self.run_dir / "receipt.json")
        self.assertEqual([row["thread_id"] for row in saved["workers"]], [self.worker_ids[0]])

    def stopped_failure(self, *, fail_second=True):
        """Lose only the parent's final atomic write, retaining the failed child."""
        replace = os.replace

        def stop_final_receipt(source, destination):
            if (Path(destination) == self.run_dir / "receipt.json"
                    and load(Path(source))["status"] == "failed"):
                raise SimulatedStop()
            return replace(source, destination)

        with patch.object(os, "replace", side_effect=stop_final_receipt), self.assertRaises(SimulatedStop):
            self.start_wave(fail_second=fail_second)
        self.assertEqual(load(self.run_dir / "receipt.json")["status"], "running")
        return self.run_dir / "work" / "result.json"

    def test_status_recovers_failed_child_details_after_parent_stops(self):
        child_path = self.stopped_failure()
        child = load(child_path)
        argv = ["dsh_bridge", "--workspace", str(self.workspace), "--run-dir", str(self.run_dir), "--status"]
        with patch.object(sys, "argv", argv), redirect_stdout(io.StringIO()) as output, \
                patch.object(work, "PeerRPC", side_effect=AssertionError("status cannot launch workers")):
            code = bridge.main()
        result = json.loads(output.getvalue())
        self.assertEqual(code, 1)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"], "Second worker unavailable")
        self.assertEqual(result["workers"], child["workers"])
        self.assertEqual(result["result_file"], str(child_path))
        self.assertNotIn("phase", result)
        saved = load(self.run_dir / "receipt.json")
        self.assertEqual(saved["status"], "failed")
        self.assertEqual(bridge.status(self.workspace, self.run_dir), saved)
        for name in ("a.txt", "b.txt"):
            self.assertEqual((self.workspace / name).read_bytes(), b"old")

    def test_recovered_failure_keeps_independent_rejection_evidence(self):
        original = self.replies

        def answers(prompts, timeout, schema):
            if schema == work.REVIEW:
                return dict.fromkeys(prompts, json.dumps({
                    "approved": False, "reason": "Invoice boundary evidence is missing"}))
            return original(prompts, timeout, schema)

        with patch.object(self, "replies", side_effect=answers):
            child_path = self.stopped_failure(fail_second=False)
        child = load(child_path)
        result = bridge.status(self.workspace, self.run_dir)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"], child["error"])
        self.assertEqual(result["evidence"], child["evidence"])
        self.assertEqual(set(result["evidence"]), {"a", "b"})
        self.assertTrue(all(row["approved"] is False for row in result["evidence"].values()))

    def test_active_bridge_or_resume_keeps_old_failure_from_replacing_live_status(self):
        child_path = self.stopped_failure()
        receipt = self.run_dir / "receipt.json"
        before = receipt.read_bytes()
        ticket = publish_request(self.run_dir / "interactions", {
            "method": MCP, "params": {"mode": "form", "serverName": "fixture"}})
        for owner in (self.run_dir, child_path.parent):
            with self.subTest(owner=owner.name), run_lock(owner):
                result = bridge.status(self.workspace, self.run_dir)
                self.assertEqual(result["status"], "running")
                self.assertNotIn("error", result)
                expected = [ticket] if owner == self.run_dir else []
                self.assertEqual([request["id"] for request in result["requests"]], expected)
                self.assertEqual(receipt.read_bytes(), before)
        self.assertEqual(bridge.status(self.workspace, self.run_dir)["status"], "failed")
        self.assertTrue((self.run_dir / "interactions" / f"{ticket}.request.json").is_file())

    def test_foreign_or_malformed_child_failure_cannot_repair_parent_receipt(self):
        child_path = self.stopped_failure()
        child = load(child_path)
        receipt = self.run_dir / "receipt.json"
        before = receipt.read_bytes()
        cases = [
            {**child, "workspace": str(self.base)},
            {**child, "run_dir": str(self.base / "another-run")},
            {**child, "goal": "A different plan"},
            {key: value for key, value in child.items() if key != "error"},
            {**child, "error": []},
            {**child, "error": "  "},
            {**child, "workers": {}},
            {**child, "workers": [{**child["workers"][0], "task": "foreign"}]},
            {**child, "workers": [{**child["workers"][0], "role": "check"}]},
            {**child, "workers": [child["workers"][0], child["workers"][0]]},
            {**child, "evidence": {"foreign": {"approved": True}}},
            {**child, "evidence": {"a": "invalid receipt"}},
            {**child, "changed_files": {}},
        ]
        for index, invalid in enumerate(cases):
            with self.subTest(case=index):
                auto.write_json(child_path, invalid)
                result = bridge.status(self.workspace, self.run_dir)
                self.assertEqual(result["status"], "interrupted")
                self.assertIn("Could not verify recovered work", result["error"])
                self.assertEqual(receipt.read_bytes(), before)
        auto.write_json(child_path, child)
        self.assertEqual(bridge.status(self.workspace, self.run_dir)["status"], "failed")

    def test_native_writes_invalidate_inflight_checks_not_later_retests(self):
        verifier = SCRIPTS / "dsh_check.py"
        command = f"python -X utf8 '{verifier}' -- python check.py"
        result = headless.RECEIPT_PREFIX + json.dumps({
            "argv": ["python", "check.py"], "workspace": str(self.workspace),
            "verification": "process_exit", "exit": 0})
        applied = json.dumps({"status": "applied", "run_id": self.run_id})

        def call(label, tool="bash"):
            return {"type": "tool_call", "tool": tool, "callId": label,
                    "input": {"command": command, "description": label}}

        def done(label, output=result):
            return {"type": "tool_result", "callId": label, "status": "completed", "result": output}

        events = [call("worker", "codex_delegate"), done("worker", applied),
                  call("before"), call("write", "write"), call("overlap"),
                  done("write", "ok"), done("before"), done("overlap"), call("retest"), done("retest"),
                  call("poll", "codex_delegate"), done("poll", applied)]
        observation = {"tool_calls": {}}
        headless.collect(map(json.dumps, events), observation, verifier=verifier, project=self.workspace)
        self.assertEqual([row["description"] for row in observation["project_checks"]], ["retest"])

    def run_headless(self, *, edit_after_check):
        # Replace only the DSH process. Use the real work driver, event collector,
        # project check subprocess, wave receipts and headless CLI verdict.
        verifier = SCRIPTS / "dsh_check.py"
        command = [sys.executable, "-X", "utf8", str(verifier), "--", sys.executable, "check.py"]
        (self.workspace / "check.py").write_text(
            "from pathlib import Path\n"
            "raise SystemExit(int(Path('a.txt').read_bytes() != b'new'))\n",
            encoding="utf-8",
        )

        def run_check():
            return subprocess.run(command, cwd=self.workspace, text=True, capture_output=True, timeout=10)

        def simulate_dsh(executable, install, project, runs, *args, **kwargs):
            self.runs = runs
            receipt = self.start_wave()
            self.assertEqual(receipt["status"], "applied")
            check = run_check()
            self.assertEqual(check.returncode, 0, check.stderr)
            events = [{"type": "session", "sessionId": self.session}]

            def exchange(tool, inputs, output):
                call_id = str(len(events))
                events.append({"type": "tool_call", "callId": call_id, "tool": tool, "input": inputs})
                events.append({"type": "tool_result", "callId": call_id,
                               "status": "completed", "result": output})

            exchange("codex_delegate", self.plan, json.dumps(receipt))
            check_cmd = f"python -X utf8 '{verifier}' -- '{sys.executable}' check.py"
            exchange("bash", {"command": check_cmd}, check.stdout)
            if edit_after_check:
                exchange("codex_route", {"reason": "Follow-up on rule A", "files": ["a.txt"]},
                         json.dumps({"status": "direct", "files": ["a.txt"]}))
                (project / "a.txt").write_text("revised", encoding="utf-8")
                exchange("edit", {"file_path": "a.txt", "old_string": "new", "new_string": "revised"},
                         "File updated")
            events.append({"type": "status", "phase": "turn_end", "reason": {"kind": "completed"}})
            events.append({"type": "final", "text": "Finished"})
            observation = {"tool_calls": {}, "exit": 0}
            headless.collect(map(json.dumps, events), observation, verifier=verifier, project=project)
            return observation

        argv = ["dsh_headless.py", "--workspace", str(self.workspace), "--goal", self.plan["goal"],
                "--runs-root", str(self.base / "receipts")]
        output = io.StringIO()
        with patch.object(sys, "argv", argv), \
             patch.object(headless.shutil, "which", return_value=sys.executable), \
             patch.object(headless, "invoke", side_effect=simulate_dsh), \
             redirect_stdout(output), redirect_stderr(io.StringIO()):
            exit_code = headless.main()
        result = json.loads(output.getvalue())
        self.assertEqual(result, load(Path(result["record_dir"]) / "session.json"))
        return exit_code, result, run_check().returncode

    def test_check_passes_when_no_later_edit_occurs(self):
        code, result, retest = self.run_headless(edit_after_check=False)
        self.assertEqual((code, retest), (0, 0))
        self.assertEqual(result["verification"], "recorded_project_checks_passed")

    def test_D01_native_edit_invalidates_previous_pass(self):
        code, result, retest = self.run_headless(edit_after_check=True)
        self.assertEqual(retest, 1)
        self.assertNotEqual(result.get("verification"), "recorded_project_checks_passed",
                            f"Final files fail the same check, but headless exited {code} with a pass")

    def test_D05_goal_pipe_should_obey_total_timeout(self):
        # Never supply input or EOF. PATH is empty and no DSH instance is needed.
        with tempfile.TemporaryDirectory() as tmp:
            cmd = [sys.executable, "-B", "-X", "utf8", str(SCRIPTS / "dsh_headless.py"),
                   "--workspace", tmp, "--runs-root", str(Path(tmp) / "runs"),
                   "--timeout", "1", "--goal", "-"]
            with subprocess.Popen(cmd, cwd=tmp, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, env={**os.environ, "PATH": ""}) as child:
                try:
                    status = child.wait(timeout=2.5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.communicate(timeout=5)
                    self.fail("Still waiting for the input pipe after 2.5 seconds with a 1-second budget")
                out, err = child.communicate(timeout=5)
                self.assertNotEqual(status, 0)
                self.assertRegex((out + err).decode("utf-8", "replace").lower(),
                                 "time.?out|timed out|deadline")
                receipt = json.loads(out)
                self.assertTrue(receipt["timed_out"])
                self.assertEqual(load(Path(receipt["record_dir"]) / "session.json"), receipt)


if __name__ == "__main__":
    unittest.main()
