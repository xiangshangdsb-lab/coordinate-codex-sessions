"""Interleavings seen while reviewing the recovery paths. No live hosts."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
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
from peer_files import WorkspaceDirectory
from test_research_reliability import Host, review, route, run, work


class LateEvidence(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.plan = {"goal": "compare", "cwd": str(self.root), "acceptance": "Verify samples",
                     "peers": [{"alias": "a"}, {"alias": "b"}],
                     "routes": [route("first", assignee="a"), route("second", assignee="b")]}

    def test_resending_an_undelivered_prompt_includes_new_handoffs(self):
        class Partial(Host):
            def run_turns(self, prompts, **options):
                first = next(k for k, v in prompts.items() if '"id":"first"' in v)
                super().run_turns({first: prompts[first]}, **options)
                raise KeyboardInterrupt

        prior = Partial(lambda item: work(item["context"], handoffs=["second"]))
        with self.assertRaises(KeyboardInterrupt):
            run(self.plan, self.root, prior, timeout_seconds=20)
        delivered = []

        def answer(item):
            ctx = item["context"]
            if "submission" in ctx:
                return review(ctx)
            delivered.append((item["route"]["id"], [r["from_route"] for r in ctx["cross_route_context"]]))
            return work(ctx)

        peer = Host(answer)
        peer.turns.update(prior.turns)
        result = run(self.plan, self.root, peer, timeout_seconds=20)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(delivered, [("second", ["first"])])
        with closing(sqlite3.connect(self.root / "board.sqlite3")) as db:
            states = db.execute("SELECT state FROM dispatches WHERE stage='work' AND task_id='second' ORDER BY id")
            self.assertEqual(list(states), [("obsolete",), ("applied",)])

    def test_unencodable_unverified_answer_cannot_mask_connection_failure(self):
        class Dropped(Host):
            def run_turns(self, prompts, **options):
                self.prompts.append(prompts)
                missing = {next(iter(prompts)): {"turn_id": "interrupted", "text": "fragment\udcff",
                                                 "reason": "permission evidence unavailable"}}
                raise PeerRPCError("Connection lost", unverified_replies=missing)

        peer = Dropped(None)
        result = run(self.plan, self.root, peer, timeout_seconds=20)
        self.assertEqual(result["status"], "transport_error")
        self.assertIn("Connection lost", result["message"])
        self.assertEqual(len(peer.prompts), 1)
        self.assertTrue(all(r["submission"] is None for r in result["routes"]))
        with closing(sqlite3.connect(self.root / "board.sqlite3")) as db:
            detail, = db.execute("SELECT detail FROM events WHERE kind='unverified_peer_reply'").fetchone()
            self.assertIn("fragment", json.dumps(json.loads(detail)))


class FileInterruption(unittest.TestCase):
    def test_rollback_does_not_undo_deletion_of_a_recovered_editor_copy(self):
        for driver in (develop, dsh_work):
            with self.subTest(driver=driver.__name__), tempfile.TemporaryDirectory() as tmp:
                root, run = Path(tmp) / "project", Path(tmp) / "receipt"
                root.mkdir()
                run.mkdir()
                first = root / "first"
                first.write_bytes(b"original")
                j = {"phase": "reviewed", "workspace": str(root), "baseline": {},
                     "attempted": 0, "bindings": {}, "changes": []}
                for name in ("first", "second"):
                    before, j["bindings"][name] = driver.files.snapshot(root, name)
                    j["baseline"][name] = driver.sha(before)
                    j["changes"].append({"path": name, "before": driver.encode(before),
                                         "after": driver.encode(b"approved"), "nonce": uuid4().hex})
                install, remove = driver.install_one, WorkspaceDirectory.remove

                def fail(project, name, *args):
                    if name == "second":
                        raise OSError("installation error")
                    install(project, name, *args)

                def interrupt(folder, name, expected):
                    if name.endswith("-undo.original"):
                        raise KeyboardInterrupt
                    remove(folder, name, expected)

                def resume():
                    driver.settle(root, run, driver.load(run / "transaction.json"))

                with patch.object(driver, "install_one", fail), patch.object(WorkspaceDirectory, "remove", interrupt):
                    with self.assertRaises(KeyboardInterrupt):
                        driver.settle(root, run, j)
                # Equivalent to a late save through a previously open handle.
                undo, = root.glob("*-undo.original")
                undo.write_bytes(b"editor copy")
                with self.assertRaises(ValueError):
                    resume()
                self.assertEqual(first.read_bytes(), b"editor copy")
                first.unlink()
                for _ in range(2):
                    with self.assertRaises(ValueError):
                        resume()
                    self.assertFalse(first.exists())
                    original, = root.glob("*.original")
                    self.assertEqual(original.read_bytes(), b"original")

    def test_ambiguous_link_error_cannot_revert_a_concurrent_deletion(self):
        import errno

        with tempfile.TemporaryDirectory() as tmp:
            root, run = Path(tmp) / "workspace", Path(tmp) / "run"
            root.mkdir()
            run.mkdir()
            file = root / "report.txt"
            file.write_bytes(b"old")
            before, binding = develop.files.snapshot(root, file.name)
            change = {"path": file.name, "before": develop.encode(before),
                      "after": develop.encode(b"new"), "nonce": uuid4().hex}
            journal = {"phase": "reviewed", "attempted": 0, "workspace": str(root),
                       "baseline": {file.name: develop.sha(before)},
                       "bindings": {file.name: binding}, "changes": [change]}
            link = WorkspaceDirectory.link

            def lost_result(*args):
                link(*args)
                self.assertEqual(file.read_bytes(), b"new")
                file.unlink()
                raise OSError(errno.EIO, "result unknown")

            with patch.object(WorkspaceDirectory, "link", lost_result), self.assertRaises(ValueError):
                develop.settle(root, run, journal)
            self.assertFalse(file.exists())
            backup, = root.glob("*.original")
            self.assertEqual(backup.read_bytes(), b"old")

    def test_refused_hardlink_restores_the_original_when_nothing_was_published(self):
        import errno

        for driver in (develop, dsh_work):
            with self.subTest(driver=driver.__name__), tempfile.TemporaryDirectory() as tmp:
                root, run = Path(tmp) / "workspace", Path(tmp) / "run"
                root.mkdir()
                run.mkdir()
                file = root / "report.txt"
                file.write_bytes(b"old")
                change = {"path": file.name, "before": driver.encode(b"old"),
                          "after": driver.encode(b"new"), "nonce": uuid4().hex}
                journal = {"phase": "reviewed", "attempted": 0, "workspace": str(root),
                           "baseline": {file.name: driver.sha(b"old")}, "changes": [change]}
                with patch.object(WorkspaceDirectory, "link", side_effect=OSError(errno.ENOTSUP, "no links")):
                    with self.assertRaises(ValueError):
                        driver.settle(root, run, journal)
                self.assertTrue(file.exists(), list(root.iterdir()))
                self.assertEqual(file.read_bytes(), b"old")
                self.assertEqual(list(root.iterdir()), [file])
                self.assertEqual(driver.load(run / "transaction.json")["phase"], "rolled_back")
