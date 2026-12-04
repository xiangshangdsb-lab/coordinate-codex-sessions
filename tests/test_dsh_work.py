import codecs
import hashlib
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
import dsh_work as work
import dsh_work_files as fs
from peer_files import WorkspaceDirectory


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

    def settle(self, j):
        return work.settle(self.root, self.run, j)

    def test_apply_and_resume(self):
        j = self.transaction()
        self.settle(j)
        self.settle(j)
        self.assertEqual("committed", j["phase"])
        self.assertEqual(b"target", self.a.read_bytes())
        self.assertEqual(b"target", self.b.read_bytes())
        self.assertEqual([], list(self.root.glob(".dsh-*")))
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
        self.assertFalse(list(self.root.glob(".dsh-*")))
        self.assertEqual(b"target", self.b.read_bytes())

    def test_interrupted_detach(self):
        j = self.transaction()
        j.update(phase="applying", attempted=1)
        backup = self.a.with_name(".dsh-" + j["changes"][0]["nonce"] + ".original")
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
        self.assertFalse(list(self.root.glob(".dsh-*")))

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
        rename = WorkspaceDirectory.rename
        def rename_race(directory, src, dest, expected):
            if src == self.a.name:
                self.a.write_bytes(b"unsaved editor")
            rename(directory, src, dest, expected)
        with patch.object(WorkspaceDirectory, "rename", rename_race), self.assertRaisesRegex(ValueError, "rolled back"):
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
        for path in ("/etc/hosts", "../foo", "C:/foo", ".env", ".git/config", "NUL.txt", "file:ads", ".dsh-fake.stage"):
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

    def test_post_write_rechecks_baseline_only_and_rolls_back_owned_changes(self):
        journal = self.transaction()
        journal["changes"].pop()
        self.b.write_bytes(b"read-only input")
        journal["baseline"]["new.txt"] = fs.sha(self.b.read_bytes())
        original = fs.install_one

        def concurrent_edit(*args):
            original(*args)
            self.b.write_bytes(b"changed by editor")

        with patch.object(work, "install_one", side_effect=concurrent_edit):
            with self.assertRaisesRegex(ValueError, "new.txt"):
                self.settle(journal)
        self.assertEqual(journal["phase"], "rolled_back")
        self.assertEqual(self.a.read_bytes(), b"before")
        self.assertEqual(self.b.read_bytes(), b"changed by editor")

    def test_cold_committed_recovery_rechecks_baseline_only_without_overwrite(self):
        journal = self.transaction()
        journal["changes"].pop()
        self.b.write_bytes(b"read-only input")
        journal["baseline"]["new.txt"] = fs.sha(self.b.read_bytes())
        self.settle(journal)
        self.settle(work.load(self.run / "transaction.json"))
        self.b.write_bytes(b"changed after commit")
        with self.assertRaisesRegex(ValueError, "new.txt"):
            self.settle(work.load(self.run / "transaction.json"))
        self.assertEqual(self.a.read_bytes(), b"target")
        self.assertEqual(self.b.read_bytes(), b"changed after commit")

    def test_independent_review_freezes_declared_read_only_dependencies(self):
        (self.root / "rules.txt").write_bytes(b"rules")
        self.plan["tasks"][0]["read_files"] = ["rules.txt"]
        plan = work.parse_plan(self.plan)
        before = work.freeze(self.root, self.run, plan)
        seen = []

        class MockRPC:
            def start_root(self):
                return uuid4().hex

            def run_turns(self, prompts, timeout, schema):
                if schema == work.REVIEW:
                    seen.extend(json.loads(prompt.split("\n", 1)[1]) for prompt in prompts.values())
                    return dict.fromkeys(prompts, '{"approved":true,"reason":"checked"}')
                return dict.fromkeys(prompts, '{"outcome":"satisfied","summary":"checked","edits":[]}')

        result = {}
        work.collaborate(MockRPC(), plan, before, self.run, time.monotonic()+5, result)
        self.assertEqual(before["rules.txt"], b"rules")
        for item in seen:
            label = item["review_assignment"]["id"]
            self.assertEqual(item["baseline_sha256"]["rules.txt"], fs.sha(b"rules"))
            self.assertEqual(item["candidate_sha256"], result["evidence"][label]["candidate_sha256"])
            expected_basis = json.dumps({"a.txt": fs.sha(b"before"), "new.txt": None, "rules.txt": fs.sha(b"rules")},
                                        separators=(",", ":"), sort_keys=True).encode()
            self.assertEqual(hashlib.sha256(expected_basis).hexdigest(), result["evidence"][label]["baseline_sha256"])

    def test_missing_author_final_retries_only_missing_assignment(self):
        calls = []

        class MockRPC:
            def start_root(self):
                return str(uuid4())

            def run_turns(self, prompts, timeout, schema):
                if schema == work.REVIEW:
                    return dict.fromkeys(prompts, '{"approved":true,"reason":"checked"}')
                calls.append(list(prompts))
                answers = dict.fromkeys(prompts, '{"outcome":"satisfied","summary":"checked","edits":[]}')
                if len(calls) == 1:
                    del answers[calls[0][0]]
                    raise work.MissingPeerAnswers("completed without a final", answers)
                return answers

        result = {}
        self.assertEqual(work.collaborate(MockRPC(), self.plan, self.before, self.run, time.monotonic()+5, result), {})
        self.assertEqual(calls[1], [calls[0][0]])
        self.assertEqual([result["evidence"][task]["round"] for task in ("a", "b")], [2, 1])
        self.assertTrue(all(record["author_thread_id"] != record["reviewer_thread_id"]
                            for record in result["evidence"].values()))


if __name__ == "__main__":
    unittest.main(verbosity=2)
