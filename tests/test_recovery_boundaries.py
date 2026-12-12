"""Preserve a failed batch and revoke stale cleanup authority at the original boundaries."""
from contextlib import redirect_stderr
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "tests")]

import auto
import test_cleanup_store as fixtures
import test_session_store as store
from peer_rpc import PeerRPCError
from test_research_reliability import route, work
from test_research_resume import FixtureHost


class RecoveryBoundaryTests(unittest.TestCase):
    def test_budget_runs_out_before_reconnect_keeps_original_failure_and_verified_answer(self):
        class Clock:
            closed = False
            reads = 0

            def monotonic(self):
                if not self.closed:
                    return 100
                self.reads += 1
                return 109.999999 if self.reads == 1 else 110.000001

        clock = Clock()

        class Partial(FixtureHost):
            def run_turns(self, prompts, **options):
                groups = {json.loads(p.split("Project task: ", 1)[1])["route"]["id"]: (uid, p)
                          for uid, p in prompts.items()}
                saved = super().run_turns(dict([groups["V"]]), **options)
                raise PeerRPCError("failure\udcff", completed_replies=saved,
                                   failed_turns={groups["F"][0]: "failure\udcff"})

            def __exit__(self, *_):
                clock.closed = True

        with tempfile.TemporaryDirectory() as folder, redirect_stderr(io.StringIO()):
            plan = Path(folder) / "input.json"
            auto.write_json(plan, {"cwd": folder, "goal": "verify", "acceptance": "verify",
                                   "peers": [{"alias": a} for a in "abc"],
                                   "routes": [route(x, assignee=a) for a, x in zip("abc", "UFV")]})
            source = Partial(lambda item: work(item["context"], findings="verified"))
            drain = FixtureHost(lambda _: self.fail("terminal recovery cannot resend"))
            with patch.object(auto, "time", clock), patch("peer_rpc.PeerRPC", side_effect=[source, drain]):
                code, status = auto.main(["--plan", str(plan), "--runs-root", str(plan.parent / "runs"),
                                          "--timeout", "10"])
            self.assertEqual((code, status["status"]), (1, "peer_failed"))
            result = auto.load(Path(status["run_dir"]) / "result.json")
            self.assertEqual(result["status"], "peer_failed")
            self.assertEqual(result["unconfirmed_peers"], ["a"])
            self.assertEqual(next(row["result"] for row in result["routes"] if row["id"] == "V"), "verified")
            self.assertIn("failure", result["message"])
            self.assertEqual(len(source.prompts), 1)
            self.assertFalse(drain.prompts)

    def test_return_between_retry_checks_after_failed_absence_checkpoint(self):
        c = fixtures.CleanupStoreTests()
        c.setUp()
        self.addCleanup(c.doCleanups)
        receipt = c.run_dir / "session-store.json"
        replace = os.replace
        failed = []

        def fail_checkpoint(src, dst):
            if dst == receipt and not failed:
                tree = json.loads(Path(src).read_bytes())["trees"][c.root]
                if tree.get(c.root, {}).get("confirmed_absent"):
                    failed.append(True)
                    raise PermissionError("first absence checkpoint busy")
            return replace(src, dst)

        def remove(*args, **kwargs):
            c.content = c.paths[c.root].read_bytes()
            result = c.delete_source(*args, **kwargs)
            c.lock.touch()
            return result

        c.cli.side_effect = remove
        with patch.object(os, "replace", fail_checkpoint):
            self.assertEqual(c.start()["status"], "pending")
        self.assertTrue(failed)
        c.lock.unlink()
        check = store._absent_source

        def return_before_recheck(*args, **kwargs):
            c.paths[c.root].write_bytes(c.content)
            return check(*args, **kwargs)

        with patch.object(store, "_absent_source", return_before_recheck):
            self.assertEqual(c.invoke("finish")["status"], "pending")
        c.paths[c.root].unlink()
        for _ in range(2):
            self.assertEqual(c.invoke("finish")["status"], "pending")
            self.assertTrue(any(row[:2] == ("local", c.root) for row in c.rows()))
            c.cli.assert_called_once()
            c.command.assert_called_once()
