"""Withdraw rejected handoffs and credit the reviewer of later evidence."""

from pathlib import Path
import json
import tempfile
import unittest
from unittest.mock import patch

from test_research_reliability import Host, review, route, work
import auto
import auto_run


class ScheduleProgress(unittest.TestCase):
    def test_unchanged_review_is_decoded_once_but_each_read_checks_its_current_binding(self):
        plan = self.plan(route("one"))
        peer = Host(lambda item: (review if "submission" in item["context"] else work)(item["context"]))
        self.assertEqual(auto_run.run(plan, self.path, peer)["status"], "completed")
        runner = auto_run.Run(plan, self.path, peer, 30, 2, 0)
        with auto_run.transaction(runner.db) as db, patch.object(
                runner, "decode_output", wraps=runner.decode_output) as decode:
            for _ in range(20):
                self.assertIn("one", runner.current_reviews(db, ["one"]))
            self.assertEqual(decode.call_count, 1)
            db.execute("UPDATE tasks SET reviewer=owner")
            self.assertFalse(runner.current_reviews(db, ["one"]))
            db.execute("UPDATE tasks SET reviewer=(SELECT actor FROM dispatches WHERE stage='review')")
            db.execute("UPDATE dispatches SET output=replace(output,'reasoned','unverified') WHERE stage='review'")
            self.assertFalse(runner.current_reviews(db, ["one"]))

    def test_legacy_review_must_still_cover_every_input_and_check(self):
        plan = self.plan(route("base"), route("child", ["base"]))
        for change in ("missing", "inputs", "unverified", "note"):
            with self.subTest(change=change):
                path = self.path / change
                host = Host(lambda item: (review if "submission" in item["context"] else work)(item["context"]))
                self.assertEqual(auto_run.run(plan, path, host)["status"], "completed")
                with auto_run.transaction(path / "board.sqlite3") as conn:
                    key, raw = conn.execute("SELECT id,output FROM dispatches WHERE task_id='child' "
                                            "AND stage='review' AND state='applied'").fetchone()
                    verdict = json.loads(raw)
                    if change == "missing":
                        verdict["checks"].clear()
                    if change == "inputs":
                        verdict["inputs_used"].clear()
                    if change == "unverified":
                        verdict["checks"][0]["status"] = "unverified"
                    if change == "note":
                        verdict["note"] = "Another review"
                    conn.execute("UPDATE dispatches SET output=? WHERE id=?", (auto_run.encode(verdict), key))
                resumed = Host(lambda _: self.fail("Damaged review triggered a new dispatch"))
                result = auto_run.run(plan, path, resumed)
                self.assertEqual(result["status"], "blocked")
                self.assertNotEqual(result["routes"][1]["disposition"], "adopt")

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name).resolve()

    def plan(self, *routes):
        return auto.normalize({"goal": "Compare", "acceptance": "Verify", "routes": list(routes),
                               "peers": [{"alias": alias} for alias in "abc"]}, self.path)

    def test_rejected_handoff_is_withdrawn_before_new_work_and_review(self):
        plan = self.plan(route("source", assignee="a"), route("gate", assignee="b"),
                         route("target", ["gate"]))

        def answer(item):
            name, ctx = item["route"]["id"], item["context"]
            if "submission" in ctx:
                if name == "source":
                    return review(ctx, verdict="revise", note="Withdraw incorrect handoff")
                return review(ctx)
            if ctx["previous_version"]:
                return {}  # The correction never produces replacement evidence.
            return work(ctx, handoffs=["target"] if name == "source" else [])

        for rounds in (1, 2):
            with self.subTest(rounds=rounds):
                host = Host(answer)
                path = self.path / str(rounds)
                result = auto_run.run(plan, path, host, max_rounds=rounds)
                self.assertEqual(result["status"], "blocked")
                source, _, target = result["routes"]
                self.assertIsNone(source["submission"])
                self.assertEqual(target["state"], "accepted")
                received = [[row["from_route"] for row in p["context"]["cross_route_context"]]
                            for p in host.prompts if p["route"]["id"] == "target"]
                self.assertEqual(received, [["gate"], ["gate"]])

    def test_withdrawal_invalidates_prior_approval_even_without_replacement(self):
        plan = self.plan(route("target", assignee="a"), route("source", ["target"], assignee="b"),
                         route("downstream", ["source"]))

        def answer(item):
            name, ctx = item["route"]["id"], item["context"]
            if "submission" in ctx:
                if name == "source":
                    return review(ctx, verdict="revise", note="Withdraw handoff")
                return review(ctx)
            return work(ctx, handoffs=["target"] if name == "source" else [])

        host = Host(answer)
        result = auto_run.run(plan, self.path, host, max_rounds=1)
        self.assertEqual(result["status"], "blocked")
        reassessed = [[row["from_route"] for row in p["context"]["cross_route_context"]]
                      for p in host.prompts if "late_review" in p["context"]]
        self.assertEqual(reassessed, [["source"], []])
        self.assertEqual(result["routes"][0]["late_review"]["inputs_used"], [])
        self.assertTrue(all(p["route"]["id"] != "downstream" for p in host.prompts))
        resumed = Host(lambda _: self.fail("No further eligible work"))
        self.assertEqual(auto_run.run(plan, self.path, resumed, max_rounds=1)["status"], "blocked")

    def test_late_evidence_credits_the_actual_independent_reviewer_on_resume(self):
        plan = self.plan(route("target", assignee="a"), route("gate", assignee="b"),
                         route("source", ["gate"], assignee="a"))

        def answer(item):
            name, ctx = item["route"]["id"], item["context"]
            if "submission" in ctx:
                return review(ctx, note="After handoff" if "late_review" in ctx else "Original")
            return work(ctx, handoffs=["target"] if name == "source" else [])

        host = Host(answer)
        result = auto_run.run(plan, self.path, host)
        resumed = Host(lambda _: self.fail("Completed work must not be reissued"))
        recovered = auto_run.run(plan, self.path, resumed)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["routes"], recovered["routes"])
        target = recovered["routes"][0]
        actors = [r["reviewer"] for r in recovered["discussion"] if r["route_id"] == "target"]
        self.assertEqual(actors, ["b", "c"])
        self.assertEqual((target["reviewer"], target["review_note"]), ("b", "Original"))
        self.assertEqual((target.get("late_reviewer"), target["late_review"]["note"]), ("c", "After handoff"))
        self.assertIn("c 后续证据复核", auto.report(recovered))
        target.pop("late_reviewer")  # Pre-upgrade report with full discussion.
        self.assertIn("c 后续证据复核", auto.report(recovered))


    def test_damaged_approval_does_not_authorize_dependent_work_after_restart(self):
        plan = self.plan(route("base", assignee="a"), route("child", ["base"]))

        def answer(item):
            ctx = item["context"]
            return review(ctx) if "submission" in ctx else work(ctx)

        for stage, actor in (("review", "a"), ("review", "c"), ("work", "b")):
            with self.subTest(stage=stage, actor=actor):
                path = self.path / f"{stage}-{actor}"
                path.mkdir()
                runner = auto_run.Run(plan, path, Host(answer), 30, 2, 0)
                runner.setup()
                peers = runner.ensure_peers()
                runner.seed_tasks()
                for _ in range(2):
                    runner.dispatch(runner.schedule(), peers)
                with auto_run.transaction(runner.db) as conn:
                    conn.execute("UPDATE dispatches SET actor=? WHERE task_id='base' AND stage=?", (actor, stage))
                host = Host(answer)
                resumed = auto_run.run(plan, path, host)
                self.assertEqual(host.prompts, [])
                self.assertEqual(resumed["status"], "blocked")
                base, child = resumed["routes"]
                self.assertEqual(base["disposition"], "unknown")
                self.assertEqual(child["attempt"], 0)
                self.assertIn({"target_route": "base", "reason": "current_candidate_not_approved"},
                              resumed["unresolved_handoffs"])

    def test_cold_report_rejects_a_late_self_review_without_reissuing_work(self):
        plan = self.plan(route("base", assignee="a"), route("source", ["base"]))

        def answer(item):
            ctx = item["context"]
            if "submission" in ctx:
                return review(ctx)
            return work(ctx, handoffs=["base"] if item["route"]["id"] == "source" else [])

        saved = auto_run.run(plan, self.path, Host(answer))
        self.assertEqual(saved["status"], "completed")
        with auto_run.transaction(saved["board"]) as conn:
            conn.execute("UPDATE dispatches SET actor='a' WHERE stage='recheck' AND task_id='base'")
        recovered = auto_run.run(plan, self.path, Host(lambda _: self.fail("No fresh turns")))
        self.assertEqual(recovered["status"], "blocked")
        self.assertEqual([row["disposition"] for row in recovered["routes"]], ["unknown", "unknown"])


    def test_damaged_handoff_does_not_pose_as_approved_evidence_on_restart(self):
        plan = self.plan(route("source", assignee="a"), route("gate", assignee="b"),
                         route("target", ["gate"]))

        def answer(item):
            ctx = item["context"]
            if "submission" in ctx:
                return review(ctx)
            return work(ctx, handoffs=["target"] if item["route"]["id"] == "source" else [])

        runner = auto_run.Run(plan, self.path, Host(answer), 30, 2, 0)
        runner.setup()
        peers = runner.ensure_peers()
        runner.seed_tasks()
        for _ in range(2):
            runner.dispatch(runner.schedule(), peers)
        with auto_run.transaction(runner.db) as conn:
            conn.execute("UPDATE dispatches SET actor='a' WHERE task_id='source' AND stage='review'")
        host = Host(answer)
        resumed = auto_run.run(plan, self.path, host)
        self.assertEqual(resumed["status"], "blocked")
        received = [[row["from_route"] for row in p["context"]["cross_route_context"]] for p in host.prompts]
        self.assertEqual(received, [["gate"], ["gate"]])


    def test_board_copy_cannot_replace_verified_findings_or_evidence(self):
        from test_dispatch_persistence import Peer, run

        for column in ("result", "evidence"):
            with self.subTest(column=column):
                path = self.path / column
                path.mkdir()
                initial = run(path, Peer(path), pair=True)
                self.assertEqual(initial["status"], "completed")
                with auto_run.transaction(path / "board.sqlite3") as conn:
                    conn.execute(f"UPDATE tasks SET {column}='WRONG' WHERE id='one'")
                resumed = Peer(path)
                recovered = run(path, resumed, pair=True)
                self.assertFalse(resumed.prompts)
                self.assertEqual(recovered["status"], "blocked")
                first, other = recovered["routes"]
                self.assertEqual((first["disposition"], other["disposition"]), ("unknown", "adopt"))
                self.assertNotIn("WRONG", auto.report(recovered))
                self.assertNotIn("WRONG", [first["result"], first["evidence"]])
                self.assertEqual(first["submission"], initial["routes"][0]["submission"])

    def test_historical_json_evidence_with_other_spacing_still_matches(self):
        from test_dispatch_persistence import Peer, run
        import json

        original = run(self.path, Peer(self.path), pair=True)
        evidence = original["routes"][0]["submission"]["evidence"]
        with auto_run.transaction(self.path / "board.sqlite3") as conn:
            conn.execute("UPDATE tasks SET evidence=? WHERE id='one'", (json.dumps(evidence, indent=2),))
        resumed = Peer(self.path)
        self.assertEqual(run(self.path, resumed, pair=True)["status"], "completed")
        self.assertFalse(resumed.prompts)
