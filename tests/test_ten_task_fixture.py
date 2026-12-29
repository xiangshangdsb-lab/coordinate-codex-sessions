"""Offline contract tests for the fixed ten-task inputs and output checker."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import ten_task_fixture as fixture


class TenTaskFixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.workspace = Path(temp.name) / "outputs"
        self.workspace.mkdir()
        # Independent expected outputs, never supplied to a worker.
        answers = [
            [-40, 32, 59, 212], {"B": 0, "A": 5}, ["a", "b", "c"],
            [False, True, False, True], [[1, 7], [9, 10], [12, 12]],
            ["b", "c", "d", "a"], [0, 5, 14, 19], 225,
            [["A", 2], ["🐈", 2], ["A", 1]], [[0, 3], [None, 4], [2, None]],
        ]
        for index, result in enumerate(answers, 1):
            (self.workspace / f"t{index:02}.json").write_text(
                json.dumps({"result": result}, ensure_ascii=False), encoding="utf-8")

    def cli(self, *args, status=0):
        run = subprocess.run([sys.executable, "-I", "-B", str(ROOT / "tools/ten_task_fixture.py"), *args],
                             cwd=self.workspace, capture_output=True, timeout=15)
        self.assertEqual(run.returncode, status, run.stderr)
        return json.loads(run.stdout.decode("utf-8"))

    def test_one_stable_plan_for_both_modes_and_exact_acceptance(self):
        plan = fixture.plan()
        self.assertEqual(plan, self.cli("plan"))
        self.assertTrue(plan["goal"] and plan["acceptance"])
        self.assertEqual(len(plan["tasks"]), 10)
        for i, task in enumerate(plan["tasks"], 1):
            self.assertEqual(task["id"], f"t{i:02}")
            self.assertEqual(task["files"], [f"t{i:02}.json"])
            self.assertTrue(task["goal"] and task["acceptance"])
        plan["tasks"].clear()
        self.assertEqual(len(fixture.plan()["tasks"]), 10)
        report = self.cli("verify", str(self.workspace))
        self.assertEqual(report, fixture.verify(self.workspace))
        self.assertTrue(report["ok"])
        self.assertEqual((report["passed"], report["total"]), (10, 10))
        self.assertEqual((report["constraints_passed"], report["constraints_total"]), (31, 31))

    def test_two_task_pilot_uses_same_constraints_and_cannot_pass_the_full_benchmark(self):
        full, pilot = self.cli("plan"), self.cli("plan", "--pilot")
        self.assertEqual(pilot["tasks"], full["tasks"][:2])
        self.assertEqual(pilot["acceptance"], full["acceptance"])
        self.assertNotEqual(pilot["goal"], full["goal"])
        self.assertFalse(self.cli("verify", str(self.workspace), "--pilot", status=1)["only_expected_paths"])
        for item in self.workspace.iterdir():
            if item.name not in ("t01.json", "t02.json"):
                item.unlink()
        report = self.cli("verify", str(self.workspace), "--pilot")
        self.assertEqual((report["passed"], report["constraints_passed"], report["constraints_total"]), (2, 7, 7))
        self.assertEqual(self.cli("verify", str(self.workspace), status=1)["constraints_total"], 31)

    def test_wrong_type_order_or_value_costs_one_answer(self):
        for name, result in (("t04", [0, 1, 0, 1]), ("t07", [0, 4, 14, 19]), ("t08", 225.0),
                             ("t03", ["c", "b", "a"]), ("t10", [[False, 3], [None, 4], [2, None]])):
            with self.subTest(task=name):
                path = self.workspace / (name + ".json")
                before = path.read_bytes()
                path.write_text(json.dumps({"result": result}), encoding="utf-8")
                report = fixture.verify(self.workspace)
                self.assertFalse(report["ok"])
                self.assertEqual(report["passed"], 9)
                self.assertEqual(report["constraints_passed"], 30)
                self.assertFalse(report["tasks"][name]["answer"])
                path.write_bytes(before)

    def test_invalid_envelope_and_duplicates_are_never_counted_as_answers(self):
        path = self.workspace / "t02.json"
        valid = path.read_bytes()
        for raw in (b'{"result":{"A":7,"A":5,"B":0}}', b'{"result":1,"res\\u0075lt":{"A":5,"B":0}}',
                    b'{"result":{"A":5,"B":0},"more":1}', valid * 2, b"[]", b"\xef\xbb\xbf" + valid,
                    b'{"result":NaN}', b'{"result":Infinity}', b'{"result":1e999}',
                    b'{"result":"\\ud800"}', b"\xff", b'{"result":', b"[" * 1024):
            with self.subTest(raw=raw[:42]):
                path.write_bytes(raw)
                report = fixture.verify(self.workspace)
                self.assertEqual(report["constraints_passed"], 29)
                self.assertEqual(report["tasks"]["t02"], {"file": True, "json": False, "answer": False})
                self.assertEqual(path.read_bytes(), raw)

    def test_missing_oversized_or_unexpected_outputs_fail_closed(self):
        first = self.workspace / "t01.json"
        extra = self.workspace / "extra.py"
        extra.write_text("raise RuntimeError('must never be executed')", encoding="utf-8")
        report = self.cli("verify", str(self.workspace), status=1)
        self.assertFalse(report["ok"])
        self.assertFalse(report["only_expected_paths"])
        self.assertEqual((report["passed"], report["constraints_passed"]), (10, 30))
        extra.unlink()
        first.write_bytes(first.read_bytes().ljust(1025))
        self.assertFalse(fixture.verify(self.workspace)["tasks"]["t01"]["file"])
        first.unlink()
        self.assertEqual(fixture.verify(self.workspace)["constraints_passed"], 28)
        first.mkdir()
        self.assertFalse(fixture.verify(self.workspace)["tasks"]["t01"]["file"])
        self.assertFalse(fixture.verify(first / "missing")["ok"])

    def test_link_to_a_correct_answer_is_not_an_output(self):
        first = self.workspace / "t01.json"
        outside = self.workspace.parent / "outside.json"
        first.rename(outside)
        try:
            first.symlink_to(outside)
        except OSError as error:
            if getattr(error, "winerror", None) in (5, 1314):
                self.skipTest("Windows symlink permission unavailable")
            raise
        self.assertFalse(fixture.verify(self.workspace)["tasks"]["t01"]["file"])

    def test_hard_link_to_a_correct_answer_is_not_an_output(self):
        first = self.workspace / "t01.json"
        outside = self.workspace.parent / "outside.json"
        try:
            os.link(first, outside)
        except OSError as error:
            if getattr(error, "winerror", None) in (5, 1314):
                self.skipTest("Windows hard link permission unavailable")
            raise
        self.assertFalse(fixture.verify(self.workspace)["tasks"]["t01"]["file"])

    def test_filenames_are_case_sensitive_and_limit_is_in_bytes(self):
        first = self.workspace / "t01.json"
        first.write_bytes(first.read_bytes().ljust(1024))
        self.assertTrue(fixture.verify(self.workspace)["ok"])
        parked = self.workspace / "parked"
        first.rename(parked)
        parked.rename(self.workspace / "T01.json")
        report = fixture.verify(self.workspace)
        self.assertFalse(report["only_expected_paths"])
        self.assertEqual((report["passed"], report["constraints_passed"]), (9, 27))


if __name__ == "__main__":
    unittest.main()
