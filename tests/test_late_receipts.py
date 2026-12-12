"""Exercise the late evidence and interrupted-cleanup cases at the public entry points."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "tests")]

import develop
import dsh_work
from peer_rpc import PeerRPCError
import test_cleanup_store as fixtures
from test_research_reliability import Host, route, run, work


class TerminalRecovery(unittest.TestCase):
    def test_one_unreadable_history_does_not_hide_terminal_siblings(self):
        from contextlib import closing
        import sqlite3

        for order in ("UFV", "FVU"):
            for buffered in (True, False):
                with self.subTest(order=order, buffered=buffered), tempfile.TemporaryDirectory() as temp:
                    root = Path(temp)
                    plan = {"goal": "check", "cwd": temp, "acceptance": "verify", "peers": [{"alias": a} for a in "abc"],
                            "routes": [route(name, assignee=a) for a, name in zip("abc", order)]}
                    labels = {}

                    class Stop(Host):
                        def run_turns(self, prompts, **options):
                            texts = super().run_turns(prompts, **options)
                            for uid, prompt in prompts.items():
                                name = json.loads(prompt.split("Project task: ", 1)[1])["route"]["id"]
                                labels[uid] = name
                                if name == "F":
                                    self.turns[uid, prompt.splitlines()[0]] = {"status": "failed", "error": "terminal"}
                                if name == "V" and buffered:
                                    with closing(sqlite3.connect(root / "board.sqlite3")) as db, db:
                                        db.execute("UPDATE dispatches SET state='buffered', output=? WHERE prompt=?",
                                                   (texts[uid], prompt))
                            raise KeyboardInterrupt

                    class Recover(Host):
                        def find_turn(self, uid, marker, **options):
                            if labels[uid] == "U":
                                raise PeerRPCError("isolated history failure")
                            return super().find_turn(uid, marker, **options)

                    prior = Stop(lambda item: work(item["context"], findings="verified"))
                    with self.assertRaises(KeyboardInterrupt):
                        run(plan, root, prior, timeout_seconds=20)
                    reader = Recover(lambda _: self.fail("no resends on a failed or uncertain turn"))
                    reader.turns.update(prior.turns)
                    for _ in range(2):
                        result = run(plan, root, reader, timeout_seconds=20)
                        self.assertEqual(result["status"], "peer_failed")
                        rows = {r["id"]: r for r in result["routes"]}
                        self.assertEqual(rows["V"]["result"], "verified")
                        self.assertIsNone(rows["U"]["submission"])
                        self.assertTrue(result["unconfirmed_peers"])
                        self.assertIn("terminal", result["message"])

    def test_live_independent_result_survives_failure_and_unconfirmed_sibling(self):
        class Partial(Host):
            calls = 0

            def run_turns(self, prompts, **options):
                self.calls += 1
                groups = {json.loads(p.split("Project task: ", 1)[1])["route"]["id"]: (k, p)
                          for k, p in prompts.items()}
                verified = super().run_turns(dict([groups["D"]]), **options)
                failed, prompt = groups["F"]
                self.turns[failed, prompt.splitlines()[0]] = {"status": "failed", "error": "offline"}
                if cold:
                    raise KeyboardInterrupt
                raise PeerRPCError("offline", completed_replies=verified, failed_turns={failed: "offline"})

        for order in ("DFU", "UFD"):
            for cold in (False, True):
                with self.subTest(cold=cold, order=order), tempfile.TemporaryDirectory() as folder:
                    host = Partial(lambda item: work(item["context"], findings="verified"))
                    plan = {"goal": "compare", "cwd": folder, "acceptance": "verify",
                            "peers": [{"alias": key.lower()} for key in order],
                            "routes": [route(key, assignee=key.lower()) for key in order]}
                    if cold:
                        with self.assertRaises(KeyboardInterrupt):
                            run(plan, Path(folder), host, timeout_seconds=15)
                    for _ in range(2):
                        report = run(plan, Path(folder), host, timeout_seconds=15)
                        self.assertEqual(report["status"], "peer_failed")
                        rows = {r["id"]: r for r in report["routes"]}
                        self.assertEqual(rows["D"]["result"], "verified")
                        self.assertIsNone(rows["F"]["submission"])
                        self.assertIsNone(rows["U"]["submission"])
                        self.assertEqual(host.calls, 1)

    def test_both_development_entry_points_persist_malformed_host_diagnostics(self):
        for driver in (develop, dsh_work):
            with self.subTest(driver=driver.__name__), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                project, receipt = base / "source", base / "run"
                project.mkdir()
                plan = base / "plan.json"
                plan.write_text(json.dumps({"goal": "pair", "tasks": [
                    {"id": name, "title": name, "files": [name + ".txt"], "goal": "check"}
                    for name in ("first", "other")]}), encoding="utf-8")
                a, b = str(uuid4()), str(uuid4())
                output = io.StringIO()
                with patch.object(driver, "PeerRPC") as factory, redirect_stdout(output), redirect_stderr(io.StringIO()):
                    host = factory.return_value.__enter__.return_value
                    host.start_root.side_effect = [a, b]
                    host.profiles = {}
                    host.permissions = {}
                    host.run_turns.side_effect = PeerRPCError("failure\udcff", completed_replies={a: "verified"},
                                                             failed_turns={b: "failure\udcff"})
                    code = driver.main(["--workspace", str(project), "--run-dir", str(receipt), "--plan", str(plan)])
                self.assertEqual(code, 1)
                host.run_turns.assert_called_once()
                self.assertTrue((receipt / "result.json").is_file(), output.getvalue())
                result = json.loads((receipt / "result.json").read_text("utf-8"))
                self.assertEqual(json.loads(output.getvalue()), result)
                self.assertEqual(result["status"], "failed")
                self.assertIn("failure", result["error"])
                result["error"].encode("utf-8")
                self.assertEqual(json.loads((receipt / "partial-authors-1.json").read_bytes()), {a: "verified"})
                self.assertFalse(any(project.iterdir()))


class CleanupEvidence(unittest.TestCase):
    def test_checkpoint_failure_cannot_hide_a_reappearing_transcript(self):
        import os

        c = fixtures.CleanupStoreTests()
        c.setUp()
        self.addCleanup(c.doCleanups)
        receipt = c.run_dir / "session-store.json"
        saved = os.replace
        failed = []

        def fail_once(source, dest):
            if not failed and dest == receipt:
                entries = json.loads(Path(source).read_bytes())["trees"][c.root]
                if entries.get(c.root, {}).get("confirmed_absent"):
                    failed.append(True)
                    raise PermissionError("busy on first absence checkpoint")
            return saved(source, dest)

        def delete(*args, **kwargs):
            c.content = c.paths[c.root].read_bytes()
            result = c.delete_source(*args, **kwargs)
            c.lock.touch()
            return result

        c.cli.side_effect = delete
        with patch.object(os, "replace", fail_once):
            self.assertEqual(c.start()["status"], "pending")
        self.assertTrue(failed)
        c.lock.unlink()
        c.paths[c.root].write_bytes(c.content)
        self.assertEqual(c.invoke("finish")["status"], "pending")
        c.paths[c.root].unlink()
        for _ in range(2):
            self.assertEqual(c.invoke("finish")["status"], "pending")
            self.assertTrue(any(row[1] == c.root for row in c.rows()))
        c.cli.assert_called_once()

    def test_transcript_reappearance_during_pin_or_lock_hold_revokes_catalog_authority(self):
        for blocker in ("pin", "lock"):
            for revived in (True, False):
                with self.subTest(blocker=blocker, revived=revived):
                    c = fixtures.CleanupStoreTests()
                    c.setUp()
                    try:
                        preferences = c.home / ".codex-global-state.json"
                        original = preferences.read_bytes()

                        def dispatch(*args, **kwargs):
                            c.content = c.paths[c.root].read_bytes()
                            result = c.delete_source(*args, **kwargs)
                            if blocker == "pin":
                                preferences.write_text(json.dumps({"pinned-thread-ids": [c.root]}), encoding="utf-8")
                            else:
                                c.lock.touch()
                            return result

                        c.cli.side_effect = dispatch
                        self.assertEqual(c.start()["status"], "pending")
                        if revived:
                            c.paths[c.root].write_bytes(c.content)
                            self.assertEqual(c.invoke("finish")["status"], "pending")
                            c.paths[c.root].unlink()
                        preferences.write_bytes(original)
                        c.lock.unlink(missing_ok=True)
                        self.assertEqual(c.invoke("finish")["status"], "pending" if revived else "complete")
                        self.assertEqual(any(row[1] == c.root for row in c.rows()), revived)
                        c.cli.assert_called_once()
                        c.command.assert_called_once()
                    finally:
                        c.doCleanups()


class DisposableShutdown(unittest.TestCase):
    def test_slow_local_tool_keeps_transport_open_for_bounded_test_interrupt(self):
        import os
        from threading import Event
        import time
        import peer_rpc
        from unittest.mock import Mock

        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, CODEX_TEAM_TEST_RUN=folder):
            rpc = peer_rpc.PeerRPC(Path(folder), codex=sys.executable, team_members=True, register_v1_roots=True)
            a, b = str(uuid4()), str(uuid4())
            with patch("test_cleanup.record_created", return_value=""):
                for uid in (a, b):
                    rpc._register_root({"thread": {"id": uid, "sessionId": uid, "ephemeral": False}}, created=True)

            interruptions = []
            unblocked, closed = Event(), Event()

            def send(line):
                msg = json.loads(line)
                root = msg["params"]["threadId"]
                turn = {"id": "turn-" + root, "status": "completed", "items": [
                    {"type": "agentMessage", "phase": "final_answer", "text": "verified"}]}
                if msg["method"] == "turn/start":
                    rpc.messages.put({"id": msg["id"], "result": {"turn": {"id": turn["id"]}}})
                    if root == b:
                        rpc.messages.put({"id": 501, "method": "item/tool/call",
                                          "params": {"threadId": root, "tool": "workspace_read", "arguments": {}}})
                        return
                else:
                    interruptions.append((msg["method"], root, msg["params"]["turnId"]))
                    turn["status"] = "interrupted"
                rpc.messages.put({"method": "turn/completed", "params": {"threadId": root, "turn": turn}})

            process = rpc.process = Mock()
            process.stdin.write.side_effect = send
            process.stdin.close.side_effect = closed.set
            process.kill.side_effect = closed.set
            process.wait.side_effect = lambda timeout=None: closed.wait(timeout=timeout)
            process.poll.side_effect = lambda: 0 if closed.is_set() else None

            try:
                start = time.monotonic()
                with patch.object(rpc, "_tool_response", side_effect=lambda _: unblocked.wait(timeout=6)):
                    with self.assertRaises(PeerRPCError) as caught:
                        rpc.run_turns({a: "fast", b: "slow"}, timeout=1.5)
                self.assertLess(time.monotonic() - start, 2.5)
                self.assertEqual(caught.exception.completed_replies, {a: "verified"})
                self.assertEqual(interruptions, [("turn/interrupt", b, "turn-" + b)])
            finally:
                unblocked.set()
                rpc.close()


class PosixEditor(unittest.TestCase):
    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux without file leases")
    def test_unleased_cleanup_never_republishes_an_editor_deletion(self):
        import errno
        import fcntl
        import install_files
        from peer_files import WorkspaceDirectory, bind_workspace

        real = fcntl.fcntl
        rename, remove = WorkspaceDirectory.rename, WorkspaceDirectory.remove

        def unsupported(fd, operation, *args):
            if operation == fcntl.F_SETLEASE:
                raise OSError(errno.ENOTSUP, "no leases")
            return real(fd, operation, *args)

        for driver in (develop, dsh_work, install_files):
            with self.subTest(driver=driver.__name__), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                project, run = base / "project", base / "run"
                project.mkdir()
                public, saved = project / "file", project / "moved"
                public.write_bytes(b"old")
                actions = []

                def move_away():
                    editor = project / "next"
                    editor.write_bytes(b"second save")
                    editor.replace(public)
                    public.rename(saved)
                    actions.append("moved")

                def during_rename(directory, source, target, expected):
                    rename(directory, source, target, expected)
                    if source == public.name and target.endswith(".held"):
                        move_away()

                def during_remove(directory, item, expected):
                    if item.endswith(".keep") and not actions:
                        public.write_bytes(b"first save")
                        move_away()
                    remove(directory, item, expected)

                def apply():
                    if driver is install_files:
                        ws = bind_workspace(project)
                        install_files.commit(ws, project / "pending",
                                             [(public, install_files.preflight(ws, public), b"approved")])
                    else:
                        run.mkdir()
                        old, binding = driver.files.snapshot(project, public.name)
                        change = dict(path=public.name, nonce=uuid4().hex, before=driver.encode(old),
                                      after=driver.encode(b"approved"))
                        driver.settle(project, run, dict(phase="reviewed", attempted=0, workspace=str(project),
                                                         changes=[change], baseline={public.name: driver.sha(old)},
                                                         bindings={public.name: binding}))

                with patch.object(fcntl, "fcntl", unsupported), patch.object(WorkspaceDirectory, "rename", during_rename), \
                        patch.object(WorkspaceDirectory, "remove", during_remove):
                    with self.assertRaises(ValueError):
                        apply()
                self.assertEqual(actions, ["moved"])
                self.assertEqual(saved.read_bytes(), b"second save")
                self.assertFalse(public.exists())
                self.assertTrue(any(p.read_bytes() == b"first save" for p in base.rglob("*") if p.is_file()))
                if driver is not install_files:
                    for _ in range(2):
                        with self.assertRaises(ValueError):
                            driver.settle(project, run, driver.load(run / "transaction.json"))
                        self.assertFalse(public.exists())

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux no-lease recovery")
    def test_interrupted_cleanup_recovers_private_candidate_or_keeps_an_editor_replacement(self):
        import errno
        import fcntl
        from peer_files import WorkspaceDirectory

        real_fcntl, remove = fcntl.fcntl, WorkspaceDirectory.remove

        def unsupported(fd, op, *args):
            if op == fcntl.F_SETLEASE:
                raise OSError(errno.ENOTSUP, "no read leases")
            return real_fcntl(fd, op, *args)

        for driver in (develop, dsh_work):
            for changed in (False, True):
                with self.subTest(driver=driver.__name__, changed=changed), tempfile.TemporaryDirectory() as tmp:
                    root, receipt = Path(tmp) / "project", Path(tmp) / "run"
                    root.mkdir()
                    receipt.mkdir()
                    file = root / "report"
                    file.write_bytes(b"original")
                    old, binding = driver.files.snapshot(root, file.name)
                    item = dict(path=file.name, nonce=uuid4().hex, before=driver.encode(old),
                                after=driver.encode(b"approved"))
                    journal = dict(phase="reviewed", attempted=0, workspace=str(root), changes=[item],
                                   baseline={file.name: driver.sha(old)}, bindings={file.name: binding})

                    def interrupt(parent, source, identity):
                        remove(parent, source, identity)
                        if source.endswith(".stage") and journal["phase"] == "committed":
                            raise KeyboardInterrupt

                    def resume():
                        driver.settle(root, receipt, driver.load(receipt / "transaction.json"))

                    with patch.object(fcntl, "fcntl", unsupported):
                        with patch.object(WorkspaceDirectory, "remove", interrupt), self.assertRaises(KeyboardInterrupt):
                            driver.settle(root, receipt, journal)
                        self.assertEqual(file.read_bytes(), b"approved")
                        if changed:
                            swap = root / "editor"
                            swap.write_bytes(b"editor")
                            swap.replace(file)
                            with self.assertRaises(ValueError):
                                resume()
                            self.assertEqual(file.read_bytes(), b"editor")
                            file.unlink()
                            with self.assertRaises(ValueError):
                                resume()
                            self.assertFalse(file.exists())
                        else:
                            resume()
                            resume()
                            self.assertEqual(list(root.iterdir()), [file])
                            self.assertEqual(file.read_bytes(), b"approved")
                            self.assertEqual(file.stat().st_nlink, 1)
                            # A fresh alias created after successful teardown is not owned by this run.
                            import os
                            suffix = item["nonce"]
                            prefix = ".codex-wave-" if driver is develop else ".dsh-"
                            alias = root / (prefix + suffix + ".stage.keep")
                            os.link(file, alias)
                            with self.assertRaises(ValueError):
                                resume()
                            self.assertTrue(alias.samefile(file))
                        self.assertTrue(any(p.read_bytes() == old for p in receipt.glob("*.original")))

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux mount without read leases")
    def test_editor_write_and_atomic_replacement_preserve_both_results_without_leases(self):
        import errno
        import fcntl
        import os
        import install_files
        from peer_files import bind_workspace, WorkspaceDirectory

        fn = fcntl.fcntl

        def unsupported(fd, op, *args):
            if op == fcntl.F_SETLEASE:
                raise OSError(errno.ENOTSUP, "no leases on this mount")
            return fn(fd, op, *args)

        for driver in (develop, dsh_work, install_files):
            with self.subTest(driver=driver.__name__), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                root, receipt = base / "project", base / "run"
                root.mkdir()
                name, temp = root / "report.txt", root / "editor.save"
                temp.write_bytes(b"atomic replacement")
                remove, edited = WorkspaceDirectory.remove, []

                def concurrent(directory, entry, expected):
                    if entry.endswith(".stage") or entry == "new":
                        with name.open("r+b", buffering=0) as file:
                            file.write(b"concurrent write")
                            os.fsync(file.fileno())
                            temp.replace(name)
                            edited.append(name)
                            return remove(directory, entry, expected)
                    return remove(directory, entry, expected)

                def apply():
                    if driver is install_files:
                        install_files.commit(bind_workspace(root), receipt, [(name, None, b"initial")])
                    else:
                        receipt.mkdir()
                        old, binding = driver.files.snapshot(root, name.name)
                        item = dict(path=name.name, nonce=uuid4().hex, before=driver.encode(old),
                                    after=driver.encode(b"initial"))
                        journal = dict(phase="reviewed", attempted=0, workspace=str(root), changes=[item],
                                       baseline={name.name: driver.sha(old)}, bindings={name.name: binding})
                        driver.settle(root, receipt, journal)

                error = None
                with patch.object(fcntl, "fcntl", unsupported), patch.object(WorkspaceDirectory, "remove", concurrent):
                    try:
                        apply()
                    except ValueError as exc:
                        error = exc
                if not edited:
                    # An exclusive rename removes this race window entirely.
                    self.assertIsNone(error)
                    self.assertEqual(name.read_bytes(), b"initial")
                    self.assertEqual(name.stat().st_nlink, 1)
                    self.assertEqual(temp.read_bytes(), b"atomic replacement")
                    self.assertFalse(list(root.rglob("*.stage")))
                    continue
                self.assertIsNotNone(error)
                self.assertEqual(edited, [name])
                self.assertEqual(name.read_bytes(), b"atomic replacement")
                self.assertTrue(any(p.read_bytes() == b"concurrent write" for p in base.rglob("*") if p.is_file()))
