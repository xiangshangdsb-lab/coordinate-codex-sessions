"""Research reviews and route evidence through the resumable collaboration runner."""

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import auto
from auto_run import run
from peer_rpc import MissingPeerAnswers, PeerRPCError


def route(name, depends=(), **options):
    return {"id": name, "question": name, "deliverable": "Evidence", "acceptance": "Check evidence",
            "depends": list(depends), **options}


def inputs(context):
    return [{"from_route": item["from_route"], "impact": "Independently checked."}
            for item in context["cross_route_context"]]


def work(context, *, disposition="adopt", handoffs=(), findings="Versioned finding"):
    return {"disposition": disposition, "findings": findings,
            "evidence": [{"reference": "fixture", "observation": findings}],
            "handoffs": [{"route_id": name, "observation": "Relevant observation", "implication": "Review it"}
                         for name in handoffs],
            "inputs_used": inputs(context)}


def review(context, *, verdict="accept", note="Independent review"):
    return {"verdict": verdict, "note": note, "inputs_used": inputs(context),
            "checks": [{"check": "evidence", "status": "reasoned", "evidence": "Independently checked."}]}


class Host:
    def __init__(self, answer):
        self.answer = answer
        self.roots = set()
        self.turns = {}
        self.prompts = []

    def start_root(self, **options):
        root = str(UUID(int=len(self.roots) + 1))
        self.roots.add(root)
        return root

    def resume_root(self, root, **options):
        self.roots.add(root)
        return root

    def find_turn(self, root, marker, **options):
        return self.turns.get((root, marker))

    def run_turns(self, prompts, **options):
        answers = {}
        for root, prompt in prompts.items():
            marker = prompt.splitlines()[0]
            if "Project task: " in prompt:
                data = json.loads(prompt.split("Project task: ", 1)[1])
            else:
                data, _ = json.JSONDecoder().raw_decode("{" + prompt.split("\n{", 1)[1])
            self.prompts.append(data)
            answer = json.dumps(self.answer(data))
            self.turns[root, marker] = {"status": "completed", "output": answer}
            answers[root] = answer
        return answers


class ResearchReliabilityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def plan(self, *routes):
        return {"goal": "Evaluate the routes", "cwd": str(self.directory), "acceptance": "Check evidence",
                "peers": [{"alias": "a"}, {"alias": "b"}], "routes": list(routes)}

    def test_unencodable_reply_retries_only_the_affected_route_and_stage(self):
        for stage in ("work", "review"):
            with self.subTest(stage=stage):
                calls = []

                def respond(item):
                    name, ctx = item["route"]["id"], item["context"]
                    role = "review" if "submission" in ctx else "work"
                    value = review(ctx) if role == "review" else work(ctx)
                    if name == "first" and role == stage and (name, role) not in calls:
                        value["note" if role == "review" else "findings"] = "invalid \udcff"
                    calls.append((name, role))
                    return value

                result = run(self.plan(route("first"), route("sibling")), self.directory / stage,
                             Host(respond), timeout_seconds=30)
                self.assertEqual(result["status"], "completed")
                self.assertCountEqual(calls, [("first", "work"), ("first", "review"),
                                              ("sibling", "work"), ("sibling", "review"), ("first", stage)])
                auto.report(result).encode("utf-8")

    def test_formal_late_revise_requires_new_work_even_when_handoff_disappears_on_resume(self):
        observed_revision = []
        withdrawn_rechecks = []
        interrupted = False

        def answer(data):
            nonlocal interrupted
            name, context = data["route"]["id"], data["context"]
            if "late_review" in context and name == "target" and context["attempt"] == 1:
                return review(context, verdict="revise", note="The target needs a correction")
            if "late_review" in context and name == "target":
                withdrawn_rechecks.append(context["cross_route_context"])
            if "submission" in context:
                if name == "source" and context["attempt"] == 1:
                    return review(context, verdict="revise", note="Withdraw the invalid handoff")
                return review(context)
            if name == "source":
                return work(context, handoffs=("target",) if not context["previous_version"] else ())
            if context["previous_version"]:
                if not interrupted:
                    interrupted = True
                    raise KeyboardInterrupt
                observed_revision.append(context["previous_version"])
                return work(context, findings="Corrected target")
            return work(context, findings="Original target")

        host = Host(answer)
        plan = self.plan(route("target"), route("source", ["target"], assignee="b"))
        try:
            run(plan, self.directory, host, timeout_seconds=10)
        except KeyboardInterrupt:
            fresh_host = Host(answer)
            fresh_host.turns.update(host.turns)
            result = run(plan, self.directory, fresh_host, timeout_seconds=10)
        else:
            self.fail("A formal revise did not lead to new work")
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["routes"][0]["result"], "Corrected target")
        self.assertEqual(result["routes"][0]["attempt"], 2)
        self.assertEqual(observed_revision[0]["recheck"]["note"], "The target needs a correction")
        self.assertEqual(result["routes"][1]["submission"]["handoffs"], [])
        self.assertEqual(withdrawn_rechecks, [[]])

    def test_many_successful_new_evidence_reviews_keep_failure_retries_and_reject_stale_coverage(self):
        seen_rechecks = []

        def answer(data):
            name, context = data["route"]["id"], data["context"]
            if "late_review" in context and name == "target":
                evidence_count = len(context["cross_route_context"])
                seen_rechecks.append(evidence_count)
                result = review(context)
                if evidence_count == 3 and seen_rechecks.count(3) == 1:
                    result["inputs_used"].pop()
                return result
            if "submission" in context:
                return review(context)
            return work(context, handoffs=() if name == "target" else ("target",))

        plan = self.plan(route("target"), route("one", ["target"]), route("two", ["one"]), route("three", ["two"]))
        result = run(plan, self.directory, Host(answer), timeout_seconds=10)
        self.assertEqual(result["status"], "completed", result["message"])
        self.assertEqual(seen_rechecks, [1, 2, 3, 3])
        self.assertEqual(result["routes"][0]["unresolved_handoffs"], [])

    def test_changed_prerequisite_reopens_approval_without_handoff_to_dependent(self):
        reviewed = []

        def answer(data):
            name, context = data["route"]["id"], data["context"]
            if "submission" in context:
                if name == "frame" and "late_review" in context:
                    return review(context, verdict="revise", note="Revise the prerequisite")
                if name == "target":
                    source = next(row for row in context["cross_route_context"] if row["from_route"] == "frame")
                    reviewed.append((source["source_attempt"], source["findings"], source["handoffs"]))
                return review(context)
            if name == "frame":
                return work(context, findings="Adjusted baseline" if context["previous_version"] else "Original baseline")
            return work(context, handoffs=("frame",) if name == "trigger" else ())

        plan = self.plan(route("frame"), route("target", ["frame"]), route("trigger", ["target"]))
        result = run(plan, self.directory, Host(answer), timeout_seconds=10)
        self.assertEqual(result["status"], "completed", result["message"])
        self.assertEqual(reviewed, [(1, "Original baseline", []), (2, "Adjusted baseline", [])])

    def test_recheck_errors_for_same_evidence_exhaust_the_bounded_budget(self):
        tried = []

        def answer(data):
            name, context = data["route"]["id"], data["context"]
            if "late_review" in context:
                tried.append(context["previous_error"])
                return {**review(context), "checks": []}
            if "submission" in context:
                return review(context)
            return work(context, handoffs=("target",) if name == "source" else ())

        plan = self.plan(route("target"), route("source", ["target"]))
        host = Host(answer)
        result = run(plan, self.directory, host, timeout_seconds=10)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(len(tried), 2)
        self.assertIsNone(tried[0])
        self.assertIn("review needs checks", tried[1])
        self.assertEqual(run(plan, self.directory, host, timeout_seconds=10)["status"], "blocked")
        self.assertEqual(len(tried), 2)

    def test_128_routes_preserve_exact_source_coverage_in_work_and_review(self):
        names = [f"source-{i:03}" for i in range(127)]
        downstream_reviews = []
        downstream_work = []

        def answer(data):
            name, context = data["route"]["id"], data["context"]
            if name != "target":
                return review(context) if "submission" in context else work(context)
            sources = context["cross_route_context"]
            self.assertCountEqual([source["from_route"] for source in sources], names)
            self.assertTrue(all(source["findings"] == "Versioned finding" and
                                source["evidence"] == [{"reference": "fixture", "observation": "Versioned finding"}]
                                for source in sources))
            if "submission" in context:
                result = review(context)
                downstream_reviews.append(result)
                if len(downstream_reviews) == 1:
                    # Keep the correct cardinality but cite one source twice and omit another.
                    result["inputs_used"][-1] = result["inputs_used"][0]
                return result
            result = work(context)
            downstream_work.append(result)
            return result

        plan = self.plan(*(route(source) for source in names), route("target", names))
        # This case checks source coverage across hundreds of persistent dispatches.
        host = Host(answer)
        result = run(plan, self.directory, host, timeout_seconds=90)
        self.assertEqual(result["status"], "completed", result["message"])
        self.assertEqual(len(host.prompts), 257)
        self.assertTrue(all(task["owner"] != task["reviewer"] for task in result["routes"]))
        self.assertEqual(len(downstream_work), 1)
        self.assertEqual(len(downstream_reviews), 2)
        expected = set(names)
        self.assertEqual({row["from_route"] for row in result["routes"][-1]["submission"]["inputs_used"]}, expected)
        self.assertEqual({row["from_route"] for row in result["routes"][-1]["review"]["inputs_used"]}, expected)

    def test_disposition_reaches_downstream_review_synthesis_and_historical_report(self):
        dispositions = {"yes": "adopt", "no": "exclude", "maybe": "uncertain", "target": "adopt"}
        contexts = []

        def answer(data):
            if "reviewed" in data:
                self.assertEqual({row["id"]: row["disposition"] for row in data["reviewed"]}, dispositions)
                return {"conclusion": "Compare the findings", "limits": [],
                        "basis": [{"route": name, "finding": "Checked"} for name in dispositions]}
            name, context = data["route"]["id"], data["context"]
            if name == "target":
                contexts.append(context)
            if "submission" in context:
                self.assertEqual(context["submission"]["disposition"], dispositions[name])
                return review(context)
            return work(context, disposition=dispositions[name])

        plan = self.plan(route("yes"), route("no"), route("maybe"), route("target", ["yes", "no", "maybe"]))
        host = Host(answer)
        result = run(plan, self.directory, host, timeout_seconds=10)
        self.assertEqual(result["status"], "completed")
        for context in contexts:
            self.assertEqual({row["from_route"]: row.get("disposition") for row in context["cross_route_context"]},
                             {key: dispositions[key] for key in ("yes", "no", "maybe")})
        result["synthesis"] = auto.synthesize(host, plan, result, self.directory, lambda: 10)
        text = auto.report(result)
        for disposition in set(dispositions.values()):
            self.assertIn(disposition, text)
        result["routes"][0]["submission"].pop("disposition")
        result["routes"][0].pop("disposition", None)
        self.assertIn("unknown", auto.report(result))

    def test_missing_final_only_retries_that_route_live_and_from_history(self):
        class PartialAnswerHost(Host):
            def __init__(self, interrupt):
                super().__init__(self.answer_route)
                self.interrupt = interrupt
                self.simulated = False
                self.authors = []

            def answer_route(self, data):
                context = data["context"]
                if "submission" in context:
                    return review(context)
                self.authors.append(data["route"]["id"])
                return work(context)

            def run_turns(self, prompts, **options):
                outputs = super().run_turns(prompts, **options)
                if len(outputs) == 2 and not self.simulated:
                    self.simulated = True
                    missing = next(root for root, prompt in prompts.items() if '"id":"two"' in prompt)
                    self.turns[missing, prompts[missing].splitlines()[0]] = {"status": "completed"}
                    outputs.pop(missing)
                    if self.interrupt:
                        raise KeyboardInterrupt
                    raise MissingPeerAnswers("completed without final", outputs)
                return outputs

        for interrupt in (False, True):
            with self.subTest(interrupt=interrupt):
                root = self.directory / str(interrupt)
                plan = self.plan(route("one"), route("two"))
                host = PartialAnswerHost(interrupt)
                if interrupt:
                    with self.assertRaises(KeyboardInterrupt):
                        run(plan, root, host, timeout_seconds=10)
                result = run(plan, root, host, timeout_seconds=10)
                self.assertEqual(result["status"], "completed", result["message"])
                self.assertCountEqual(host.authors, ["one", "two", "two"])

    def test_unreconciled_communication_failure_remains_a_transport_error(self):
        class DisconnectedHost(Host):
            def run_turns(self, prompts, **options):
                self.prompts.append(prompts)
                raise PeerRPCError("Connection dropped before turn status was received")

        host = DisconnectedHost(None)
        result = run(self.plan(route("one"), route("two")), self.directory, host, timeout_seconds=10)
        self.assertEqual(result["status"], "transport_error")
        self.assertIn("Connection dropped", result["message"])
        self.assertEqual(len(host.prompts), 1)

    def test_terminal_turn_failure_preserves_completed_sibling_and_is_not_retried(self):
        class FailedTurnHost(Host):
            def __init__(self, failure_status, cold):
                super().__init__(lambda data: work(data["context"], findings=data["route"]["id"] + " finding"))
                self.failure_status = failure_status
                self.cold = cold

            def run_turns(self, prompts, **options):
                if self.prompts:
                    raise AssertionError("A real failed turn cannot be retried")
                outputs = super().run_turns(prompts, **options)
                failed = next(root for root, prompt in prompts.items() if '"id":"one"' in prompt)
                self.turns[failed, prompts[failed].splitlines()[0]] = {"status": self.failure_status,
                                                                      "error": "Deliberate test failure"}
                outputs.pop(failed)
                if self.cold:
                    raise KeyboardInterrupt
                error = PeerRPCError("Deliberate test failure")
                error.completed_replies = outputs
                error.failed_turns = {failed: self.failure_status + ": Deliberate test failure"}
                raise error

        plan = self.plan(route("one"), route("two"))
        for failure_status in ("failed", "interrupted"):
            for cold in (False, True):
                with self.subTest(failure_status=failure_status, cold=cold):
                    directory = self.directory / f"{failure_status}-{cold}"
                    host = FailedTurnHost(failure_status, cold)
                    if cold:
                        with self.assertRaises(KeyboardInterrupt):
                            run(plan, directory, host, timeout_seconds=10)
                    result = run(plan, directory, host, timeout_seconds=10)
                    self.assertEqual(result["status"], "peer_failed", result["message"])
                    routes = {item["id"]: item for item in result["routes"]}
                    self.assertIn(failure_status, routes["one"]["last_dispatch_error"])
                    self.assertIsNone(routes["one"]["submission"])
                    self.assertEqual(routes["two"]["submission"]["findings"], "two finding")
                    self.assertEqual(routes["two"]["state"], "review")
                    self.assertEqual(len(host.prompts), 2)
                    result = run(plan, directory, host, timeout_seconds=10)
                    self.assertEqual(result["status"], "peer_failed")
                    self.assertEqual(len(host.prompts), 2)

    def test_failed_synthesis_retains_route_evidence_without_reconnecting(self):
        class FailedSynthesisHost(Host):
            def __init__(self, *_arguments, **_options):
                super().__init__(lambda data: review(data["context"]) if "submission" in data["context"]
                                 else work(data["context"], findings=data["route"]["id"] + " finding"))
                self.profiles = {}

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def run_turns(self, prompts, **options):
                if options.get("output_schema") == auto.SUMMARY_SCHEMA:
                    error = PeerRPCError("Synthesis interrupted")
                    error.failed_turns = {next(iter(prompts)): "interrupted: Synthesis interrupted"}
                    raise error
                return super().run_turns(prompts, **options)

        plan_path = self.directory / "fixture.json"
        auto.write_json(plan_path, self.plan(route("one"), route("two")))
        with patch("peer_rpc.PeerRPC", side_effect=FailedSynthesisHost) as factory:
            code, summary = auto.main(["--plan", str(plan_path), "--runs-root", str(self.directory / "runs")])
            self.assertEqual(code, 1)
            self.assertEqual(summary["status"], "peer_failed", summary)
            result = auto.load(Path(summary["result_file"]))
            self.assertIn("Synthesis interrupted", result["message"])
            self.assertEqual({item["submission"]["findings"] for item in result["routes"]},
                             {"one finding", "two finding"})
            self.assertTrue(all(item["review"]["verdict"] == "accept" for item in result["routes"]))
            factory.assert_called_once()
            code, resumed = auto.main(["--resume", summary["run_dir"]])
            self.assertEqual(code, 1)
            self.assertEqual(resumed["status"], "peer_failed")
            self.assertTrue(resumed["historical"])
            factory.assert_called_once()


if __name__ == "__main__":
    unittest.main()
