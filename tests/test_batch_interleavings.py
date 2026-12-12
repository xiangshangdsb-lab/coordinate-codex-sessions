"""Interleavings seen while reviewing the recovery paths. No live hosts."""
from contextlib import closing
from itertools import product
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

    def test_live_handoff_to_shared_prerequisite_is_independent_of_reply_order(self):
        for order in ("DS", "SD"):
            with self.subTest(order=order), tempfile.TemporaryDirectory() as folder:
                plan = {**self.plan, "cwd": folder, "routes": [route("A"), route("D", ["A"], assignee="a"),
                                                             route("S", ["A"], assignee="b")]}
                sent = []

                def reply(item):
                    name, ctx = item["route"]["id"], item["context"]
                    if "submission" in ctx:
                        return review(ctx)
                    sent.append(name)
                    return work(ctx, handoffs=["A"] if name == "S" else [], findings=name + str(sent.count(name)))

                class Ordered(Host):
                    def run_turns(self, prompts, **options):
                        responses = super().run_turns(prompts, **options)
                        if len(responses) == 2 and '"submission":' not in next(iter(prompts.values())):
                            names = {key: json.loads(prompt.split("Project task: ", 1)[1])["route"]["id"]
                                     for key, prompt in prompts.items()}
                            return {key: responses[key] for key in sorted(responses, key=lambda k: order.index(names[k]))}
                        return responses

                result = run(plan, Path(folder), Ordered(reply), timeout_seconds=20)
                self.assertEqual(result["status"], "completed")
                with closing(sqlite3.connect(Path(folder) / "board.sqlite3")) as db:
                    self.assertEqual([json.loads(row[0])["result"] for row in db.execute(
                        "SELECT detail FROM events WHERE task_id='D' AND kind='submit'")], ["D2"])

    def test_terminal_history_lookup_error_still_recovers_the_verified_sibling(self):
        class Stop(Host):
            def run_turns(self, prompts, **options):
                super().run_turns(prompts, **options)
                self.failed = next(key for key, prompt in prompts.items() if '"id":"first"' in prompt)
                raise KeyboardInterrupt

        prior = Stop(lambda item: work(item["context"], findings="retained"))
        with self.assertRaises(KeyboardInterrupt):
            run(self.plan, self.root, prior, timeout_seconds=20)

        class Recovery(Host):
            def find_turn(self, root, marker, **opts):
                if root == prior.failed:
                    raise PeerRPCError("permission mismatch", failed_turns={root: "permission mismatch\udcff"})
                return super().find_turn(root, marker, **opts)

        peer = Recovery(lambda _: self.fail("a terminal error must not trigger another turn"))
        peer.turns.update(prior.turns)
        for _ in range(2):
            result = run(self.plan, self.root, peer, timeout_seconds=20)
            self.assertEqual(result["status"], "peer_failed")
            self.assertIsNone(result["routes"][0]["submission"])
            self.assertEqual(result["routes"][1]["submission"]["findings"], "retained")


    def test_terminal_recovery_applies_ready_evidence_before_breaking_a_cycle(self):
        # C invalidates A. A therefore cannot invalidate B, even though A and B
        # initially appear to depend on each other's pending handoffs.
        plan = {**self.plan, "peers": [{"alias": x} for x in "abcd"],
                "routes": [route("P", assignee="a"), route("Q", assignee="b"), route("R", assignee="c"),
                           route("A", ["P"], assignee="a"), route("B", ["Q"], assignee="b"),
                           route("C", ["R"], assignee="c"), route("Z", ["R"], assignee="d")]}

        def reply(item):
            name, ctx = item["route"]["id"], item["context"]
            if "submission" in ctx:
                return review(ctx)
            return work(ctx, handoffs={"A": ["Q"], "B": ["P"], "C": ["P"]}.get(name, []), findings=name)

        class Stop(Host):
            def run_turns(self, prompts, **options):
                replies = super().run_turns(prompts, **options)
                if len(prompts) == 4:
                    root, prompt = next((k, p) for k, p in prompts.items() if '"id":"Z"' in p)
                    self.turns[root, prompt.splitlines()[0]] = {"status": "failed", "error": "terminal"}
                    raise KeyboardInterrupt
                return replies

        prior = Stop(reply)
        with self.assertRaises(KeyboardInterrupt):
            run(plan, self.root, prior, timeout_seconds=20)
        peer = Host(lambda _: self.fail("no automatic retry after a failed turn"))
        peer.turns.update(prior.turns)
        for _ in range(2):
            self.assertEqual(run(plan, self.root, peer, timeout_seconds=20)["status"], "peer_failed")
            with closing(sqlite3.connect(self.root / "board.sqlite3")) as db:
                self.assertEqual(dict(db.execute(
                    "SELECT task_id,state FROM dispatches WHERE task_id IN ('A','B','C','Z') AND stage='work'")),
                    {"A": "obsolete", "B": "applied", "C": "applied", "Z": "peer_failed"})

    def test_expired_lease_cannot_override_a_buffered_handoff_when_ordering_crosses_deadline(self):
        from auto_run import Run

        def respond(item):
            name, ctx = item["route"]["id"], item["context"]
            if "submission" in ctx:
                return review(ctx)
            return work(ctx, handoffs=["first" if name == "second" else "second"])

        class Stop(Host):
            def run_turns(self, prompts, **options):
                super().run_turns(prompts, **options)
                raise KeyboardInterrupt

        prior = Stop(respond)
        with self.assertRaises(KeyboardInterrupt):
            run(self.plan, self.root, prior, timeout_seconds=20)
        with closing(sqlite3.connect(self.root / "board.sqlite3")) as db, db:
            db.execute("UPDATE tasks SET lease_until=CASE WHEN id='first' THEN 1001 ELSE 1500 END")
        peer = Host(respond)
        peer.turns.update(prior.turns)
        clock = [1000]
        apply = Run.apply

        def expire(runner, job, *args, **kwargs):
            if job["state"] == "buffered" and not kwargs.get("buffer"):
                clock[0] = 1001
            return apply(runner, job, *args, **kwargs)

        with patch("time.time", side_effect=lambda: clock[0]), patch.object(Run, "apply", expire):
            result = run(self.plan, self.root, peer, timeout_seconds=20)
        self.assertEqual(result["status"], "completed")
        with closing(sqlite3.connect(self.root / "board.sqlite3")) as db:
            self.assertEqual(dict(db.execute(
                "SELECT task_id,state FROM dispatches WHERE attempt=1 AND stage='work'")),
                {"first": "obsolete", "second": "applied"})

    def test_recovery_waits_for_a_running_sibling_before_resending_a_missing_prompt(self):
        plan = {**self.plan, "peers": [{"alias": x} for x in "abc"],
                "routes": [route("A"), route("D", ["A"], assignee="a"),
                           route("S", ["A"], assignee="b"), route("U", ["A"], assignee="c")]}

        def respond(item):
            ctx = item["context"]
            if "submission" in ctx:
                return review(ctx)
            return work(ctx, handoffs=["A", "D"] if item["route"]["id"] == "S" else [])

        class Stop(Host):
            def run_turns(self, prompts, **options):
                if len(prompts) < 3:
                    return super().run_turns(prompts, **options)
                for key, prompt in prompts.items():
                    name = json.loads(prompt.split("Project task: ", 1)[1])["route"]["id"]
                    if name != "D":
                        super().run_turns({key: prompt}, **options)
                    if name == "U":
                        self.inflight = key, prompt.splitlines()[0]
                raise KeyboardInterrupt

        prior = Stop(respond)
        with self.assertRaises(KeyboardInterrupt):
            run(plan, self.root, prior, timeout_seconds=20)

        class Poll(Host):
            count = 0

            def find_turn(self, root, marker, **opts):
                if (root, marker) == prior.inflight:
                    self.count += 1
                    if self.count == 1:
                        return {"status": "inProgress", "live": True}
                return super().find_turn(root, marker, **opts)

        observed = []

        def monitor(item):
            if item["route"]["id"] == "D" and "submission" not in item["context"]:
                observed.append((peer.count, sorted(x["from_route"] for x in item["context"]["cross_route_context"])))
            return respond(item)

        peer = Poll(monitor)
        peer.turns.update(prior.turns)
        result = run(plan, self.root, peer, timeout_seconds=20, poll_interval=0.01)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(observed, [(2, ["A", "S"])])
        with closing(sqlite3.connect(self.root / "board.sqlite3")) as db:
            self.assertEqual(list(db.execute("SELECT state FROM dispatches WHERE task_id='D' "
                                             "AND stage='work' ORDER BY id")), [("obsolete",), ("applied",)])

    def test_recovery_combines_buffered_and_host_evidence_before_downstream_submission(self):
        for buffered in (set(), {"S"}, {"D"}, {"S", "D"}):
            with self.subTest(buffered=buffered), tempfile.TemporaryDirectory() as tmp:
                directory = Path(tmp).resolve()
                db = directory / "board.sqlite3"
                plan = {**self.plan, "cwd": str(directory), "routes": [
                    route("A"), route("D", ["A"], assignee="a"), route("S", ["A"], assignee="b")]}

                def reply(item):
                    context = item["context"]
                    if "submission" in context:
                        return review(context)
                    source = item["route"]["id"] == "S"
                    return work(context, handoffs=["A"] if source else [], findings="prior " + item["route"]["id"])

                class Stop(Host):
                    def run_turns(self, prompts, **options):
                        answers = super().run_turns(prompts, **options)
                        if len(prompts) == 2:
                            with closing(sqlite3.connect(db)) as conn, conn:
                                for key, prompt in prompts.items():
                                    route_id = json.loads(prompt.split("Project task: ", 1)[1])["route"]["id"]
                                    if route_id in buffered:
                                        conn.execute("UPDATE dispatches SET state='buffered', output=? WHERE prompt=?",
                                                     (answers[key], prompt))
                            raise KeyboardInterrupt
                        return answers

                host = Stop(reply)
                with self.assertRaises(KeyboardInterrupt):
                    run(plan, directory, host, timeout_seconds=30)
                restored = Host(lambda item: reply(item) if "submission" in item["context"]
                                else work(item["context"], findings="current " + item["route"]["id"]))
                restored.turns.update(host.turns)
                result = run(plan, directory, restored, timeout_seconds=30)
                self.assertEqual(result["status"], "completed")
                with closing(sqlite3.connect(db)) as conn:
                    submissions = [json.loads(r[0])["result"] for r in conn.execute(
                        "SELECT detail FROM events WHERE task_id='D' AND kind='submit' ORDER BY id")]
                    self.assertEqual(submissions, ["current D"])
                    states = list(conn.execute("SELECT state FROM dispatches WHERE task_id='D' "
                                               "AND stage='work' ORDER BY id"))
                    self.assertEqual(states, [("obsolete",), ("applied",)])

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
    def test_atomic_save_while_discarding_original_is_detected_by_both_editions(self):
        for driver in (develop, dsh_work):
            with self.subTest(driver=driver.__name__), tempfile.TemporaryDirectory() as tmp:
                root, run = Path(tmp) / "workspace", Path(tmp) / "run"
                root.mkdir()
                run.mkdir()
                target, editor = root / "report", root / "editor.save"
                target.write_bytes(b"old")
                editor.write_bytes(b"concurrent save")
                before, binding = driver.files.snapshot(root, target.name)
                change = dict(path=target.name, nonce=uuid4().hex, before=driver.encode(before),
                              after=driver.encode(b"new"))
                j = dict(phase="reviewed", attempted=0, workspace=str(root), baseline={target.name: driver.sha(before)},
                         bindings={target.name: binding}, changes=[change])
                remove = WorkspaceDirectory.remove
                attempted = []

                def save(directory, name, identity):
                    if name.endswith((".original", ".stage")) and not attempted:
                        attempted.append(name)
                        try:
                            editor.replace(target)
                        except PermissionError:
                            pass  # Replacement may be excluded by a host lock.
                    remove(directory, name, identity)

                error = None
                with patch.object(WorkspaceDirectory, "remove", save):
                    try:
                        driver.settle(root, run, j)
                    except ValueError as exc:
                        error = exc
                self.assertTrue(attempted)
                if editor.exists():
                    self.assertEqual(target.read_bytes(), b"new")
                    continue
                self.assertIsNotNone(error)
                for _ in range(2):
                    self.assertEqual(target.read_bytes(), b"concurrent save")
                    self.assertTrue(any(p.read_bytes() == before for p in (*root.glob("*.original"), *run.glob("*.original"))))
                    with self.assertRaises(ValueError):
                        driver.settle(root, run, driver.load(run / "transaction.json"))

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

    def test_failed_intent_save_restores_original_before_any_link(self):
        for driver in (develop, dsh_work):
            with self.subTest(driver=driver.__name__), tempfile.TemporaryDirectory() as tmp:
                root, run = Path(tmp) / "workspace", Path(tmp) / "run"
                root.mkdir()
                run.mkdir()
                target = root / "target"
                target.write_bytes(b"original")
                change = dict(path=target.name, nonce=uuid4().hex, before=driver.encode(b"original"),
                              after=driver.encode(b"reviewed"))
                j = dict(phase="reviewed", attempted=0, workspace=str(root),
                         baseline={target.name: driver.sha(b"original")}, changes=[change])
                write = driver.write_json
                interrupted = False

                def fail_once(path, value):
                    nonlocal interrupted
                    evidence = value.get("auxiliary", {}).get(change["nonce"], {})
                    if not interrupted and evidence.get("publication") == "publishing":
                        interrupted = True
                        raise OSError("journal write failed")
                    write(path, value)

                with patch.object(driver, "write_json", fail_once), patch.object(WorkspaceDirectory, "link") as link:
                    with self.assertRaises(ValueError):
                        driver.settle(root, run, j)
                self.assertTrue(interrupted)
                link.assert_not_called()
                self.assertTrue(target.exists())
                self.assertEqual(target.read_bytes(), b"original")
                self.assertEqual(driver.load(run / "transaction.json")["phase"], "rolled_back")
                self.assertEqual(list(root.iterdir()), [target])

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

        refusals = [errno.ENOTSUP]
        if sys.platform.startswith("linux"):
            refusals.extend([errno.EDQUOT, errno.EROFS])
        for driver, code in product((develop, dsh_work), refusals):
            with self.subTest(driver=driver.__name__, code=code), tempfile.TemporaryDirectory() as tmp:
                root, run = Path(tmp) / "workspace", Path(tmp) / "run"
                root.mkdir()
                run.mkdir()
                file = root / "report.txt"
                file.write_bytes(b"old")
                change = {"path": file.name, "before": driver.encode(b"old"),
                          "after": driver.encode(b"new"), "nonce": uuid4().hex}
                journal = {"phase": "reviewed", "attempted": 0, "workspace": str(root),
                           "baseline": {file.name: driver.sha(b"old")}, "changes": [change]}
                # Inject an explicit local refusal independently of the CI runner's mount.
                with patch.object(develop.files, "_local_linux_link_errors", return_value=True, create=True), \
                        patch.object(WorkspaceDirectory, "link", side_effect=OSError(code, "link refused")):
                    with self.assertRaises(ValueError):
                        driver.settle(root, run, journal)
                self.assertTrue(file.exists(), list(root.iterdir()))
                self.assertEqual(file.read_bytes(), b"old")
                self.assertEqual(list(root.iterdir()), [file])
                self.assertEqual(driver.load(run / "transaction.json")["phase"], "rolled_back")
