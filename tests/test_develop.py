import codecs
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import call, patch
from uuid import uuid4
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import develop as work
import develop_files as fs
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

    def test_goal_plan_stdin_default_directory_and_read_only_status(self):
        output = io.StringIO()
        plan = {**self.plan, "goal": "中文目标"}
        raw = io.TextIOWrapper(io.BytesIO(codecs.BOM_UTF8 + json.dumps(plan, ensure_ascii=False).encode()))
        with patch.dict(os.environ, {"CODEX_HOME": str(self.run)}), patch.object(sys, "stdin", raw), \
                patch.object(work, "PeerRPC") as transport, redirect_stdout(output):
            rpc = transport.return_value.__enter__.return_value
            rpc.start_root.side_effect = [str(uuid4()), str(uuid4())]
            rpc.run_turns.side_effect = lambda prompts, _, schema: dict.fromkeys(prompts, json.dumps(
                {"approved": True, "reason": "Independently checked"} if schema == work.REVIEW else
                {"outcome": "satisfied", "summary": "Existing evidence", "edits": []}
            ))
            self.assertEqual(work.main(["--workspace", str(self.root), "--plan", "-"]), 0)
        directory = Path(json.loads(output.getvalue())["run_dir"])
        self.assertEqual(directory.parent, self.run.resolve() / "coordination-runs" / "development")
        self.assertEqual(work.load(directory / "plan.json")["goal"], plan["goal"])
        files = {p.name: p.read_bytes() for p in directory.iterdir() if p.is_file()}
        with redirect_stdout(io.StringIO()):
            for workspace, expected in [(self.root, 0), (self.run, 1)]:
                self.assertEqual(work.main(["--workspace", str(workspace), "--run-dir", str(directory), "--status"]), expected)
        self.assertEqual(files, {p.name: p.read_bytes() for p in directory.iterdir() if p.is_file()})

    def test_team_member_titles_reach_roots_and_receipts(self):
        responsibility = "核对\n 账目 " + "复核" * 60
        profile = {"difficulty": "routine"}
        self.plan["tasks"][0].update(title=responsibility, profile=profile)
        self.plan["tasks"][1]["goal"] = responsibility
        directory = self.run / "named-wave"
        roots = [uuid4().hex, uuid4().hex]

        def answer(prompts, timeout, schema):
            if schema == work.REVIEW:
                reply = {"approved": True, "reason": "independently checked"}
            else:
                reply = {"outcome": "satisfied", "summary": "checked existing work", "edits": []}
            return {thread_id: json.dumps(reply) for thread_id in prompts}

        with patch.object(sys, "stdin", io.StringIO(json.dumps(self.plan))), \
                patch.object(work, "PeerRPC") as transport, redirect_stdout(io.StringIO()) as output:
            rpc = transport.return_value.__enter__.return_value
            rpc.start_root.side_effect = roots
            rpc.profiles = {}
            rpc.run_turns.side_effect = answer
            exit_code = work.main(["--workspace", str(self.root), "--run-dir", str(directory), "--plan", "-"])

        self.assertEqual(exit_code, 0, output.getvalue())
        self.assertIs(transport.call_args.kwargs["team_members"], True)
        workers = work.load(directory / "result.json")["workers"]
        self.assertEqual(work.load(directory / "progress.json")["workers"], workers)
        self.assertEqual([worker["thread_id"] for worker in workers], roots)
        self.assertEqual([worker["reviewer_thread_id"] for worker in workers], roots[::-1])
        titles = [worker["title"] for worker in workers]
        for title, task in zip(titles, self.plan["tasks"]):
            self.assertTrue(title.startswith(f"{self.root.name} · 核对 账目 "))
            self.assertTrue(title.endswith(f"… [{task['id']}]"))
            self.assertLessEqual(len(title), 120)
            self.assertNotIn("\n", title)
        self.assertEqual(rpc.start_root.call_args_list,
                         [call(profile=profile, title=titles[0]), call(profile=None, title=titles[1])])

    def settle(self, j):
        return work.settle(self.root, self.run, j)

    def interrupt_review(self, point):
        directory = self.run / point
        args = ["--workspace", str(self.root), "--run-dir", str(directory)]
        (self.root / "input.txt").write_bytes(b"input")
        self.plan["tasks"][0]["read_files"] = ["input.txt"]
        write = work.write_json

        def interrupt_progress(path, data):
            if point == "progress" and path.name == "progress.json" and data.get("status") == "reviewed":
                raise KeyboardInterrupt
            write(path, data)

        def proposal(path, before, after):
            return json.dumps({"outcome": "edit", "summary": path,
                               "edits": [{"path": path, "before": before, "after": after}]})

        with patch.object(sys, "stdin", io.StringIO(json.dumps(self.plan))), \
                patch.object(work, "write_json", side_effect=interrupt_progress), \
                patch.object(work, "PeerRPC") as transport:
            context = transport.return_value
            rpc = context.__enter__.return_value
            rpc.profiles = {}
            rpc.start_root.side_effect = ["first", "second"]
            rpc.run_turns.side_effect = [
                {"first": proposal("a.txt", "before", "approved"), "second": proposal("new.txt", "", "new")},
                dict.fromkeys(("first", "second"), '{"approved":true,"reason":"Verified"}'),
            ]
            if point != "progress":
                context.__exit__.side_effect = KeyboardInterrupt
            with self.assertRaises(KeyboardInterrupt):
                work.main([*args, "--plan", "-"])
            context.__exit__.assert_called_once_with(None, None, None)
        reviews = work.load(directory / "reviews-1.json")
        self.assertEqual({k: v["approved"] for k, v in reviews.items()}, {"a": True, "b": True})
        self.assertEqual(self.a.read_bytes(), b"before")
        self.assertFalse(self.b.exists())
        return directory, [*args, "--resume"]

    def resume_offline(self, args, expected):
        with patch.object(work, "PeerRPC", side_effect=AssertionError("unexpected RPC")), \
                redirect_stdout(io.StringIO()) as output:
            self.assertEqual(work.main(args), expected, output.getvalue())
        return json.loads(output.getvalue())

    def readonly_status(self, args, expected=0):
        def snapshot():
            return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in Path(self.tmp.name).rglob("*")
                    if p.is_file()}

        before = snapshot()
        receipt = self.resume_offline([*args[:-1], "--status"], expected)
        self.assertEqual(snapshot(), before)
        return receipt

    def test_resume_after_review_and_install_interrupts(self):
        directory, args = self.interrupt_review("exit")
        reviews = work.load(directory / "reviews-1.json")

        def check_status(phase):
            self.assertEqual(work.load(directory / "transaction.json")["phase"], phase)
            receipt = self.readonly_status(args)
            self.assertEqual(receipt["status"], "reviewed")
            self.assertEqual(receipt["transaction_phase"], phase)
            self.assertEqual(receipt["evidence"], reviews)

        def interrupt(root, rel, *rest):
            if rel == "new.txt":
                raise KeyboardInterrupt
            fs.install_one(root, rel, *rest)

        check_status("reviewed")
        with patch.object(work, "install_one", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.resume_offline(args, 0)
        self.assertEqual(self.a.read_bytes(), b"approved")
        self.assertFalse(self.b.exists())
        check_status("applying")
        with patch.object(work, "install_one", wraps=work.install_one) as install:
            result = self.resume_offline(args, 0)
            self.assertEqual([c.args[1] for c in install.call_args_list], ["new.txt"])
        self.assertEqual(result["evidence"], reviews)
        self.assertEqual(self.a.read_bytes(), b"approved")
        self.assertEqual(self.b.read_bytes(), b"new")
        self.assertEqual(self.readonly_status(args)["status"], "applied")

    def test_status_rejects_non_object_transaction(self):
        directory, args = self.interrupt_review("exit")
        (directory / "transaction.json").write_bytes(b"[]")
        receipt = self.readonly_status(args, 1)
        self.assertEqual(receipt["status"], "failed")
        self.assertTrue(receipt["error"])

    def test_resume_after_review_interrupt(self):
        for point in ("exit", "progress"):
            with self.subTest(point=point):
                directory, args = self.interrupt_review(point)
                reviews = work.load(directory / "reviews-1.json")
                status = self.resume_offline([*args[:-1], "--status"], 0)
                self.assertEqual(status["status"], "reviewed")
                self.assertEqual(status["evidence"], reviews)
                with patch.object(work, "install_one", wraps=work.install_one) as install:
                    for _ in range(2):
                        result = self.resume_offline(args, 0)
                        self.assertEqual(install.call_count, 2)
                        self.assertEqual(self.a.read_bytes(), b"approved")
                        self.assertEqual(self.b.read_bytes(), b"new")
                        self.assertEqual(result["evidence"], reviews)
                        self.assertEqual({w["task"]: (w["thread_id"], w["reviewer_thread_id"])
                                          for w in result["workers"]},
                                         {"a": ("first", "second"), "b": ("second", "first")})
                        self.assertCountEqual(result["changed_files"], [
                            {"path": "a.txt", "before_sha256": fs.sha(b"before"), "after_sha256": fs.sha(b"approved")},
                            {"path": "new.txt", "before_sha256": fs.sha(None), "after_sha256": fs.sha(b"new")},
                        ])
                self.a.write_bytes(b"before")
                self.b.unlink()

    def test_reject_changed_inputs_after_review_interrupt(self):
        for point, error in (("replace", r"identity|a\.txt"), ("dependency", r"input\.txt"),
                             ("proposal", r"proposal|review .*match|candidate .*match")):
            with self.subTest(point=point):
                directory, args = self.interrupt_review(point)
                if point == "replace":
                    self.a.rename(self.root / "saved.txt")
                    self.a.write_bytes(b"before")
                elif point == "dependency":
                    (self.root / "input.txt").write_bytes(b"changed")
                else:
                    path = directory / "proposals-1.json"
                    proposals = work.load(path)
                    proposals["a"]["edits"][0]["after"] = "tampered"
                    work.write_json(path, proposals)
                identity = self.a.stat()
                result = self.resume_offline(args, 1)
                self.assertTrue(os.path.samestat(identity, self.a.stat()))
                self.assertEqual(self.a.read_bytes(), b"before")
                self.assertFalse(self.b.exists())
                if point == "dependency":
                    self.assertEqual((self.root / "input.txt").read_bytes(), b"changed")
                self.assertRegex(result["error"].lower(), error)

    def reviewed_wave(self):
        directory = self.run / "reviewed"
        tasks = [*self.plan["tasks"], {"id": "check", "role": "check", "goal": "verify", "files": []}]
        plan = {**self.plan, "tasks": tasks}
        edit = {"outcome": "edit", "summary": "Replace a",
                "edits": [{"path": "a.txt", "before": "before", "after": "approved"}]}
        satisfied = {"outcome": "satisfied", "summary": "Checked", "edits": []}
        with patch.object(sys, "stdin", io.StringIO(json.dumps(plan))), \
                patch.object(work, "PeerRPC") as transport, patch.object(work, "settle", side_effect=KeyboardInterrupt):
            rpc = transport.return_value.__enter__.return_value
            rpc.start_root.side_effect = ["first", "second", "third"]
            rpc.profiles = {}
            rpc.run_turns.side_effect = [
                {"first": json.dumps(edit), "second": json.dumps(satisfied), "third": json.dumps(satisfied)},
                dict.fromkeys(("first", "second", "third"), '{"approved":true,"reason":"Verified"}'),
            ]
            args = ["--workspace", str(self.root), "--run-dir", str(directory)]
            with self.assertRaises(KeyboardInterrupt):
                work.main([*args, "--plan", "-"])
        return directory, [*args, "--resume"]

    def test_status_reports_interrupted_rollback_without_dispatch_or_writes(self):
        directory, args = self.reviewed_wave()
        path = directory / "transaction.json"
        journal = work.load(path)
        for phase in ("rolling_back", "rolled_back"):
            journal.update(phase=phase, error="disk full")
            work.write_json(path, journal)
            for flags in ([], ["--compact"]):
                with self.subTest(phase=phase, flags=flags):
                    receipt = self.readonly_status([*args[:-1], *flags, "--resume"], 1)
                    self.assertEqual(receipt["status"], "failed")
                    self.assertEqual(receipt["transaction_phase"], phase)
                    self.assertIn("disk full", receipt["error"])
                    self.assertEqual(self.a.read_bytes(), b"before")
        journal["workspace"] = str(self.root.parent)
        work.write_json(path, journal)
        self.assertNotIn("disk full", json.dumps(self.readonly_status(args)))

    def test_wait_notices_rollback_before_the_final_receipt(self):
        directory, args = self.reviewed_wave()
        path = directory / "transaction.json"
        journal = work.load(path)
        path.unlink()
        progress = work.load(directory / "progress.json")
        work.write_json(directory / "progress.json", dict(progress, status="working"))

        def interrupted(seconds):
            pause.assert_called_once()
            work.write_json(path, dict(journal, phase="rolling_back", error="disk full"))

        with patch.object(work.time, "sleep", side_effect=interrupted) as pause:
            receipt = self.resume_offline([*args[:-1], "--status", "--compact", "--wait", "30"], 1)
            pause.assert_called_once()
        self.assertEqual(receipt["transaction_phase"], "rolling_back")
        self.assertIn("disk full", receipt["error"])
        self.assertFalse((directory / "result.json").exists())

    def test_resume_requires_the_original_plan_proposals_and_review_assignments(self):
        directory, args = self.reviewed_wave()
        for filename in ("proposals-1.json", "plan.json", "progress.json", "transaction.json"):
            with self.subTest(filename=filename):
                path = directory / filename
                original = path.read_bytes()
                data = work.load(path)
                if filename == "proposals-1.json":
                    data["a"]["edits"][0]["after"] = "different"
                elif filename == "plan.json":
                    data["tasks"][0]["goal"] = "different assignment"
                elif filename == "progress.json":
                    # Still independent, but now assigned to the wrong reviewer.
                    data["workers"][0]["reviewer_thread_id"] = "third"
                else:
                    del data["candidate_sha256"]
                work.write_json(path, data)
                try:
                    with redirect_stdout(io.StringIO()) as output:
                        self.assertEqual(work.main(args), 1)
                    self.assertIn("review", json.loads(output.getvalue())["error"].lower())
                    self.assertEqual(self.a.read_bytes(), b"before")
                finally:
                    path.write_bytes(original)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(work.main(args), 0)
        self.assertEqual(self.a.read_bytes(), b"approved")

    def test_missing_new_journal_fields_do_not_downgrade_a_reviewed_wave(self):
        directory, args = self.reviewed_wave()
        journal = work.load(directory / "transaction.json")
        del journal["candidate_sha256"], journal["review_sha256"]
        work.write_json(directory / "transaction.json", journal)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(work.main(args), 1)
        self.assertEqual(self.a.read_bytes(), b"before")

    def test_existing_file_hash_review_can_still_resume_after_upgrade(self):
        directory, args = self.reviewed_wave()
        for filename in ("progress.json", "transaction.json"):
            record = work.load(directory / filename)
            del record["review_sha256"]
            work.write_json(directory / filename, record)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(work.main(args), 0)
        self.assertEqual(self.a.read_bytes(), b"approved")

    def test_malformed_author_or_review_text_retries_only_that_worker(self):
        valid = json.dumps({"outcome": "satisfied", "summary": "Verified", "edits": []})
        verdict = json.dumps({"approved": True, "reason": "Verified"})
        for case, bad in (("depth", "[" * 3000 + "]" * 3000), ("encoding", valid.replace("Verified", r"\ud800"))):
            with self.subTest(case=case), patch.object(sys, "stdin", io.StringIO(json.dumps(self.plan))), \
                    patch.object(work, "PeerRPC") as transport, redirect_stdout(io.StringIO()) as out:
                rpc = transport.return_value.__enter__.return_value
                rpc.start_root.side_effect = ["first", "second"]
                rpc.profiles = {}
                rpc.run_turns.side_effect = [
                    {"first": bad, "second": valid}, {"first": valid},
                    {"first": verdict, "second": verdict.replace("Verified", r"\ud800")}, {"second": verdict},
                ]
                directory = self.run / case
                code = work.main(["--workspace", str(self.root), "--run-dir", str(directory), "--plan", "-"])
                self.assertEqual(code, 0, out.getvalue())
                self.assertEqual([set(c.args[0]) for c in rpc.run_turns.call_args_list],
                                 [{"first", "second"}, {"first"}, {"first", "second"}, {"second"}])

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
        rename = WorkspaceDirectory.rename
        def rename_race(directory, src, dest, expected):
            if (directory.path / src).resolve() == self.a.resolve():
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

    def test_draft_rejects_extra_proposal_and_edit_fields(self):
        task = self.plan["tasks"][0]
        hunk = {"path": "a.txt", "before": "before", "after": "after"}
        proposal = {"outcome": "edit", "summary": "Update a", "edits": [hunk]}
        self.assertEqual(work.draft(task, proposal, self.before), {"a.txt": b"after"})
        for level, invalid in (
            ("proposal", {**proposal, "unexpected": True}),
            ("edit", {**proposal, "edits": [{**hunk, "unexpected": True}]}),
        ):
            with self.subTest(level=level), self.assertRaisesRegex(ValueError, f"{level} contains unexpected fields"):
                work.draft(task, invalid, self.before)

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
            def start_root(self, profile=None, title=None):
                return uuid4().hex
            def run_turns(self, prompts, timeout, schema):
                if schema == work.REVIEW:
                    return {r: json.dumps({"approved": False, "reason":"require real evidence"}) for r in prompts}
                return {r: json.dumps({"outcome":"satisfied", "summary":"proposal", "edits":[]}) for r in prompts}
        result = {}
        with self.assertRaisesRegex(ValueError, "require real evidence"):
            work.collaborate(MockRPC(), self.plan, self.before, self.run, time.monotonic()+5, result,
                             project=self.root.name)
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
