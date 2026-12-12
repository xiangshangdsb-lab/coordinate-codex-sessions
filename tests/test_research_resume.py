"""Offline research regressions. Run from the source repository root with unittest."""

from collections import Counter
from contextlib import closing, ExitStack, redirect_stderr
import io
import json
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "tests")]

import auto
import board
from peer_rpc import PeerRPCError
from auto_run import Run, run
from test_research_reliability import Host, review, route, work


class InterruptedBatch(Host):
    """Persist an interrupted first turn and a valid sibling before a client exit."""

    def run_turns(self, prompts, **options):
        super().run_turns(prompts, **options)
        failed_root = next(iter(prompts))
        marker = prompts[failed_root].splitlines()[0]
        self.turns[failed_root, marker] = {
            "status": "interrupted",
            "error": "Simulated interruption of first peer",
        }
        raise KeyboardInterrupt


class ResearchFlow(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.directory = Path(scratch.name).resolve()

    def plan(self, *routes, peers="ab"):
        return auto.normalize({
            "goal": "Review independent findings",
            "acceptance": "Check the supporting evidence",
            "cwd": str(self.directory),
            "peers": [{"alias": name} for name in peers],
            "routes": list(routes),
        }, self.directory)

    def check_sibling_recovery(self, seconds):
        plan = self.plan(route("first", assignee="a"), route("second", assignee="b"))
        host = InterruptedBatch(lambda task: work(
            task["context"], findings=task["route"]["id"] + " finding",
        ))
        # A 30 s invocation receives the minimum 900 s lease. Advance wall
        # time between invocations, leaving each monotonic budget intact.
        start = time.time()
        with patch("time.time", return_value=start), self.assertRaises(KeyboardInterrupt):
            run(plan, self.directory, host, timeout_seconds=30)
        self.assertEqual(len(host.turns), 2)
        recovered = Host(lambda task: self.fail("Recovery must not relaunch a failed batch"))
        recovered.turns.update(host.turns)
        with patch("time.time", return_value=start + seconds):
            result = run(plan, self.directory, recovered, timeout_seconds=30)

        self.assertEqual(result["status"], "peer_failed")
        rows = {row["id"]: row for row in result["routes"]}
        self.assertIsNone(rows["first"]["submission"])
        self.assertIsNotNone(
            rows["second"]["submission"],
            f"Lost the completed sibling after {seconds} seconds without a new owner or attempt",
        )
        self.assertEqual(rows["second"]["submission"]["findings"], "second finding")
        self.assertEqual(rows["second"]["attempt"], 1)

    def test_R01_control_before_expiry_preserves_sibling(self):
        self.check_sibling_recovery(899)

    def test_R01_exact_expiry_preserves_sibling(self):
        self.check_sibling_recovery(900)

    def test_R01_after_expiry_preserves_sibling_without_reassignment(self):
        self.check_sibling_recovery(901)

    def test_undelivered_expired_dispatch_is_sent_once(self):
        class ClientExit(Host):
            def run_turns(self, prompts, **options):
                raise KeyboardInterrupt

        plan = self.plan(route("one"))
        start = time.time()
        with patch("time.time", return_value=start), self.assertRaises(KeyboardInterrupt):
            run(plan, self.directory, ClientExit(None), timeout_seconds=30)

        host = Host(lambda item: review(item["context"]) if "submission" in item["context"]
                    else work(item["context"]))
        with patch("time.time", return_value=start + 901):
            result = run(plan, self.directory, host, timeout_seconds=30)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(host.prompts), 2, "Expect one delivery and one independent review")

    def test_reassigned_task_does_not_adopt_old_answer(self):
        plan = self.plan(route("first", assignee="a"), route("second"))
        host = InterruptedBatch(lambda item: work(item["context"]))
        start = time.time()
        with patch("time.time", return_value=start), self.assertRaises(KeyboardInterrupt):
            run(plan, self.directory, host, timeout_seconds=30)
        with patch("time.time", return_value=start + 901):
            with closing(board.connect(self.directory / "board.sqlite3")) as conn, conn:
                board.claim(conn, SimpleNamespace(actor="a", task="second", lease_seconds=900))
            result = run(plan, self.directory, host, timeout_seconds=30)
        row = result["routes"][1]
        self.assertEqual((row["state"], row["attempt"], row["owner"]), ("active", 2, "a"))
        self.assertIsNone(row["submission"])

    def test_reopened_dependency_preserves_expired_answer_only_as_history(self):
        self.check_reopened_dependency(901)

    def test_reopened_dependency_preserves_live_answer_only_as_history(self):
        self.check_reopened_dependency(899)

    def check_reopened_dependency(self, seconds):
        class ClientExit(Host):
            def run_turns(self, prompts, **options):
                outputs = super().run_turns(prompts, **options)
                if self.prompts[-1]["route"]["id"] == "dependent":
                    raise KeyboardInterrupt
                return outputs

        plan = self.plan(route("base", assignee="a"), route("dependent", ["base"]))
        start = time.time()
        host = ClientExit(lambda item: review(item["context"]) if "submission" in item["context"]
                          else work(item["context"], findings="Prior answer"))
        with patch("time.time", return_value=start), self.assertRaises(KeyboardInterrupt):
            run(plan, self.directory, host, timeout_seconds=30)
        db = self.directory / "board.sqlite3"
        with closing(board.connect(db)) as conn, conn:
            Run.reopen_for_revision(conn, "base", "b", "Late evidence")
        resumed = Host(lambda item: review(item["context"]) if "submission" in item["context"]
                       else work(item["context"], findings="New answer"))
        resumed.turns.update(host.turns)
        with patch("time.time", return_value=start + seconds):
            result = run(plan, self.directory, resumed, timeout_seconds=30)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["routes"][1]["submission"]["findings"], "New answer")
        with closing(board.connect(db, "ro")) as conn:
            prior = conn.execute("SELECT state, output FROM dispatches WHERE task_id = 'dependent' "
                                 "AND stage = 'work' AND attempt = 1").fetchone()
        self.assertEqual(prior["state"], "obsolete")
        self.assertIn("Prior answer", prior["output"])

    def test_R02_dependent_waits_for_reopened_prerequisite(self):
        # The shared resource schedules source before dependent. Its handoff
        # causes a late review of target in the batch that selected dependent.
        plan = self.plan(
            route("target", assignee="a"),
            route("source", ["target"], assignee="b", resource=["shared"]),
            route("dependent", ["target"], assignee="c", resource=["shared"]),
            peers="abc",
        )
        observed = []

        def answer(task):
            name, context = task["route"]["id"], task["context"]
            if name == "target" and "late_review" in context and context["attempt"] == 1:
                return review(context, verdict="revise", note="Revise the baseline")
            if "submission" in context:
                return review(context)
            if name == "source":
                return work(context, handoffs=["target"])
            if name == "dependent":
                source = next(row for row in context["cross_route_context"]
                              if row["from_route"] == "target")
                with closing(board.connect(self.directory / "board.sqlite3", "ro")) as db:
                    target = board.task(db, "target")
                    state, attempt = target["state"], target["attempt"]
                observed.append((state, attempt, source["review_state"], source["source_attempt"]))
            return work(context, findings="Corrected" if context["previous_version"] else "Initial")

        result = run(plan, self.directory, Host(answer), timeout_seconds=30)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(
            observed, [("accepted", 2, "accepted", 2)],
            "Expected only the approved revision at dispatch (database state/version, prompt state/version)",
        )

    def test_cold_review_waits_for_reopened_grandparent(self):
        # A pending review may already have a stored answer, or may not have been delivered.
        for saved in (True, False):
            with self.subTest(saved=saved):
                path = self.directory / str(saved)
                db = path / "board.sqlite3"
                plan = self.plan(route("a"), route("b", ["a"]), route("c", ["b"]))

                class StopAtReview(Host):
                    def run_turns(self, prompts, **options):
                        with closing(board.connect(db, "ro")) as conn:
                            stop = conn.execute("select 1 from dispatches where task_id='c' "
                                                "and stage='review' and state='sent'").fetchone()
                        if stop:
                            if saved:
                                super().run_turns(prompts, **options)
                            raise KeyboardInterrupt
                        return super().run_turns(prompts, **options)

                def answer(item):
                    ctx = item["context"]
                    return review(ctx) if "submission" in ctx else work(ctx)

                first = StopAtReview(answer)
                with self.assertRaises(KeyboardInterrupt):
                    run(plan, path, first, timeout_seconds=30)
                with closing(board.connect(db)) as conn, conn:
                    Run.reopen_for_revision(conn, "a", "b", "New source")
                observed = []

                def resumed(item):
                    if item["route"]["id"] == "c":
                        with closing(board.connect(db, "ro")) as conn:
                            observed.append((board.task(conn, "a")["state"], conn.execute(
                                "SELECT COUNT(*) FROM events WHERE task_id='b' AND kind='late_handoff_review'"
                            ).fetchone()[0]))
                    return answer(item)

                host = Host(resumed)
                host.turns.update(first.turns)
                result = run(plan, path, host, timeout_seconds=30)
                with closing(board.connect(db, "ro")) as conn:
                    states = [r[0] for r in conn.execute(
                        "SELECT state FROM dispatches WHERE task_id='c' AND stage='review' ORDER BY id")]
                self.assertEqual((result["status"], states, observed),
                                 ("completed", ["obsolete", "applied"], [("accepted", 1)]))

    def test_pending_chain_resumes_with_unchanged_approvals(self):
        self.check_pending_chain(revision=None)

    def test_pending_chain_restarts_only_after_the_middle_route_is_rechecked(self):
        self.check_pending_chain(revision="accept")

    def test_pending_chain_stays_idle_after_a_failed_revision(self):
        self.check_pending_chain(revision="revise")

    def check_pending_chain(self, revision):
        for saved in (False, True):
            for lease_offset in (-1, 1):
                with self.subTest(saved=saved, lease_offset=lease_offset, revision=revision):
                    self.resume_pending_chain(saved, lease_offset, revision)

    def resume_pending_chain(self, saved, lease_offset, revision):
        directory = self.directory / f"{saved}-{lease_offset}-{revision}"
        db = directory / "board.sqlite3"
        plan = self.plan(route("first", assignee="a"), route("middle", ["first"]), route("last", ["middle"]))

        class StopAtLast(Host):
            def run_turns(self, prompts, **options):
                with closing(board.connect(db, "ro")) as conn:
                    pending = conn.execute("SELECT prompt FROM dispatches WHERE task_id = 'last' "
                                           "AND stage = 'work' AND state = 'sent'").fetchone()
                if pending and pending["prompt"] in prompts.values():
                    if saved:
                        super().run_turns(prompts, **options)
                    raise KeyboardInterrupt
                return super().run_turns(prompts, **options)

        original = StopAtLast(lambda item: review(item["context"]) if "submission" in item["context"]
                              else work(item["context"], findings="Original " + item["route"]["id"]))
        with self.assertRaises(KeyboardInterrupt):
            run(plan, directory, original, timeout_seconds=30, max_rounds=1)
        with closing(board.connect(db)) as conn, conn:
            old, = conn.execute("SELECT * FROM dispatches WHERE task_id = 'last'")
            self.assertEqual(old["state"], "sent")
            root = board.participant(conn, old["actor"])["thread_id"]
            marker = old["prompt"].splitlines()[0]
            reply = original.find_turn(root, marker)
            self.assertEqual(reply is not None, saved)
            resume_at = board.task(conn, "last")["lease_until"] + lease_offset
            if revision:
                Run.reopen_for_revision(conn, "first", "b", "Late evidence")
                self.assertEqual(board.task(conn, "first")["state"], "ready")
            self.assertEqual(board.task(conn, "middle")["state"], "accepted")

        rechecks_at_delivery = []

        def answer(item):
            name, ctx = item["route"]["id"], item["context"]
            if "submission" in ctx:
                if name == "first" and revision:
                    return review(ctx, verdict=revision)
                if name == "middle" and "late_review" in ctx:
                    source, = ctx["cross_route_context"]
                    return review(ctx, note=f"Checked {source['findings']} ({source['review_state']})")
                return review(ctx)
            if name == "last":
                with closing(board.connect(db, "ro")) as conn:
                    rechecks_at_delivery.append(conn.execute(
                        "SELECT count(*) FROM events WHERE task_id = 'middle' AND kind = 'late_handoff_review'"
                    ).fetchone()[0])
            return work(ctx, findings="Resumed " + name)

        resumed = Host(answer)
        resumed.turns.update(original.turns)
        with patch("time.time", return_value=resume_at):
            result = run(plan, directory, resumed, timeout_seconds=30, max_rounds=1)
        rows = {row["id"]: row for row in result["routes"]}
        with closing(board.connect(db, "ro")) as conn:
            history, *later_work = conn.execute(
                "SELECT id, attempt, state, output FROM dispatches WHERE task_id = 'last' AND stage = 'work' ORDER BY id"
            )
            submitted = [json.loads(row[0])["result"] for row in conn.execute(
                "SELECT detail FROM events WHERE task_id = 'last' AND kind = 'submit' ORDER BY id"
            )]

        self.assertEqual(history["id"], old["id"])
        if revision is None:
            expected = "Original last" if saved else "Resumed last"
            self.assertEqual(result["status"], "completed")
            self.assertEqual(history["state"], "applied")
            self.assertEqual(later_work, [])
            self.assertEqual(rechecks_at_delivery, [] if saved else [0])
            self.assertEqual(submitted, [expected])
            self.assertEqual(rows["last"]["result"], expected)
            return

        self.assertEqual(history["state"], "obsolete",
                         f"Last submissions: {submitted}, middle rechecks at delivery: {rechecks_at_delivery}")
        self.assertEqual(resumed.find_turn(root, marker), reply)
        self.assertEqual(json.loads(history["output"]) if history["output"] is not None else None,
                         json.loads(reply["output"]) if saved else None)
        report = auto.report(result)
        self.assertNotIn("Original last", report)
        self.assertIn(("first", 2, revision), [(entry["route_id"], entry["attempt"], entry["verdict"])
                                              for entry in result["discussion"]])
        if revision == "revise":
            self.assertEqual(result["status"], "blocked")
            self.assertEqual(later_work, [])
            self.assertEqual(rechecks_at_delivery, [])
            self.assertEqual(submitted, [])
            self.assertIsNone(rows["last"]["submission"])
            self.assertNotIn("Resumed last", report)
            self.assertEqual(rows["middle"]["disposition"], "unknown")
            self.assertIn("等待复核", report.split("## middle\n", 1)[1].split("## ", 1)[0])
        else:
            self.assertEqual(result["status"], "completed")
            self.assertEqual([job["state"] for job in later_work], ["applied"])
            self.assertEqual(rows["middle"]["late_review"]["note"], "Checked Resumed first (accepted)")
            self.assertEqual(rechecks_at_delivery, [1])
            with closing(board.connect(db, "ro")) as conn:
                events = conn.execute(
                    "SELECT kind, detail FROM events WHERE (task_id = 'middle' AND kind = 'late_handoff_review') "
                    "OR (task_id = 'last' AND kind = 'claim') ORDER BY id"
                )
                order = [(kind, json.loads(detail)["attempt" if kind == "claim" else "verdict"])
                         for kind, detail in events]
            self.assertEqual(order, [("claim", old["attempt"]), ("late_handoff_review", "accept"),
                                     ("claim", later_work[0]["attempt"])])
            self.assertEqual(submitted, ["Resumed last"])
            self.assertEqual(rows["last"]["result"], "Resumed last")
            self.assertIn("Resumed last", report)

    def check_transitive_prerequisite(self, *, reject_revision):
        # The resource makes "last" eligible in the same batch as the
        # recheck of "frame". Its immediate dependency remains accepted.
        plan = self.plan(
            route("frame", assignee="a"),
            route("target", ["frame"], assignee="b"),
            route("trigger", ["target"], assignee="c", resource=["shared"]),
            route("last", ["target"], assignee="d", resource=["shared"]),
            peers="abcd",
        )
        target_reviews = []
        last_started = []

        def answer(item):
            name, ctx = item["route"]["id"], item["context"]
            if "submission" in ctx:
                if name == "frame" and ("late_review" in ctx or reject_revision and ctx["attempt"] == 2):
                    return review(ctx, verdict="revise", note="Revisit the premise")
                if name == "target":
                    source, = ctx["cross_route_context"]
                    target_reviews.append((source["source_attempt"], source["review_state"]))
                return review(ctx)
            if name == "last":
                last_started.append(list(target_reviews))
            if name == "frame":
                return work(ctx, findings="Corrected" if ctx["previous_version"] else "Initial")
            return work(ctx, handoffs=["frame"] if name == "trigger" else [])

        result = run(plan, self.directory, Host(answer), timeout_seconds=30)
        if reject_revision:
            self.assertEqual(result["status"], "blocked")
            self.assertEqual(last_started, [])
            self.assertEqual(target_reviews, [(1, "accepted")])
            target = next(row for row in result["routes"] if row["id"] == "target")
            self.assertEqual(target["submission"]["disposition"], "adopt")
            self.assertEqual(target["disposition"], "unknown")
            section = auto.report(result).split("## target\n", 1)[1].split("## ", 1)[0]
            self.assertNotIn("路线结论　采纳", section)
            self.assertIn("等待复核", section)
            self.assertTrue(any(row["target_route"] == "target" and row["from_route"] == "frame"
                                for row in result["unresolved_handoffs"]))
        else:
            self.assertEqual(result["status"], "completed")
            self.assertEqual(last_started, [[(1, "accepted"), (2, "accepted")]])
            self.assertEqual(target_reviews, [(1, "accepted"), (2, "accepted")])

    def test_transitive_dependent_waits_until_the_revision_and_its_recheck_pass(self):
        self.check_transitive_prerequisite(reject_revision=False)

    def test_rejected_prerequisite_cannot_be_used_for_recheck_or_downstream_work(self):
        self.check_transitive_prerequisite(reject_revision=True)

    def test_waiting_correction_releases_a_resource_needed_by_an_upstream_revision(self):
        plan = self.plan(
            route("frame", assignee="a", resource=["shared"]),
            route("target", ["frame"], assignee="b"),
            route("trigger", ["target"], assignee="c"),
            route("last", ["target"], assignee="d", resource=["shared"]),
            peers="abcd",
        )
        attempts = Counter()

        def answer(item):
            name, ctx = item["route"]["id"], item["context"]
            if "submission" in ctx:
                if name == "frame" and "late_review" in ctx:
                    return review(ctx, verdict="revise", note="Revisit the premise")
                return review(ctx)
            attempts[name] += 1
            if name == "last" and attempts[name] == 1:
                return {}
            return work(ctx, handoffs=["frame"] if name == "trigger" else [])

        result = run(plan, self.directory, Host(answer), timeout_seconds=30)
        self.assertEqual(result["status"], "completed", result["message"])
        self.assertEqual(attempts, {"frame": 2, "target": 1, "trigger": 1, "last": 2})

    def test_recovery_after_recording_failed_peer_still_reads_completed_sibling(self):
        plan = self.plan(route("first", assignee="a"), route("second", assignee="b"))
        host = InterruptedBatch(lambda item: work(item["context"], findings="Completed sibling"))
        with self.assertRaises(KeyboardInterrupt):
            run(plan, self.directory, host, timeout_seconds=30)
        original = Run.mark_failed_turn

        def interrupted_after_failure(runner, job, diagnosis):
            original(runner, job, diagnosis)
            raise KeyboardInterrupt

        with patch.object(Run, "mark_failed_turn", interrupted_after_failure), self.assertRaises(KeyboardInterrupt):
            run(plan, self.directory, host, timeout_seconds=30)
        recovered = Host(lambda item: self.fail("No work should be relaunched after a terminal failure"))
        recovered.turns.update(host.turns)
        result = run(plan, self.directory, recovered, timeout_seconds=30)
        self.assertEqual(result["status"], "peer_failed")
        self.assertEqual(result["routes"][1]["result"], "Completed sibling")
        self.assertEqual(len(host.prompts), 2)

    def test_exhausted_revisions_leave_only_the_rejection_in_the_report(self):
        def answer(data):
            ctx = data["context"]
            if "submission" in ctx:
                return review(ctx, verdict="revise", note="Evidence does not support adoption")
            return work(ctx, findings="Adopt the failed proposal")

        result = run(self.plan(route("target")), self.directory, Host(answer), timeout_seconds=30)
        self.assertEqual(result["status"], "blocked")
        row = result["routes"][0]
        self.assertTrue(row["review_rounds_exhausted"])
        self.assertEqual(len(result["discussion"]), 2)
        self.assertIn("Evidence does not support adoption", auto.report(result))
        self.assertNotIn("Adopt the failed proposal", auto.report(result))
        self.assertEqual(row["disposition"], "unknown")
        self.assertIsNone(row["submission"])
        self.assertIsNone(row["result"])

    def test_successful_correction_retires_initial_dispatch_error(self):
        def answer(data):
            ctx = data["context"]
            if not ctx.get("previous_error"):
                return {}
            return review(ctx) if "submission" in ctx else work(ctx)

        result = run(self.plan(route("target")), self.directory, Host(answer), timeout_seconds=30)
        self.assertEqual(result["status"], "completed")
        self.assertIsNone(result["routes"][0]["last_dispatch_error"])
        self.assertNotIn("missing or unexpected fields", auto.report(result))
        with closing(board.connect(self.directory / "board.sqlite3", "ro")) as conn:
            failures = conn.execute("SELECT COUNT(*) FROM dispatches WHERE state='rejected'").fetchone()[0]
        self.assertEqual(failures, 2)

    def test_R03_failed_revision_does_not_publish_rejected_body_as_current(self):
        rejected = "Superseded finding from the rejected first attempt"

        def answer(task):
            context = task["context"]
            if "submission" in context:
                return review(context, verdict="revise", note="Incorrect initial finding")
            if context["previous_version"]:
                return {}  # Both correction attempts fail schema validation.
            return work(context, findings=rejected)

        result = run(self.plan(route("one")), self.directory, Host(answer), timeout_seconds=30)
        self.assertEqual(result["status"], "blocked")
        row = result["routes"][0]
        self.assertEqual(row["attempt"], 2)
        self.assertIsNone(row["submission"])
        self.assertEqual(result["discussion"][0]["verdict"], "revise")
        report = auto.report(result)
        self.assertIn("Incorrect initial finding", report)
        self.assertIsNone(row["reviewer"])
        self.assertFalse(
            row.get("result") or row.get("evidence") or rejected in report,
            f"Attempt 2 has no submission, yet result={row.get('result')!r}, "
            f"evidence={row.get('evidence')!r}, rejected text in report={rejected in report}",
        )


class FixtureHost(Host):
    def __enter__(self):
        self.profiles = {}
        return self

    def __exit__(self, *args):
        return False


class LostBatchRecovery(unittest.TestCase):
    def test_terminal_failure_recovers_saved_sibling_before_freezing_historical_result(self):
        self.check_disconnected_batch(reconnect=True)

    def test_failed_reconnect_retains_the_terminal_outcome_and_unconfirmed_sibling(self):
        self.check_disconnected_batch(reconnect=False)

    def test_unavailable_profile_during_recovery_keeps_the_original_failure(self):
        self.check_disconnected_batch(reconnect=False, failure=ValueError("Peer unavailable"))

    def check_disconnected_batch(self, *, reconnect, failure=None):
        class LostReplies(FixtureHost):
            def run_turns(self, prompts, **options):
                super().run_turns(prompts, **options)
                first = next(iter(prompts))
                self.turns[first, prompts[first].splitlines()[0]] = {"status": "failed"}
                raise PeerRPCError("Connection dropped", failed_turns={first: "failed: peer stopped"})

        with tempfile.TemporaryDirectory() as tmp, redirect_stderr(io.StringIO()):
            root = Path(tmp).resolve()
            plan = root / "plan.json"
            auto.write_json(plan, {"goal": "Compare sources", "cwd": str(root), "acceptance": "Check",
                                   "routes": [route("one", assignee="a"), route("two", assignee="b")]})
            original = LostReplies(lambda item: work(item["context"], findings="Persisted sibling"))
            recovered = FixtureHost(lambda _: self.fail("No new turns after terminal failure"))
            recovered.turns = original.turns
            retry = recovered if reconnect else failure or OSError("Peer unavailable")
            with patch("peer_rpc.PeerRPC", side_effect=[original, retry]) as transport:
                code, summary = auto.main(["--plan", str(plan), "--runs-root", str(root / "runs")])
                self.assertEqual((code, summary["status"]), (1, "peer_failed"))
                result = auto.load(Path(summary["result_file"]))
                self.assertIsNone(result["routes"][0]["result"])
                if reconnect:
                    self.assertEqual(result["routes"][1]["result"], "Persisted sibling")
                    self.assertEqual(result["routes"][1]["disposition"], "unknown")
                    self.assertIn("等待复核", auto.report(result))
                else:
                    self.assertIsNone(result["routes"][1]["result"])
                    self.assertEqual(result["unconfirmed_peers"], ["b"])
                    self.assertIn("Peer unavailable", result["message"])
                self.assertTrue(auto.main(["--resume", summary["run_dir"]])[1]["historical"])
                self.assertEqual(transport.call_count, 2)
                self.assertEqual(len(original.prompts), 2)
                self.assertEqual(recovered.prompts, [])


class SynthesisRecovery(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.counts = Counter()
        self.host = FixtureHost(self.answer)
        self.transport = stack.enter_context(patch("peer_rpc.PeerRPC", return_value=self.host))
        stack.enter_context(redirect_stderr(io.StringIO()))
        plan = self.root / "input.json"
        auto.write_json(plan, {"goal": "Report findings", "cwd": str(self.root), "acceptance": "Check",
                               "routes": [route("first", assignee="a")]})
        code, summary = auto.main(["--plan", str(plan), "--runs-root", str(self.root / "runs")])
        self.assertEqual((code, summary["status"]), (1, "synthesis_failed"), summary)
        self.directory = Path(summary["run_dir"])
        self.resume = ["--resume", str(self.directory)]
        self.retry = [*self.resume, "--retry-synthesis"]
        self.assertEqual(self.counts, {"work": 1, "review": 1, "summary": 2})

    def answer(self, item):
        if "reviewed" in item:
            directory, = (self.root / "runs").iterdir()
            pending = auto.load(directory / "result.json")
            self.assertEqual(pending["status"], "synthesis_pending")
            self.assertEqual(pending["routes"][0]["state"], "accepted")
            self.assertIn("Unique reviewed route content", (directory / "report.md").read_text(encoding="utf-8"))
            self.counts["summary"] += 1
            return {"conclusion": "Missing the route ID", "limits": [], "basis": []}
        context = item["context"]
        if "submission" in context:
            self.counts["review"] += 1
            return review(context)
        self.counts["work"] += 1
        return work(context, findings="Unique reviewed route content")

    def valid_summary(self, item):
        self.assertIn("reviewed", item)
        self.counts["summary"] += 1
        return {"conclusion": "Supported", "limits": [],
                "basis": [{"route": "first", "finding": "Checked"}]}

    def test_R04_keep_approved_routes_when_synthesis_is_unusable(self):
        for _ in range(2):
            code, summary = auto.main(self.resume)
            self.assertEqual((code, summary["status"], summary["historical"]), (1, "synthesis_failed", True))
        self.assertEqual(self.transport.call_count, 1)
        self.assertEqual(self.counts, {"work": 1, "review": 1, "summary": 2})
        self.assertIn("Unique reviewed route content", (self.directory / "report.md").read_text(encoding="utf-8"))
        result = auto.load(self.directory / "result.json")
        self.assertEqual(result["status"], "synthesis_failed")
        self.assertEqual(result["routes"][0]["state"], "accepted")

    def test_summary_retry_retains_cold_peer_metadata(self):
        original = auto.load(self.directory / "result.json")
        for peer in original["peers"]:
            peer["profile"] = {"model": "fixture", "effort": "medium"}
            peer["host_permissions"] = {"observed": peer["alias"]}
        auto.write_json(self.directory / "result.json", original)
        self.host.answer = self.valid_summary
        self.assertEqual(auto.main(self.retry)[0], 0)
        new = auto.load(self.directory / "result.json")
        self.assertEqual(new["peers"], original["peers"])

    def test_explicit_summary_retry_has_one_extra_round(self):
        code, summary = auto.main(self.retry)
        self.assertEqual((code, summary["status"]), (1, "synthesis_failed"))
        self.assertEqual(auto.main(self.retry)[0], 1)
        self.assertTrue(auto.main(self.resume)[1]["historical"])
        self.assertEqual(self.transport.call_count, 2)
        self.assertEqual(self.counts, {"work": 1, "review": 1, "summary": 4})

    def test_explicit_summary_retry_can_recover_without_new_work(self):
        self.host.answer = self.valid_summary
        code, summary = auto.main(self.retry)
        self.assertEqual((code, summary["status"]), (0, "completed"), summary)
        self.assertEqual(auto.main(self.retry)[0], 1)
        self.assertTrue(auto.main(self.resume)[1]["historical"])
        self.assertEqual(self.transport.call_count, 2)
        self.assertEqual(self.counts, {"work": 1, "review": 1, "summary": 3})

    def test_resume_reuses_completed_summary_after_interrupted_explicit_retry(self):
        self.host.answer = self.valid_summary
        send = self.host.run_turns

        def interrupt_after_commit(*args, **kwargs):
            send(*args, **kwargs)
            raise KeyboardInterrupt

        with patch.object(self.host, "run_turns", interrupt_after_commit):
            code, summary = auto.main(self.retry)
            self.assertEqual((code, summary["status"]), (1, "interrupted"))
            self.assertEqual(summary.get("result_file"), str(self.directory / "result.json"))
            self.assertEqual(summary.get("report_file"), str(self.directory / "report.md"))
            self.assertEqual(auto.main(["--status", str(self.directory)])[1], {
                **summary, "route_counts": {"accepted": 1},
            })
        pending = auto.load(self.directory / "result.json")
        self.assertEqual(pending["status"], "synthesis_pending")
        self.assertTrue(pending["synthesis_retry"])
        self.assertEqual(auto.main(self.resume)[1]["status"], "completed")
        self.assertEqual(self.counts, {"work": 1, "review": 1, "summary": 3})

    def test_summary_retry_cannot_restart_work_on_an_empty_board(self):
        result = auto.load(self.directory / "result.json")
        (self.directory / "board.sqlite3").write_bytes(b"")
        self.assertEqual(auto.main(self.retry)[0], 1)
        self.assertEqual(self.transport.call_count, 1)
        self.assertEqual(auto.load(self.directory / "result.json"), result)


if __name__ == "__main__":
    unittest.main()
