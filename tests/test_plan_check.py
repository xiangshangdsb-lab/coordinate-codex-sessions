"""The offline plan check must be actionable without exposing the private plan."""
from contextlib import ExitStack, redirect_stdout, redirect_stderr
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import develop as dev


class PlanCheck(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "private-project"
        self.root.mkdir()
        (self.root / "private.rules").write_bytes(b"\xffprivate")
        self.rows = [
            dict(id="join", goal="private", files=["output"], depends_on=["build", "audit"],
                 read_files=["private.rules", "new"], acceptance=["private"]),
            dict(id="audit", goal="private", files=[], role="check", read_files=["private.rules"]),
            dict(id="build", goal="private", files=["new"], role="edit", read_files=["private.rules"])]
        self.plan = dict(goal="private", tasks=self.rows, acceptance=["private", "private2"])

    def check_plan(self, expected=0, *extra, raw=None, file=False):
        source = "-"
        raw = raw if raw is not None else json.dumps(self.plan)
        binary = raw.encode("utf-8-sig")
        if file:
            source = str(self.base / "private.json")
            Path(source).write_bytes(binary)
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, CODEX_HOME=str(self.base / "home")))
            stack.enter_context(patch.object(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(binary))))
            output = stack.enter_context(redirect_stdout(io.StringIO()))
            errors = stack.enter_context(redirect_stderr(io.StringIO()))
            for obj, name in [(dev, "PeerRPC"), (dev, "run_lock"), (dev, "write_json"),
                              (dev.host_probe, "require_transport"), (dev.host_probe, "probe")]:
                stack.enter_context(patch.object(obj, name, side_effect=AssertionError(name)))
            code = dev.main(["--workspace", str(self.root), "--check-plan", source, *extra])
        self.assertEqual(code, expected, output.getvalue())
        self.assertEqual(errors.getvalue(), "")
        self.assertNotIn("private", output.getvalue())
        self.assertFalse((self.base / "home").exists())
        report = json.loads(output.getvalue())
        self.assertIs(report["host_checked"], False)
        self.assertIs(report["can_dispatch"], False)
        self.assertIsNone(report["tokens"])
        self.assertEqual(report["status"], ["checked", "invalid", "needs_attention"][expected])
        return report

    def test_batches_match_dispatch_without_opening_a_run(self):
        with patch.object(dev, "snapshot", wraps=dev.snapshot) as read:
            report = self.check_plan()
        self.assertEqual(read.call_count, 3)
        self.assertEqual(report, self.check_plan(file=True))
        self.assertEqual((report["prompt_version"], report["edges"]), (7, 2))
        self.assertEqual(report["author_batches"], [["audit", "build"], ["join"]])
        self.assertEqual(report["reviewers"], dict(join="audit", audit="build", build="join"))
        self.assertEqual(report["acceptance_count"], 3)
        self.assertEqual(report["readonly"], dict(paths=1, shared=1, bytes=8, repeated_bytes=16))
        self.assertEqual(report["warnings"], [])
        self.assertEqual([p.name for p in self.root.iterdir()], ["private.rules"])

    def test_lost_constraints_and_old_baseline_cross_reads_are_visible(self):
        self.rows[0]["dependsOn"] = self.rows[0].pop("depends_on")
        self.plan["acceptence"] = ["private"]
        self.plan["private"] = 1
        legacy = dev.parse_plan(self.plan)
        self.assertEqual(dev.wave_version(legacy), 5)
        report = self.check_plan(2)
        self.assertEqual(report["author_batches"], [["join", "audit", "build"]])
        self.assertEqual(report["warnings"], [
            dict(code="unknown_fields", scope="plan", count=2),
            dict(code="unknown_fields", scope="tasks[0]", count=1),
            dict(code="baseline_read", task="join", writer="build")])

    def test_only_missing_external_input_is_flagged(self):
        self.rows[1]["read_files"].append("private-missing")
        report = self.check_plan(2)
        self.assertEqual(report["warnings"], [dict(code="missing_input", task="audit", index=1)])

    def test_invalid_inputs_do_not_disclose_values(self):
        self.check_plan(1, "--model", "bad private")
        self.check_plan(1, "--host", "cloud")
        self.check_plan(1, "--run-dir", str(self.base / "run"))
        self.assertFalse((self.base / "run").exists())
        self.check_plan(1, raw="{")
        self.check_plan(1, raw="[" * 3000 + "]" * 3000)
        raw = json.dumps(self.plan)
        duplicate = raw.replace('"goal":', '"goal": "private", "goal":', 1)
        self.assertEqual(self.check_plan(1, raw=duplicate)["reason"], "duplicate_field")
        self.rows[0]["depends_on"] = ["audit"]
        issue = self.check_plan(1)
        self.assertEqual((issue["reason"], issue["task"], issue["writer"]), ("missing_dependency", "join", "build"))
        self.rows[0]["depends_on"] = ["build"]
        self.rows[2]["depends_on"] = ["join"]
        self.assertEqual(self.check_plan(1)["reason"], "cycle")
        self.rows[2]["depends_on"] = []
        self.rows[1]["read_files"] = [".git/private"]
        self.check_plan(1)
        self.rows[1]["read_files"] = []
        (self.root / "new").write_bytes(b"\x00private")
        self.assertEqual(self.check_plan(1)["reason"], "workspace_input")

    def test_missing_input_uses_source_index_even_with_duplicates(self):
        self.rows[1]["read_files"] = ["private.rules", "private.rules", "private-missing"]
        report = self.check_plan(2)
        self.assertEqual(report["warnings"], [dict(code="missing_input", task="audit", index=2)])

    def test_unwritable_text_and_nonportable_scratch_names(self):
        for key in ("goal", "acceptance"):
            raw = dict(self.plan, **{key: "\ud800" if key == "goal" else ["\ud800"]})
            self.assertEqual(self.check_plan(1, raw=json.dumps(raw))["reason"], "invalid_unicode")
        self.rows[0]["id"] = "CON"
        if os.name == "nt":
            self.assertEqual(self.check_plan(1)["reason"], "reserved_task_id")
        else:
            self.assertEqual(self.check_plan(2)["warnings"], [dict(code="reserved_task_id", scope="tasks[0]")])
