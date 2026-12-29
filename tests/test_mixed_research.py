"""Mixed V1 research cohorts keep independent approval and the original evidence contract."""
import json
from pathlib import Path
from unittest.mock import patch
import tempfile
import unittest

from test_dispatch_persistence import Peer, answer
from test_research_reliability import route, review, work
import auto
import auto_run
from peer_rpc import PeerRPCError


class MixedHost(Peer):
    supports_mixed_schemas = True

    def __init__(self, directory):
        super().__init__(directory)
        self.sent = []

    def run_turns(self, prompts, **options):
        by_actor = options.get("output_schemas")
        if by_actor is not None and (set(by_actor) != set(prompts) or options.get("output_schema") is not None):
            raise AssertionError("invalid per-thread schema map")
        batch = {}
        for root, prompt in prompts.items():
            row = json.loads(prompt.rsplit("Project task: ", 1)[1])
            is_review = "submission" in row["context"]
            schema = by_actor[root] if by_actor is not None else options["output_schema"]
            if schema != (auto_run.REVIEW_SCHEMA if is_review else auto_run.WORK_SCHEMA):
                raise AssertionError("schema does not match assignment")
            batch[row["route"]["id"]] = "review" if is_review else "work"
        self.sent.append(batch)
        return super().run_turns(prompts, **options)


class MixedResearch(unittest.TestCase):
    def exercise(self, routes, *, mixed=True, respond=answer, peer_type=MixedHost):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name).resolve()
        plan = auto.normalize(dict(goal="Confirm", acceptance="Show all steps",
                                   peers=[{"alias": a} for a in "abc"], routes=routes), path)
        rpc = peer_type(path)
        rpc.supports_mixed_schemas = mixed
        rpc.answer = respond
        result = auto_run.run(plan, path, rpc, poll_interval=0)
        self.assertEqual(result["status"], "completed", result["message"])
        for item in result["routes"]:
            self.assertNotEqual(item["owner"], item["reviewer"])
            self.assertEqual(item["state"], "accepted")
            self.assertTrue(item["checks"])
        replay = MixedHost(path)
        self.assertEqual(auto_run.run(plan, path, replay)["routes"], result["routes"])
        self.assertFalse(replay.sent)
        return rpc, result

    def test_idle_reviewer_keeps_the_only_eligible_worker_free(self):
        for owner in ("a", "b"):
            with self.subTest(owner=owner):
                rpc, result = self.exercise([route("one", assignee="a"), route("two", assignee="b"),
                                             route("three", assignee=owner)])
                self.assertEqual(result["routes"][2]["owner"], owner)
                self.assertEqual(rpc.sent, [{"one": "work", "two": "work"},
                                            {"one": "review", "two": "review", "three": "work"},
                                            {"three": "review"}])

    def test_full_roster_keeps_the_same_history_checks_as_a_serial_transport(self):
        routes = [route(key) for key in ("one", "two", "three")]
        counts = []
        original = auto_run.Run.dispatch_history
        for enabled in (False, True):
            seen = []
            def tracked(runner, conn, task, stage):
                seen.append((task["id"], stage))
                return original(runner, conn, task, stage)
            with patch.object(auto_run.Run, "dispatch_history", tracked):
                rpc, _ = self.exercise(routes, mixed=enabled)
                self.assertEqual(list(map(len, rpc.sent)), [3, 3])
            counts.append(seen)
        self.assertEqual(counts[0], counts[1])

    def test_legacy_transport_stays_serial(self):
        rpc, _ = self.exercise([route("one", assignee="a"), route("two", assignee="b"),
                                route("three", assignee="b")], mixed=False)
        self.assertTrue(all(len(set(batch.values())) == 1 for batch in rpc.sent))
        self.assertEqual(list(map(len, rpc.sent)), [2, 2, 1, 1])

    def test_new_handoff_is_not_covered_by_concurrent_approval(self):
        def respond(item):
            ctx = item["context"]
            if "submission" in ctx:
                return review(ctx)
            return work(ctx, handoffs=["one"] if item["route"]["id"] == "later" else [])
        rpc, result = self.exercise([route("one", assignee="a"), route("later", assignee="a")],
                                    respond=respond)
        self.assertIn({"one": "review", "later": "work"}, rpc.sent)
        first = result["routes"][0]
        verdict = first.get("late_review") or first["review"]
        self.assertEqual([i["from_route"] for i in verdict["inputs_used"]], ["later"])
        self.assertGreaterEqual(sum(b.get("one") == "review" for b in rpc.sent), 2)

    def test_reviews_cannot_unblock_a_dependent_in_the_same_batch(self):
        rpc, result = self.exercise([route("one", assignee="a"), route("two", ["one"], assignee="b")])
        self.assertEqual(rpc.sent, [{"one": "work"}, {"one": "review"}, {"two": "work"}, {"two": "review"}])
        self.assertEqual(result["routes"][1]["submission"]["inputs_used"][0]["from_route"], "one")

    def test_assigned_fresh_work_with_a_prior_handoff_waits_for_review(self):
        def respond(item):
            ctx = item["context"]
            if "submission" in ctx:
                return review(ctx)
            return work(ctx, handoffs=["two"] if item["route"]["id"] == "one" else [])
        rpc, result = self.exercise([route("one", assignee="a"), route("two", assignee="a")],
                                    respond=respond)
        self.assertEqual(rpc.sent, [{"one": "work"}, {"one": "review"}, {"two": "work"}, {"two": "review"}])
        self.assertEqual(result["routes"][1]["submission"]["inputs_used"][0]["from_route"], "one")

    def test_fresh_revision_survives_a_concurrent_handoff(self):
        submitted = []
        def respond(item):
            key, ctx = item["route"]["id"], item["context"]
            if "submission" in ctx:
                if key == "one" and len(submitted) == 1:
                    return review(ctx, verdict="revise", note="Missing boundary check")
                return review(ctx)
            if key == "one":
                submitted.append(ctx)
            return work(ctx, handoffs=["one"] if key == "two" else [])
        rpc, _ = self.exercise([route("one", assignee="a"), route("two", assignee="a")],
                               respond=respond)
        self.assertIn({"one": "review", "two": "work"}, rpc.sent)
        self.assertEqual(len(submitted), 2)
        self.assertEqual(submitted[1]["previous_version"]["review"]["note"], "Missing boundary check")

    def test_restored_pending_jobs_keep_their_assignees_and_phase_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp).resolve()
            plan = auto.normalize(dict(goal="Compare", acceptance="Verify",
                                       peers=[{"alias": a} for a in "abc"],
                                       routes=[route("one", assignee="a"), route("two", assignee="a")]), path)
            rpc = MixedHost(path)
            runner = auto_run.Run(plan, path, rpc, 30, 2, 0)
            runner.setup()
            roots = runner.ensure_peers()
            runner.seed_tasks()
            runner.dispatch(runner.schedule(), roots)
            pending = runner.schedule()
            self.assertEqual([j["stage"] for j in pending], ["review", "work"])
            cold = MixedHost(path)
            result = auto_run.run(plan, path, cold, poll_interval=0)
            self.assertEqual(result["status"], "completed", result["message"])
            self.assertEqual(result["routes"][0]["reviewer"], pending[0]["actor"])
            self.assertEqual(result["routes"][1]["owner"], pending[1]["actor"])
            self.assertEqual(cold.sent, [{"one": "review"}, {"two": "work"}, {"two": "review"}])

    def test_failed_mixed_reviewer_does_not_erase_the_work_or_resend_it(self):
        class BrokenReview(MixedHost):
            def run_turns(self, prompts, **options):
                schemas = options.get("output_schemas")
                if not schemas:
                    return super().run_turns(prompts, **options)
                failed, = [key for key in prompts if schemas[key] == auto_run.REVIEW_SCHEMA]
                self.dispatch_event(failed, "sending", None)
                self.dispatch_event(failed, "started", "review-failed")
                good = {key: value for key, value in prompts.items() if key != failed}
                replies = super().run_turns(good, output_schema=auto_run.WORK_SCHEMA)
                raise PeerRPCError("review failed", failed_turns={failed: "test failure"},
                                   completed_replies=replies)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp).resolve()
            plan = auto.normalize(dict(goal="Compare", acceptance="Verify",
                                       routes=[route("one", assignee="a"), route("two", assignee="a")]), path)
            for peer, diagnosis in ((BrokenReview(path), "review failed"), (MixedHost(path), "test failure")):
                result = auto_run.run(plan, path, peer, poll_interval=0)
                self.assertEqual(result["status"], "peer_failed", result["message"])
                self.assertIn(diagnosis, result["message"])
                self.assertEqual(result["routes"][0]["last_dispatch_error"], "test failure")
                self.assertEqual(result["routes"][1]["submission"]["findings"], "two")
                self.assertEqual(result["routes"][1]["state"], "review")
            self.assertFalse(peer.sent)

    def test_failed_mixed_work_keeps_the_verified_independent_review(self):
        class BrokenWork(MixedHost):
            def run_turns(self, prompts, **options):
                schemas = options.get("output_schemas")
                if not schemas:
                    return super().run_turns(prompts, **options)
                failed, = [key for key in prompts if schemas[key] == auto_run.WORK_SCHEMA]
                passed = {key: value for key, value in prompts.items() if key != failed}
                replies = super().run_turns(passed, output_schema=auto_run.REVIEW_SCHEMA)
                self.dispatch_event(failed, "sending", None)
                self.dispatch_event(failed, "started", "work-failed")
                raise PeerRPCError("work failed", failed_turns={failed: "worker error"},
                                   completed_replies=replies)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp).resolve()
            plan = auto.normalize(dict(goal="Compare", acceptance="Verify",
                                       routes=[route("one", assignee="a"), route("two", assignee="a")]), path)
            for peer in (BrokenWork(path), MixedHost(path)):
                result = auto_run.run(plan, path, peer, poll_interval=0)
                self.assertEqual(result["status"], "peer_failed")
                first, second = result["routes"]
                self.assertEqual(first["state"], "accepted")
                self.assertEqual(first["reviewer"], "b")
                self.assertTrue(first["checks"])
                self.assertIsNone(second["submission"])
                self.assertEqual(second["last_dispatch_error"], "worker error")
            self.assertFalse(peer.sent)
