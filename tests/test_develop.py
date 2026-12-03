import codecs
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import develop as work
import develop_files as fs


class Wave(unittest.TestCase):
    def test_coupled_implementation_with_independent_read_only_check(self):
        tasks = [{"id": "owner", "goal": "implement", "files": ["a.py", "b.py"]},
                 {"id": "verify", "role": "check", "goal": "check contract boundaries", "files": []}]
        plan = work.parse_plan({"goal": "make the change", "tasks": tasks})
        check = plan["tasks"][1]
        self.assertEqual(check["role"], "check")
        self.assertEqual(work.draft(check, {"outcome": "satisfied", "summary": "Checked boundary", "edits": []}, {}), {})
        with self.assertRaises(ValueError):
            work.draft(check, {"outcome": "edit", "summary": "out of scope", "edits": [{"path": "a.py"}]}, {})
        tasks[0] = {**tasks[0], "role": "check", "files": []}
        with self.assertRaisesRegex(ValueError, "implementation owner"):
            work.parse_plan({"goal": "all checks", "tasks": tasks})

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "source"
        self.run = Path(self.tmp.name) / "run"
        self.root.mkdir()
        self.run.mkdir()
        self.a = self.root / "a.txt"
        self.b = self.root / "new.txt"
        self.a.write_bytes(b"before")
        self.plan = {"goal": "pair", "tasks": [{"id": "a", "goal": "change a", "files": ["a.txt"]},
                                                  {"id": "b", "goal": "create b", "files": ["new.txt"]}]}
        self.before = work.freeze(self.root, self.run, self.plan)

    def transaction(self):
        changes = [{"path": p, "before": fs.encode(self.before[p]), "after": fs.encode(b"target"),
                    "nonce": uuid4().hex} for p in self.before]
        return {"phase": "reviewed", "attempted": 0, "workspace": str(self.root),
                "baseline": {p: fs.sha(b) for p, b in self.before.items()}, "changes": changes}

    def test_goal_plan_stdin_default_directory_and_read_only_status(self):
        output = io.StringIO()
        plan = {**self.plan, "goal": "中文目标"}
        raw = io.TextIOWrapper(io.BytesIO(codecs.BOM_UTF8 + json.dumps(plan, ensure_ascii=False).encode()))
        with patch.dict(os.environ, {"CODEX_HOME": str(self.run)}), patch.object(sys, "stdin", raw), \
                patch.object(work, "PeerRPC"), patch.object(work, "collaborate", return_value={}), redirect_stdout(output):
            self.assertEqual(work.main(["--workspace", str(self.root), "--plan", "-"]), 0)
        directory = Path(json.loads(output.getvalue())["run_dir"])
        self.assertEqual(directory.parent, self.run.resolve() / "coordination-runs" / "development")
        self.assertEqual(work.load(directory / "plan.json")["goal"], plan["goal"])
        files = {p.name: p.read_bytes() for p in directory.iterdir() if p.is_file()}
        with redirect_stdout(io.StringIO()):
            for workspace, expected in [(self.root, 0), (self.run, 1)]:
                self.assertEqual(work.main(["--workspace", str(workspace), "--run-dir", str(directory), "--status"]), expected)
        self.assertEqual(files, {p.name: p.read_bytes() for p in directory.iterdir() if p.is_file()})

    def settle(self, j):
        return work.settle(self.root, self.run, j)

    def test_apply_and_resume(self):
        j = self.transaction()
        self.settle(j)
        self.settle(j)
        self.assertEqual("committed", j["phase"])
        self.assertEqual(b"target", self.a.read_bytes())
        self.assertEqual(b"target", self.b.read_bytes())
        self.assertEqual([], list(self.root.glob(".codex-wave-*")))
        self.assertEqual(1, self.a.stat().st_nlink)

    def test_wrong_workspace_resume_preserves_result(self):
        j = self.transaction()
        j["workspace"] = str(self.root.resolve())
        self.settle(j)
        result_file = self.run / "result.json"
        result_file.write_text('{"status":"applied"}', encoding="utf-8")
        with redirect_stdout(io.StringIO()):
            code = work.main(["--workspace", str(self.run), "--run-dir", str(self.run), "--resume"])
        self.assertNotEqual(code, 0)
        self.assertEqual('{"status":"applied"}', result_file.read_text(encoding="utf-8"))

    def test_readonly_kept(self):
        j = self.transaction()
        self.a.chmod(0o444)
        try:
            with self.assertRaisesRegex(ValueError, "read-only"):
                self.settle(j)
            self.assertEqual(b"before", self.a.read_bytes())
            self.assertFalse(self.b.exists())
        finally:
            self.a.chmod(0o644)

    def test_preflight_conflict(self):
        j = self.transaction()
        self.a.write_bytes(b"user")
        with self.assertRaisesRegex(ValueError, "Changed since dispatch"):
            self.settle(j)
        self.assertFalse(self.b.exists())
        self.assertEqual(b"user", self.a.read_bytes())

    def test_interrupted_between_files(self):
        j = self.transaction()
        real = fs.install_one
        def interrupt(root, rel, *args):
            if rel == "new.txt":
                raise KeyboardInterrupt
            real(root, rel, *args)
        with patch.object(work, "install_one", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.settle(j)
        self.assertEqual(b"target", self.a.read_bytes())
        self.assertFalse(self.b.exists())
        self.settle(work.load(self.run / "transaction.json"))
        self.assertFalse(list(self.root.glob(".codex-wave-*")))
        self.assertEqual(b"target", self.b.read_bytes())

    def test_interrupted_detach(self):
        j = self.transaction()
        j.update(phase="applying", attempted=1)
        backup = self.a.with_name(".codex-wave-" + j["changes"][0]["nonce"] + ".original")
        self.a.rename(backup)
        self.settle(j)
        self.assertFalse(backup.exists())
        self.assertEqual(b"target", self.a.read_bytes())

    def test_rollback_on_second_failure(self):
        j = self.transaction()
        real = fs.install_one
        def fail(root, rel, *args):
            if rel == "new.txt":
                raise OSError("injected")
            real(root, rel, *args)
        with patch.object(work, "install_one", side_effect=fail), self.assertRaisesRegex(ValueError, "rolled back"):
            self.settle(j)
        self.assertEqual(b"before", self.a.read_bytes())
        self.assertFalse(self.b.exists())
        self.assertFalse(list(self.root.glob(".codex-wave-*")))

    def test_same_content_external_create_retained(self):
        j = self.transaction()
        real = fs.install_one
        def race(root, rel, *args):
            if rel == "new.txt":
                self.b.write_bytes(b"target")
            real(root, rel, *args)
        with patch.object(work, "install_one", side_effect=race), self.assertRaisesRegex(ValueError, "rolled back"):
            self.settle(j)
        self.assertEqual(b"before", self.a.read_bytes())
        self.assertEqual(b"target", self.b.read_bytes())

    def test_user_content_changed_mid_rename(self):
        j = self.transaction()
        rename = os.rename
        def rename_race(src, dest):
            if Path(src) == self.a:
                self.a.write_bytes(b"unsaved editor")
            rename(src, dest)
        with patch.object(fs.os, "rename", side_effect=rename_race), self.assertRaisesRegex(ValueError, "rolled back"):
            self.settle(j)
        self.assertEqual(b"unsaved editor", self.a.read_bytes())
        self.assertFalse(self.b.exists())

    def test_concurrent_replace_after_apply(self):
        j = self.transaction()
        real = fs.install_one
        def race(root, rel, *args):
            if rel == "new.txt":
                self.a.unlink()
                self.a.write_bytes(b"another editor")
                raise OSError("injected")
            real(root, rel, *args)
        with patch.object(work, "install_one", side_effect=race), self.assertRaisesRegex(ValueError, "rollback"):
            self.settle(j)
        self.assertEqual(b"another editor", self.a.read_bytes())
        self.assertEqual(b"before", next(self.root.glob("*.original")).read_bytes())
        self.assertFalse(self.b.exists())

    def test_already_reviewed_unchanged_and_text(self):
        raw = codecs.BOM_UTF8 + "注释\r\nold\r\n".encode()
        updated = fs.edited(raw, [{"before": "old\n", "after": "new\nline\n"}])
        self.assertEqual(codecs.BOM_UTF8 + "注释\r\nnew\r\nline\r\n".encode(), updated)
        with self.assertRaises(ValueError):
            fs.edited(b"foo foo", [{"before":"foo", "after":"bar"}])
        with self.assertRaises(ValueError):
            fs.edited(b"aaaa", [{"before":"aaa", "after":"bar"}])
        self.assertEqual({}, work.draft(self.plan["tasks"][0], {"outcome":"satisfied","edits":[],"summary":"already"}, self.before))

    def test_paths_and_scope(self):
        for path in ("/etc/hosts", "../foo", "C:/foo", ".env", ".git/config", "NUL.txt", "file:ads", ".codex-wave-fake.stage"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                fs.local_name(path)
        self.plan["tasks"][1]["files"] = ["A.TXT"]
        with self.assertRaisesRegex(ValueError, "Overlapping"):
            work.parse_plan(self.plan)
        os.link(self.a, self.b)
        with self.assertRaisesRegex(ValueError, "Hard-linked"):
            fs.target(self.root, "a.txt")

    def test_review_refusal_no_write(self):
        class MockRPC:
            def start_root(self):
                return uuid4().hex
            def run_turns(self, prompts, timeout, schema):
                if schema == work.REVIEW:
                    return {r: json.dumps({"approved": False, "reason":"require real evidence"}) for r in prompts}
                return {r: json.dumps({"outcome":"satisfied", "summary":"proposal", "edits":[]}) for r in prompts}
        result = {}
        with self.assertRaisesRegex(ValueError, "require real evidence"):
            work.collaborate(MockRPC(), self.plan, self.before, self.run, time.monotonic()+5, result)
        self.assertEqual(2, len(result["workers"]))
        self.assertTrue(all(w["thread_id"] != w["reviewer_thread_id"] for w in result["workers"]))
        self.assertFalse(self.b.exists())
        self.assertEqual(b"before", self.a.read_bytes())

    def test_cold_resume_after_completion_detects_later_user_change(self):
        j = self.transaction()
        self.settle(j)
        self.b.write_bytes(b"user change")
        with self.assertRaisesRegex(ValueError, "since changed"):
            self.settle(j)
        self.assertEqual(b"user change", self.b.read_bytes())


if __name__ == "__main__":
    unittest.main(verbosity=2)
