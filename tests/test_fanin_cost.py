"""Bound fan-in prompt lifetimes and repeated decoding while preserving evidence.

Exercise the public runner with eight members, a full sibling batch and one
dependent task. Keep original check points before dispatch and application.
"""
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from test_research_reliability import Host, review, route, work
import auto
import auto_run
import board


class FaninCost(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name).resolve()
        self.names = [f"r{i}" for i in range(8)]
        self.plan = auto.normalize(
            dict(goal="Collect", acceptance="Verify", peers=[{"alias": x} for x in "abcdefgh"],
                 routes=[route(name) for name in self.names] + [route("join", self.names)]),
            self.path)
        self.body = "Long unique finding\n 证据 🚩 " * 340

    def answer(self, data):
        name, ctx = data["route"]["id"], data["context"]
        expected = self.names if name == "join" else []
        rows = ctx["cross_route_context"]
        self.assertEqual(sorted(item["from_route"] for item in rows), expected)
        for item in rows:
            self.assertEqual(item["review_state"], "accepted")
            self.assertEqual(item["findings"], self.body + item["from_route"])
            self.assertEqual(item["evidence"][0]["observation"], item["findings"])
        value = work(ctx, findings=self.body + name)
        if "submission" in ctx:
            self.assertEqual(ctx["submission"], value)
            return review(ctx)
        return value

    def test_long_evidence_reaches_each_stage_and_survives_replay(self):
        host = Host(self.answer)
        result = auto_run.run(self.plan, self.path, host)
        self.assertEqual(result["status"], "completed", result["message"])
        self.assertEqual(len(host.prompts), 18)
        self.assertTrue(all(item["owner"] != item["reviewer"] for item in result["routes"]))
        replay = Host(lambda _: self.fail("Repeated a completed action"))
        again = auto_run.run(self.plan, self.path, replay)
        self.assertEqual(again["routes"], result["routes"])
        self.assertFalse(replay.prompts)

    def test_ordering_a_batch_decodes_each_original_at_most_once_before_application(self):
        # The transport uses json.dumps defaults. Count only its work answers
        # crossing the JSON decoder, not prompts or normalized board records.
        raw_answers = set()
        decoded = 0
        original = json.loads

        def answer(data):
            value = self.answer(data)
            if "findings" in value:
                raw_answers.add(json.dumps(value))
            return value

        def observe(value, *args, **kwargs):
            nonlocal decoded
            if isinstance(value, str) and value in raw_answers:
                decoded += 1
            return original(value, *args, **kwargs)

        with patch.object(json, "loads", observe):
            result = auto_run.run(self.plan, self.path, Host(answer))
        self.assertEqual(result["status"], "completed", result["message"])
        self.assertEqual(len(raw_answers), len(result["routes"]))
        self.assertGreaterEqual(decoded, len(raw_answers))
        self.assertLessEqual(decoded, 2 * len(raw_answers))

    def test_late_callbacks_keep_no_finished_prompts_and_cannot_reopen_a_delivery(self):
        import weakref

        class Text(str):
            pass

        overlap = []

        def tagged(cursor, values):
            if any(isinstance(x, str) and x.startswith("Codex group dispatch ") for x in values):
                overlap.append(sum(ref() is not None for ref in refs))
            return sqlite3.Row(cursor, tuple(
                Text(x) if isinstance(x, str) and x.startswith("Codex group dispatch ") else x
                for x in values))

        connect = board.connect

        def instrument(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.row_factory = tagged
            return db

        refs, callbacks = [], []

        class Team(Host):
            team_members = True
            supports_dispatch_events = True
            dispatch_event = None

            def run_turns(self, prompts, **options):
                callback = self.dispatch_event
                for thread, prompt in prompts.items():
                    refs.append(weakref.ref(prompt))
                    callbacks.append((callback, thread))
                    callback(thread, "sending", None)
                    callback(thread, "started", f"turn-{len(callbacks)}")
                responses = super().run_turns(prompts, **options)
                for thread, output in responses.items():
                    callback(thread, "verified", output)
                return responses

        peer = Team(self.answer)
        with patch.object(board, "connect", instrument):
            result = auto_run.run(self.plan, self.path, peer)
        self.assertEqual(result["status"], "completed", result["message"])
        self.assertEqual(len(refs), 18)
        self.assertIsNone(peer.dispatch_event)
        self.assertEqual(sum(ref() is not None for ref in refs), 0)
        self.assertEqual(max(overlap), 0, "A finished batch is still retained when the next prompt loads")
        for callback, thread in callbacks:
            callback(thread, "started", "late")
        self.assertEqual(auto_run.run(self.plan, self.path, peer)["routes"], result["routes"])
        self.assertEqual(len(refs), 18)

    def test_dispatch_keeps_one_body_when_the_requested_scope_already_matches(self):
        import tracemalloc

        goal = "g" * 500_000 + auto_run.ISOLATED_RESEARCH_SCOPE
        plan = auto.normalize(dict(goal=goal, acceptance="Check", routes=[route("single")]), self.path)
        extra = []

        class Team(Host):
            team_members = True

            def run_turns(self, prompts, **options):
                # Count live allocations only, before parsing the full body.
                extra.append(tracemalloc.get_traced_memory()[0] - before)
                return super().run_turns(prompts, **options)

        peer = Team(self.answer)
        runner = auto_run.Run(plan, self.path, peer, 30, 2, 0)
        runner.setup()
        peers = runner.ensure_peers()
        runner.seed_tasks()
        pending = runner.schedule()
        tracing = tracemalloc.is_tracing()
        try:
            if not tracing:
                tracemalloc.start()
            before = tracemalloc.get_traced_memory()[0]
            runner.dispatch(pending, peers)
        finally:
            if not tracing:
                tracemalloc.stop()
        self.assertEqual(peer.prompts[0]["goal"], goal)
        self.assertLess(extra[0], len(goal) // 2)

    def test_legacy_ready_prompt_migrates_only_the_exact_scope_line_on_cold_resume(self):
        goal = "Keep the literal scope as data " + auto_run.ISOLATED_RESEARCH_SCOPE
        plan = auto.normalize(dict(goal=goal, acceptance="Check", routes=[route("single")]), self.path)
        runner = auto_run.Run(plan, self.path, Host(self.answer), 30, 2, 0)
        runner.setup()
        runner.ensure_peers()
        runner.seed_tasks()
        original = runner.schedule()[0]["prompt"]
        self.assertEqual(original.split("\n")[2], auto_run.ISOLATED_RESEARCH_SCOPE)
        delivered = []

        class Team(Host):
            team_members = True

            def run_turns(self, prompts, **options):
                delivered.extend(prompts.values())
                return super().run_turns(prompts, **options)

        result = auto_run.run(plan, self.path, Team(self.answer))
        self.assertEqual(result["status"], "completed", result["message"])
        self.assertEqual(delivered[0], original.replace(
            auto_run.ISOLATED_RESEARCH_SCOPE, auto_run.TEAM_RESEARCH_SCOPE, 1))
        with auto_run.transaction(runner.db, write=False) as db:
            self.assertEqual(db.execute("SELECT prompt FROM dispatches WHERE id=1").fetchone()[0], original)
            self.assertIsNone(runner.next_buffered(db, [], (), {}))

    def test_changed_sibling_reorders_legacy_work_but_rolls_back_verified_work(self):
        # A trigger can change the next row without ending this ordering pass.
        # The old unverified protocol must see the new handoff. Under verified
        # delivery, reject the changed bytes and retain the original batch.
        for verified in (False, True):
            with self.subTest(verified=verified), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp).resolve()
                db = folder / "board.sqlite3"
                plan = auto.normalize(dict(goal="Collect", acceptance="Check",
                                           peers=[{"alias": x} for x in "abc"],
                                           routes=[route(name) for name in self.names[:3]]), folder)

                class Peer(Host):
                    team_members = verified
                    supports_dispatch_events = verified
                    dispatch_event = None

                    def run_turns(self, prompts, **options):
                        if not self.prompts:
                            changed = json.dumps(work({"cross_route_context": []}, handoffs=["r1"]))
                            with auto_run.transaction(db) as conn:
                                quoted = conn.execute("SELECT quote(?)", (changed,)).fetchone()[0]
                                conn.execute("CREATE TRIGGER new_input AFTER INSERT ON events "
                                             "WHEN NEW.kind='submit' AND NEW.task_id='r0' "
                                             f"BEGIN UPDATE dispatches SET output={quoted} "
                                             "WHERE state='buffered' AND task_id='r2'; END")
                        if verified:
                            for thread in prompts:
                                self.dispatch_event(thread, "sending", None)
                                self.dispatch_event(thread, "started", f"{thread}-{len(self.prompts)}")
                        replies = super().run_turns(prompts, **options)
                        if verified:
                            for thread, reply in replies.items():
                                self.dispatch_event(thread, "verified", reply)
                        return replies

                def answer(data):
                    ctx = data["context"]
                    return review(ctx) if "submission" in ctx else work(ctx)

                peer = Peer(answer)
                if verified:
                    with self.assertRaisesRegex(auto_run.AutoRunError, "Buffered reply differs"):
                        auto_run.run(plan, folder, peer)
                    with auto_run.transaction(db) as conn:
                        rows = conn.execute("SELECT output FROM dispatches WHERE state='buffered'").fetchall()
                        self.assertEqual([json.loads(row[0])["handoffs"] for row in rows], [[], [], []])
                        self.assertEqual(conn.execute("SELECT count(*) FROM events WHERE kind='submit'").fetchone()[0], 0)
                        conn.execute("DROP TRIGGER new_input")
                result = auto_run.run(plan, folder, peer)
                self.assertEqual(result["status"], "completed", result["message"])
                self.assertEqual(len(peer.prompts), 6)
                with auto_run.transaction(db, write=False) as conn:
                    order = [x for x, in conn.execute("SELECT task_id FROM events WHERE kind='submit' ORDER BY id")]
                self.assertEqual(order, ["r0", "r1", "r2"] if verified else ["r0", "r2", "r1"])

    def test_invalid_task_text_stops_both_stages_before_send(self):
        for stage in ("work", "review"):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp).resolve()
                plan = auto.normalize(dict(goal="Collect", acceptance="Check", routes=[route("r0")]), folder)
                peer = Host(self.answer)
                runner = auto_run.Run(plan, folder, peer, 30, 2, 0)
                runner.setup()
                members = runner.ensure_peers()
                runner.seed_tasks()
                if stage == "review":
                    runner.dispatch(runner.schedule(), members)
                pending = runner.schedule()
                before = len(peer.prompts)
                with auto_run.transaction(runner.db) as db:
                    db.execute("UPDATE tasks SET acceptance=CAST(x'80' AS TEXT)")
                with self.assertRaises(sqlite3.OperationalError):
                    runner.dispatch(pending, members)
                self.assertEqual(len(peer.prompts), before)
                with auto_run.transaction(runner.db, write=False) as db:
                    self.assertEqual(db.execute("SELECT state FROM dispatches WHERE stage=?", (stage,)).fetchone()[0],
                                     "ready")

    def test_corrupt_original_blocks_revision_before_any_transition(self):
        plan = auto.normalize(dict(goal="Collect", acceptance="Check", routes=[route("r0")]), self.path)

        def answer(data):
            ctx = data["context"]
            if "submission" in ctx:
                with auto_run.transaction(runner.db) as db:
                    db.execute("UPDATE dispatches SET output=CAST(x'81' AS TEXT) WHERE stage='work'")
                return review(ctx, verdict="revise")
            return work(ctx)

        peer = Host(answer)
        runner = auto_run.Run(plan, self.path, peer, 30, 2, 0)
        runner.setup()
        members = runner.ensure_peers()
        runner.seed_tasks()
        runner.dispatch(runner.schedule(), members)
        with self.assertRaises(sqlite3.OperationalError):
            runner.dispatch(runner.schedule(), members)
        with auto_run.transaction(runner.db, write=False) as db:
            self.assertEqual(db.execute("SELECT state FROM tasks").fetchone()[0], "review")
            self.assertEqual(db.execute("SELECT state FROM dispatches WHERE stage='review'").fetchone()[0], "sent")
        self.assertEqual(len(peer.prompts), 2)

    def test_pause_reassignment_or_changed_authority_before_sending_leaves_no_intent(self):
        from types import SimpleNamespace

        for change in ("pause", "expire", "reclaim", "rotate", "attempt", "review", "self_review"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp).resolve()
                plan = auto.normalize(dict(goal="Collect", acceptance="Check", routes=[route("r0")],
                                           peers=[dict(alias=k) for k in "ab"]), folder)
                db = folder / "board.sqlite3"
                review_stage = change in ("review", "self_review")

                class Peer(Host):
                    team_members = True
                    supports_dispatch_events = True
                    dispatch_event = None
                    armed = False

                    def run_turns(self, prompts, **options):
                        thread, = prompts
                        if self.armed:
                            self.armed = False
                            with auto_run.transaction(db) as conn:
                                if change == "pause":
                                    board.stop(conn, SimpleNamespace(actor=board.project(conn)["lead"]))
                                elif change in ("expire", "reclaim"):
                                    conn.execute("UPDATE tasks SET lease_until=1")
                                    if change == "reclaim":
                                        owner = board.task(conn, "r0")["owner"]
                                        board.claim(conn, SimpleNamespace(actor="b" if owner == "a" else "a",
                                                                          task="r0", lease_seconds=900))
                                elif change == "rotate":
                                    conn.execute("UPDATE tasks SET token='changed-lease'")
                                elif change == "attempt":
                                    conn.execute("UPDATE dispatches SET attempt=2 WHERE state='ready'")
                                elif change == "review":
                                    conn.execute("UPDATE tasks SET state='ready'")
                                else:
                                    conn.execute("UPDATE tasks SET owner=(SELECT actor FROM dispatches "
                                                 "WHERE state='ready')")
                        self.dispatch_event(thread, "sending", None)
                        self.dispatch_event(thread, "started", f"turn-{len(self.prompts)}")
                        outputs = super().run_turns(prompts, **options)
                        self.dispatch_event(thread, "verified", outputs[thread])
                        return outputs

                peer = Peer(self.answer)
                runner = auto_run.Run(plan, folder, peer, 30, 2, 0)
                runner.setup()
                members = runner.ensure_peers()
                runner.seed_tasks()
                if review_stage:
                    runner.dispatch(runner.schedule(), members)
                pending = runner.schedule()
                before = len(peer.prompts)
                peer.armed = True
                with self.assertRaisesRegex(auto_run.TransportFault, "before delivery|Dispatch changed") as fault:
                    runner.dispatch(pending, members)
                self.assertNotIn("changed-lease", str(fault.exception))
                self.assertEqual(len(peer.prompts), before)
                with auto_run.transaction(db, write=False) as conn:
                    self.assertEqual(tuple(conn.execute(
                        "SELECT state,sends FROM dispatches ORDER BY id DESC LIMIT 1").fetchone()), ("ready", 0))
                    self.assertEqual(conn.execute("SELECT count(*) FROM dispatch_delivery").fetchone()[0], before)
                if change == "pause":
                    with auto_run.transaction(db) as conn:
                        board.resume(conn, SimpleNamespace(actor=board.project(conn)["lead"]))
                    self.assertEqual(auto_run.run(plan, folder, peer)["status"], "completed")
                    self.assertEqual(len(peer.prompts), 2)
