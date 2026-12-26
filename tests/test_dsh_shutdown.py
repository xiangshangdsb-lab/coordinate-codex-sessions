"""Recover independently reviewed edits when the Codex connection closes abruptly."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import dsh_work as work


class ReviewedShutdown(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.workspace = self.root / "project"
        self.workspace.mkdir()
        for name in ("a.txt", "b.txt"):
            (self.workspace / name).write_text("old", encoding="utf-8")
        (self.workspace / "rules.txt").write_text("original rules", encoding="utf-8")
        self.plan = self.root / "plan.json"
        self.plan.write_text(json.dumps({"goal": "Update both rules", "tasks": [
            {"id": "a", "goal": "Update a", "files": ["a.txt"], "read_files": ["rules.txt"]},
            {"id": "b", "goal": "Update b", "files": ["b.txt"]},
        ]}), encoding="utf-8")
        self.directory = self.root / "wave"
        self.arguments = ["--workspace", str(self.workspace), "--run-dir", str(self.directory)]
        self.roots = [str(uuid4()), str(uuid4())]

    def stop_after_review(self, *, cleanup_error=None):
        def replies(prompts, _timeout, schema):
            if schema == work.REVIEW:
                return dict.fromkeys(prompts, json.dumps({"approved": True, "reason": "Verified both rules"}))
            results = {}
            for thread, prompt in prompts.items():
                assignment = json.loads(prompt.split("\n", 1)[1])["your_assignment"]
                results[thread] = json.dumps({"outcome": "edit", "summary": "Updated " + assignment["id"],
                                             "edits": [{"path": assignment["files"][0],
                                                        "before": "old", "after": "new"}]})
            return results

        with patch.object(work, "PeerRPC") as transport, redirect_stdout(io.StringIO()) as output, \
                redirect_stderr(io.StringIO()):
            connection = transport.return_value
            rpc = connection.__enter__.return_value
            rpc.start_root.side_effect = self.roots
            rpc.profiles = {}
            rpc.permissions = {}
            rpc.run_turns.side_effect = replies
            connection.__exit__.side_effect = cleanup_error or KeyboardInterrupt()
            if cleanup_error is None:
                with self.assertRaises(KeyboardInterrupt):
                    work.main([*self.arguments, "--plan", str(self.plan)])
            else:
                self.assertEqual(work.main([*self.arguments, "--plan", str(self.plan)]), 1)
            connection.__exit__.assert_called_once_with(None, None, None)
            self.assertEqual(rpc.run_turns.call_count, 2)
        self.assertEqual((self.workspace / "a.txt").read_text(encoding="utf-8"), "old")
        self.assertEqual((self.workspace / "b.txt").read_text(encoding="utf-8"), "old")
        return json.loads(output.getvalue()) if cleanup_error is not None else None

    def resume(self):
        with patch.object(work, "PeerRPC", side_effect=AssertionError("Recovery must not start Codex")), \
                redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()):
            code = work.main([*self.arguments, "--resume"])
        return code, json.loads(output.getvalue())

    def test_shutdown_interruption_keeps_reviewed_wave_recoverable_without_new_workers(self):
        self.stop_after_review()
        code, result = self.resume()
        self.assertEqual((code, result["status"]), (0, "applied"), result)
        self.assertEqual({row["path"] for row in result["changed_files"]}, {"a.txt", "b.txt"})
        self.assertEqual([row["thread_id"] for row in result["workers"]], self.roots)
        self.assertEqual(set(result["evidence"]), {"a", "b"})
        for evidence in result["evidence"].values():
            self.assertIs(evidence["approved"], True)
            self.assertEqual(evidence["review"], "Verified both rules")
            self.assertNotEqual(evidence["author_thread_id"], evidence["reviewer_thread_id"])
        self.assertEqual((self.workspace / "a.txt").read_text(encoding="utf-8"), "new")
        self.assertEqual((self.workspace / "b.txt").read_text(encoding="utf-8"), "new")
        files = {path: (path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_ino)
                 for path in self.workspace.iterdir()}
        self.assertEqual(self.resume(), (code, result))
        self.assertEqual({path: (path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_ino)
                          for path in self.workspace.iterdir()}, files)

    def test_cleanup_error_stays_visible_until_the_reviewed_wave_is_resumed(self):
        failed = self.stop_after_review(cleanup_error=OSError("Codex cleanup failed after review"))
        self.assertEqual(failed["status"], "failed")
        self.assertIn("Codex cleanup failed after review", failed["error"])
        self.assertEqual(set(failed["evidence"]), {"a", "b"})
        code, result = self.resume()
        self.assertEqual((code, result["status"]), (0, "applied"), result)
        self.assertNotIn("error", result)
        self.assertEqual(result["evidence"], failed["evidence"])
        self.assertEqual((self.workspace / "a.txt").read_text(encoding="utf-8"), "new")
        self.assertEqual((self.workspace / "b.txt").read_text(encoding="utf-8"), "new")

    def test_shutdown_recovery_still_rejects_changed_read_only_dependencies(self):
        self.stop_after_review()
        rules = self.workspace / "rules.txt"
        rules.write_text("user changed the rules", encoding="utf-8")
        code, result = self.resume()
        self.assertEqual((code, result["status"]), (1, "failed"), result)
        self.assertIn("rules.txt", result["error"])
        self.assertEqual(rules.read_text(encoding="utf-8"), "user changed the rules")
        self.assertEqual((self.workspace / "a.txt").read_text(encoding="utf-8"), "old")
        self.assertEqual((self.workspace / "b.txt").read_text(encoding="utf-8"), "old")

    def test_shutdown_recovery_still_requires_the_original_independent_approval(self):
        self.stop_after_review()
        path = self.directory / "reviews-1.json"
        evidence = json.loads(path.read_text(encoding="utf-8"))
        evidence["a"]["approved"] = False
        path.write_text(json.dumps(evidence), encoding="utf-8")
        code, result = self.resume()
        self.assertEqual((code, result["status"]), (1, "failed"), result)
        self.assertIn("Independent review receipt", result["error"])
        self.assertEqual((self.workspace / "a.txt").read_text(encoding="utf-8"), "old")
        self.assertEqual((self.workspace / "b.txt").read_text(encoding="utf-8"), "old")


if __name__ == "__main__":
    unittest.main()
