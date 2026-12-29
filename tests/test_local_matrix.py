"""Read the actual cross-OS output files when they exceed Windows environment limits."""
import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zlib


TOOL = Path(__file__).resolve().parents[1] / "tools" / "verify_matrix.py"


class LocalMatrixFiles(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.win = self.root / "Windows report"
        self.linux = self.root / "Linux report"

    def compare(self, *flags):
        # An explicit path must never fall back to an unrelated passing CI result.
        env = {k: v for k, v in os.environ.items() if k not in ("GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY")}
        for name in ("windows", "linux"):
            env[name.upper() + "_RESULTS"] = json.dumps(dict(platform=name, passed=["old"], skipped=[]))
        return subprocess.run([sys.executable, "-B", str(TOOL), "check", "--reports",
                               str(self.win), str(self.linux), *flags], cwd=self.root, env=env,
                              capture_output=True, encoding="utf-8", timeout=30)

    @staticmethod
    def line(name, passed, skipped=(), *, compress=False):
        raw = json.dumps(dict(platform=name, passed=passed, skipped=skipped)).encode()
        if compress:
            raw = b"z1:" + base64.b64encode(zlib.compress(raw))
        return name.encode() + b"=" + raw

    def test_large_real_cli_input_supports_packed_and_plain_output(self):
        names = ["test_case." + hashlib.sha256(str(n).encode()).hexdigest() for n in range(1500)]
        first = self.line("windows", names[1:], names[:1], compress=True)
        second = self.line("linux", names[:-1], names[-1:])
        self.assertGreater(min(len(first), len(second)), 32767)
        self.win.write_bytes(first + b"\r\n")
        self.linux.write_bytes(second + b"\n")
        result = self.compare("--bundled")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("1500/1500", result.stdout)
        self.assertIn("DSH ZIP", result.stdout)

    def test_missing_stale_wrong_or_uncovered_inputs_fail_closed(self):
        self.linux.write_bytes(self.line("linux", ["ok"], ["skip"]))
        passing = self.line("windows", ["ok", "skip"])
        for value in (None, b"", passing + b"\n" + passing, b"linux=" + passing.split(b"=", 1)[1],
                      self.line("windows", ["ok"], ["skip"]), self.line("windows", ["ok"]),
                      b"windows=z1:invalid", b"windows=" + b"x" * (4 * 1024 * 1024)):
            with self.subTest(prefix=(value or b"")[:35]):
                if value is not None:
                    self.win.write_bytes(value)
                result = self.compare()
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("Traceback", result.stderr)
