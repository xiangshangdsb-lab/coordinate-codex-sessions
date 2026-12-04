"""Regression checks for test-only cleanup without a Codex host."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
ENTRY = SCRIPTS / "test_cleanup.py"
sys.path.insert(0, str(SCRIPTS))
from test_cleanup import record_created


CHECK_ENV = """
import os
from pathlib import Path
import sys

sys.path.insert(0, sys.argv[1])
assert Path(os.environ["CODEX_TEAM_TEST_RUN"]) == Path(sys.argv[2])
assert Path(os.environ["CODEX_HOME"]) == Path(sys.argv[3])
assert os.environ["CODEX_TEAM_CLEANUP_PROBE"] == "inherited"
assert sys.argv[4] == "literal argument & value"
"""

FOREGROUND_HARNESS = r"""
from test_cleanup import record_created

code = int(sys.argv[5])
for thread_id in sys.argv[6:]:
    record_created(Path.cwd(), thread_id)
with Path("checks.log").open("a", encoding="utf-8") as stream:
    stream.write(f"{code}\n")
sys.exit(code)
"""

PEER_HARNESS = """
from unittest.mock import Mock

from peer_rpc import PeerRPC, PeerRPCError

def receipt(thread_id, ephemeral=False):
    return {
        "thread": {"id": thread_id, "sessionId": thread_id, "ephemeral": ephemeral},
        "approvalPolicy": "never",
        "sandbox": {"type": "readOnly"},
    }

def peer(team_members, *replies):
    rpc = PeerRPC(Path.cwd(), codex=sys.executable, team_members=team_members)
    rpc._request = Mock(side_effect=replies)
    return rpc

fresh, resumed, rejected, dsh = sys.argv[5:]
v1 = peer(True, receipt(fresh), RuntimeError("name rejected"), receipt(resumed),
          receipt(rejected, ephemeral=True))
try:
    v1.start_root(title="Disposable root")
except RuntimeError as error:
    assert str(error) == "name rejected"
else:
    raise AssertionError("the title fault must reach the caller")
assert v1.resume_root(resumed) == resumed
try:
    v1.start_root()
except PeerRPCError:
    pass
else:
    raise AssertionError("an invalid receipt must be rejected")

isolated = peer(False, receipt(dsh))
assert isolated.start_root() == dsh
"""


class SessionCleanupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name).resolve()
        self.home = base / "Codex Home"
        self.fixture = base / "fixture workspace"
        self.directory = base / "run receipts"
        self.home.mkdir()
        self.fixture.mkdir()
        environment = patch.dict(os.environ, {
            "CODEX_HOME": str(self.home), "CODEX_TEAM_CLEANUP_PROBE": "inherited",
        })
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("CODEX_TEAM_TEST_RUN", None)
        os.environ.pop("CODEX_THREAD_ID", None)
        self.calls = []

    def invoke(self, *args):
        output = io.StringIO()
        with patch.object(sys, "argv", [str(ENTRY), *args]), redirect_stdout(output), redirect_stderr(output):
            try:
                runpy.run_path(str(ENTRY), run_name="__main__")
            except SystemExit as error:
                return error.code or 0, output.getvalue()
        return 0, output.getvalue()

    def run_harness(self, program, *args):
        result = self.invoke(
            "run", "--run-dir", str(self.directory), "--workspace", str(self.fixture),
            "--", sys.executable, "-E", "-c", CHECK_ENV + program, str(SCRIPTS),
            str(self.directory), str(self.home), "literal argument & value", *args,
        )
        self.assertNotIn("CODEX_TEAM_TEST_RUN", os.environ)
        return result

    def finish(self):
        return self.invoke("finish", "--run-dir", str(self.directory))

    def backend(self, first_status="complete"):
        def clean(home, workspace, roots, started, ended, directory):
            status = "complete" if self.calls else first_status
            self.calls.append((home, workspace, tuple(roots), started, ended, directory))
            return {"status": status, "results": [{"id": root, "status": status} for root in roots]}

        return patch("test_session_store.clean_registered", new=clean)

    def assert_receipts(self, *expected_roots):
        self.assertTrue(self.calls)
        home, workspace, roots, started, ended, directory = self.calls[0]
        self.assertEqual((home, workspace, directory), (self.home, self.fixture, self.directory))
        self.assertCountEqual(roots, expected_roots)
        self.assertLessEqual(started, ended)
        self.assertTrue(all(call == self.calls[0] for call in self.calls))

    def assert_run_status(self, test_status, exit_code, cleanup_status):
        receipt = json.loads((self.directory / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(receipt["test"]["status"], test_status)
        self.assertEqual(receipt["test"]["exit_code"], exit_code)
        self.assertEqual(receipt["cleanup"]["status"], cleanup_status)
        return receipt

    def test_registration_is_a_noop_in_a_normal_launch(self):
        record_created(self.fixture, str(uuid4()))
        self.assertEqual(set(self.fixture.parent.iterdir()), {self.fixture, self.home})
        self.assertEqual(list(self.fixture.iterdir()), [])
        self.assertEqual(list(self.home.iterdir()), [])

    def test_pending_cleanup_fails_then_finishes_without_rerunning_the_test(self):
        roots = [str(uuid4()), str(uuid4())]
        with self.backend(first_status="pending"):
            code, output = self.run_harness(FOREGROUND_HARNESS, "0", *roots)
            self.assertNotEqual(code, 0, output)
            self.assertEqual(len(self.calls), 1)
            pending = self.assert_run_status("passed", 0, "pending")
            self.assertCountEqual(pending["roots"], roots)

            code, output = self.finish()
            self.assertEqual(code, 0, output)
            complete = self.assert_run_status("passed", 0, "complete")
            self.assertEqual(complete["roots"], pending["roots"])
            self.assertEqual(complete["test"], pending["test"])
            self.assertEqual(len(self.calls), 2)

            code, output = self.finish()
            self.assertEqual(code, 0, output)
            self.assertEqual(self.assert_run_status("passed", 0, "complete"), complete)
        self.assertEqual(len(self.calls), 3)
        self.assert_receipts(*roots)
        self.assertEqual((self.fixture / "checks.log").read_text(encoding="utf-8"), "0\n")

    def test_finish_keeps_bound_exit_when_seal_cannot_be_read(self):
        with self.backend():
            code, _ = self.run_harness(FOREGROUND_HARNESS, "7", str(uuid4()))
            self.assertEqual(code, 7)
            (self.directory / "seal.json").rename(self.directory / "unavailable-seal")
            code, output = self.finish()
        self.assertEqual(code, 7)
        self.assertEqual(json.loads(output)["cleanup"]["status"], "pending")
        self.assert_run_status("failed", 7, "pending")
        self.assertEqual(len(self.calls), 1)

    def test_failed_harness_still_cleans_and_retains_its_exit_code(self):
        thread_id = str(uuid4())
        with self.backend():
            code, output = self.run_harness(FOREGROUND_HARNESS, "7", thread_id)
            self.assertEqual(code, 7, output)
            self.assertEqual(len(self.calls), 1)
            receipt = self.assert_run_status("failed", 7, "complete")
            code, output = self.finish()
            self.assertEqual(code, 7, output)
            self.assertEqual(self.assert_run_status("failed", 7, "complete"), receipt)
        self.assertEqual(len(self.calls), 2)
        self.assert_receipts(thread_id)
        self.assertEqual((self.fixture / "checks.log").read_text(encoding="utf-8"), "7\n")

    def test_seal_read_failure_preserves_test_exit_and_allows_retry(self):
        from auto import load

        def read_receipt(path):
            if path == self.directory / "seal.json":
                raise PermissionError("seal temporarily unavailable")
            return load(path)

        thread_id = str(uuid4())
        with self.backend():
            with patch("auto.load", side_effect=read_receipt):
                code, output = self.run_harness(FOREGROUND_HARNESS, "7", thread_id)
            self.assertEqual(code, 7, output)
            result = json.loads(output)
            self.assertEqual(result["test"], {"status": "failed", "exit_code": 7})
            self.assertEqual(result["cleanup"]["status"], "pending")
            self.assertIn("seal temporarily unavailable", result["cleanup"]["reason"])
            self.assertEqual(self.calls, [])
            code, output = self.finish()
        self.assertEqual(code, 7, output)
        self.assert_run_status("failed", 7, "complete")
        self.assert_receipts(thread_id)
        self.assertEqual((self.fixture / "checks.log").read_text(encoding="utf-8"), "7\n")

    def test_only_a_validated_fresh_v1_peer_is_registered(self):
        fresh, resumed, rejected, dsh = [str(uuid4()) for _ in range(4)]
        with self.backend():
            code, output = self.run_harness(PEER_HARNESS, fresh, resumed, rejected, dsh)
            self.assertEqual(code, 0, output)
        self.assert_receipts(fresh)


if __name__ == "__main__":
    unittest.main()
