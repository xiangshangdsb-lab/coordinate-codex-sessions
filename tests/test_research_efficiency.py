"""Research transport payloads and retained evidence across real board transitions."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_research_reliability import Host, review, route, work
import auto
import auto_run
from peer_rpc import PeerRPCError


class RecordingHost(Host):
    def __init__(self, answer):
        super().__init__(answer)
        self.sent = []

    def run_turns(self, prompts, **options):
        self.sent.extend((prompt, options["output_schema"]) for prompt in prompts.values())
        return super().run_turns(prompts, **options)


class ResearchEfficiency(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.plan = auto.normalize({"goal": "Compare", "acceptance": "Verify",
                                    "routes": [route("base"), route("next", ["base"])]}, self.path)

    def test_each_dispatch_carries_one_schema_and_all_required_context(self):
        def answer(task):
            context = task["context"]
            if "submission" in context:
                return review(context)
            return work(context, handoffs=["base"] if task["route"]["id"] == "next" else [])

        for team in (True, False):
            with self.subTest(team=team):
                host = RecordingHost(answer)
                host.team_members = team
                result = auto_run.run(self.plan, self.path / str(team), host)
                self.assertEqual(result["status"], "completed")
                self.assertEqual(len(host.sent), 5)  # Two work/review pairs and one late review.
                for (prompt, schema), task in zip(host.sent, host.prompts):
                    context = task["context"]
                    expected = auto_run.REVIEW_SCHEMA if "submission" in context else auto_run.WORK_SCHEMA
                    self.assertEqual(schema, expected)
                    self.assertNotIn('"additionalProperties"', prompt)
                    scope = auto_run.TEAM_RESEARCH_SCOPE if team else auto_run.ISOLATED_RESEARCH_SCOPE
                    self.assertIn(scope, prompt)
                    if task["route"]["id"] == "next":
                        self.assertEqual(context["cross_route_context"][0]["findings"], "Versioned finding")
                    if "late_review" in context:
                        self.assertEqual(context["cross_route_context"][0]["handoffs"][0]["route_id"], "base")

    def test_summary_sends_structured_evidence_and_preserves_legacy_text(self):
        observation = '第一行\n"quoted" C:\\demo.txt'

        def answer(task):
            if "reviewed" in task:
                return {"conclusion": "Done", "limits": [],
                        "basis": [{"route": name, "finding": "Checked"} for name in ("base", "next")]}
            context = task["context"]
            return review(context) if "submission" in context else work(context, findings=observation)

        host = RecordingHost(answer)
        result = auto_run.run(self.plan, self.path, host)
        self.assertEqual(result["status"], "completed")
        original = result["routes"][0]["evidence"]
        result["routes"][1].update(evidence="Older board text", submission=None)
        auto.synthesize(host, self.plan, result, self.path, lambda: 10)
        current, legacy = host.prompts[-1]["reviewed"]
        self.assertEqual(current["evidence"], [{"reference": "fixture", "observation": observation}])
        self.assertEqual(legacy["evidence"], "Older board text")
        self.assertEqual(result["routes"][0]["evidence"], original)

    def test_only_fresh_summary_skips_history_then_recovers_persisted_answer(self):
        def answer(task):
            if "reviewed" in task:
                return {"conclusion": "Done", "limits": [],
                        "basis": [{"route": name, "finding": "Checked"} for name in ("base", "next")]}
            context = task["context"]
            return review(context) if "submission" in context else work(context)

        class LostReceipt(RecordingHost):
            def run_turns(self, prompts, **options):
                replies = super().run_turns(prompts, **options)
                if options["output_schema"] == auto.SUMMARY_SCHEMA:
                    raise failure
                return replies

        plan_path = self.path / "input.json"
        auto.write_json(plan_path, self.plan)
        for failure in (KeyboardInterrupt(), PeerRPCError("lost receipt")):
            with self.subTest(error=type(failure).__name__), patch("peer_rpc.PeerRPC") as transport:
                host = LostReceipt(answer)
                host.profiles = {}
                transport.return_value.__enter__.return_value = host
                with patch.object(host, "find_turn", wraps=host.find_turn) as history:
                    code, receipt = auto.main(["--plan", str(plan_path), "--runs-root", str(self.path)])
                    if isinstance(failure, KeyboardInterrupt):
                        self.assertEqual(receipt["status"], "interrupted")
                        code, receipt = auto.main(["--resume", receipt["run_dir"]])
                    self.assertEqual((code, receipt["status"]), (0, "completed"))
                    self.assertEqual(len(host.sent), 5)
                    history.assert_called_once()
                    self.assertEqual(history.call_args.args[1],
                                     f"coordination-summary-{Path(receipt['run_dir']).name}-1")
