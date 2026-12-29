import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


CLI = Path(__file__).resolve().parents[1] / "tools" / "verify_matrix.py"
A = "test_sample.Case.test_a"
B = "test_sample.Case.test_b"


def report(platform, passed, skipped):
    return json.dumps(dict(platform=platform, passed=passed, skipped=skipped))


class MatrixTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "tests").mkdir()
        self.output = self.root / "output"
        self.summary = self.root / "summary"
        self.output.touch()
        self.summary.touch()

    def invoke(self, command, **env):
        return subprocess.run(
            [sys.executable, "-B", str(CLI), command], cwd=self.root,
            env=dict(os.environ, PYTHONUTF8="1", GITHUB_OUTPUT=str(self.output),
                     GITHUB_STEP_SUMMARY=str(self.summary), **env),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            encoding="utf-8", timeout=30,
        )

    def sample(self, body):
        (self.root / "tests" / "test_sample.py").write_text(
            "import unittest\n"
            "class Case(unittest.TestCase):\n"
            "    def test_a(self):\n"
            f"        {body}\n"
            "    def test_b(self):\n"
            "        self.skipTest('other OS')\n", encoding="utf-8",
        )
        return self.invoke("run")

    def test_run(self):
        result = self.sample("import os\n        self.assertNotIn('GITHUB_OUTPUT', os.environ)\n        print('noise=123')")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("test_a", result.stdout)
        platform = "windows" if sys.platform == "win32" else sys.platform
        line, = self.output.read_text(encoding="utf-8").splitlines()
        key, value = line.split("=", 1)
        self.assertEqual(key, platform)
        self.assertEqual(json.loads(value), dict(platform=platform, passed=[A], skipped=[B]))

    def test_failed_run(self):
        result = self.sample("self.fail('sample failure')")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("sample failure", result.stdout)
        self.assertEqual(self.output.read_bytes(), b"")

    def test_incomplete_runs_emit_no_success_report(self):
        for source in (
            "",
            "class Case(unittest.TestCase):\n    def test_a(self): self.skipTest('nothing ran')\n",
            "def setUpModule(): raise unittest.SkipTest('fixture')\n"
            "class Case(unittest.TestCase):\n    def test_a(self): pass\n",
            "class Case(unittest.TestCase):\n    @unittest.expectedFailure\n    def test_a(self): self.fail()\n",
            "class Case(unittest.TestCase):\n    @unittest.expectedFailure\n    def test_a(self): pass\n",
            "class Case(unittest.TestCase):\n    def test_a(self):\n"
            "        with self.subTest(): self.skipTest('partial')\n    def test_b(self): pass\n",
        ):
            with self.subTest(source=source):
                self.output.write_bytes(b"")
                (self.root / "tests" / "test_sample.py").write_text("import unittest\n" + source, encoding="utf-8")
                result = self.invoke("run")
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertEqual(self.output.read_bytes(), b"")

    def test_complementary(self):
        result = self.invoke("check", WINDOWS_RESULTS=report("windows", [A], [B]),
                             LINUX_RESULTS=report("linux", [B], [A]))
        self.assertEqual(result.returncode, 0, result.stdout)
        summary = self.summary.read_text(encoding="utf-8")
        self.assertIn("2/2", summary)
        self.assertIn("0 uncovered", summary)
        for name in (A, B):
            self.assertIn(name, summary)

    def test_invalid_evidence(self):
        windows = report("windows", [A], [B])
        linux = report("linux", [B], [A])
        for label, win, lin in (
            ("both skipped", windows, report("linux", [A], [B])),
            ("different lists", windows, report("linux", [A], [])),
            ("all covered but different lists", windows, report("linux", [B], [])),
            ("no actual Windows tests", report("windows", [], [A, B]), report("linux", [A, B], [])),
            ("duplicate key", windows, '{"platform":"linux","passed":[],"passed":["' + B + '"],"skipped":["' + A + '"]}'),
            ("bad ID", windows, report("linux", [B, ""], [A])),
            ("empty lists", report("windows", [], []), report("linux", [], [])),
            ("duplicate", windows, report("linux", [B, B], [A])),
            ("overlap", windows, report("linux", [A, B], [A])),
            ("wrong platform", linux, linux),
            ("empty input", "", linux),
            ("malformed", windows, "{"),
        ):
            with self.subTest(label=label):
                result = self.invoke("check", WINDOWS_RESULTS=win, LINUX_RESULTS=lin)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                if label == "both skipped":
                    self.assertIn(B, result.stdout)

    def test_repository_workers_preserve_every_case_and_reject_a_crashed_group(self):
        stores = ("test_cleanup_store", "test_desktop_recents", "test_recents_stability")
        modules = ("test_board_pages", "test_sample", "test_desktop_protocol", "test_dsh_install", *stores)
        for module in modules:
            (self.root / "tests" / (module + ".py")).write_text(
                "import unittest, os, tempfile, pathlib\n"
                "class Case(unittest.TestCase):\n"
                "    def test_a(self):\n"
                "        self.assertNotIn('GITHUB_OUTPUT', os.environ)\n"
                "        if __name__ in ('test_desktop_protocol', 'test_dsh_install'):\n"
                "            self.assertEqual(os.environ['MATRIX_PARENT'], 'fixture')\n"
                "        else:\n"
                "            self.assertNotIn('MATRIX_PARENT', os.environ)\n"
                "            self.assertTrue(pathlib.Path('test_dsh_install.home').is_file())\n"
                "        pathlib.Path(__name__+'.home').write_text(tempfile.gettempdir(), encoding='utf8')\n"
                "        if pathlib.Path(__name__+'.stop').exists(): os._exit(0)\n", encoding="utf-8")

        def launch():
            return subprocess.run([sys.executable, "-B", str(CLI), "run", "--parallel"],
                                  cwd=self.root, capture_output=True, timeout=30,
                                  env=dict(os.environ, GITHUB_OUTPUT=str(self.output), MATRIX_PARENT="fixture"))

        result = launch()
        self.assertEqual(result.returncode, 0, result.stderr)
        board_home = (self.root / "test_board_pages.home").read_bytes()
        self.assertNotEqual(board_home, (self.root / "test_sample.home").read_bytes())
        for module in stores:
            with self.subTest(module=module):
                self.assertEqual((self.root / (module + ".home")).read_bytes(), board_home)
        line, = self.output.read_text(encoding="utf-8").splitlines()
        self.assertEqual(json.loads(line.split("=", 1)[1])["passed"],
                         sorted(module + ".Case.test_a" for module in modules))
        self.output.write_bytes(b"")
        # A native worker must report coverage even when its exit status is zero.
        native = self.root / "test_desktop_protocol.stop"
        native.touch()
        self.assertNotEqual(launch().returncode, 0)
        self.assertFalse(self.output.read_bytes())
        native.unlink()
        install = self.root / "test_dsh_install.stop"
        install.touch()
        self.assertNotEqual(launch().returncode, 0)
        self.assertFalse(self.output.read_bytes())
        install.unlink()
        (self.root / "test_board_pages.stop").touch()
        self.assertNotEqual(launch().returncode, 0)
        self.assertFalse(self.output.read_bytes())

    def test_interrupted_job_keeps_the_first_failure_site_without_values(self):
        for error in ("AssertionError", "OSError"):
            with self.subTest(error=error):
                (self.root / "tests" / "test_sample.py").write_text(
                    "import os, unittest\n"
                    "class Case(unittest.TestCase):\n"
                    f"    def test_a(self): raise {error}('synthetic-private-value')\n"
                    "    def test_b(self): os._exit(3)\n", encoding="utf-8")
                outcome = self.invoke("run")
                self.assertNotEqual(outcome.returncode, 0)
                self.assertIn(f"{error} at test_sample.py:3", outcome.stdout)
                self.assertNotIn("synthetic-private-value", outcome.stdout)
                self.assertFalse(self.output.read_bytes())
