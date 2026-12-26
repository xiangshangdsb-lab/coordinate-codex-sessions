"""Every research turn is self contained, including after a cold restart."""
import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_research_reliability import Host, route, review, work
import auto
import auto_run
from peer_rpc import PeerRPC


BODY = ('Evidence 证据 "A"\\B\n🧭\u2028e\u0301 one\n' * 140) + "END-EVIDENCE"
GOAL = "Check the exact primary source.\n" * 220 + "KEEP-GOAL"
NOTE = "In input evidence, findings_and_observation is both the full finding and the full observation for that reference. Check it independently."


class InlineContext(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name).resolve()
        self.plan = auto.normalize(dict(goal=GOAL, acceptance="KEEP-ACCEPT",
                                         routes=[route("a"), route("b", ["a"])]), self.path)

    def play(self, version, supply=None):
        def answer(data):
            ctx = data["context"]
            if "submission" in ctx:
                return review(ctx)
            value = work(ctx, findings=BODY)
            if supply:
                supply(value)
            return value

        host = Host(answer)
        host.inline_evidence_version = version
        result = auto_run.run(self.plan, self.path, host, timeout_seconds=20, poll_interval=0)
        self.assertEqual(result["status"], "completed", result["message"])
        self.assertTrue(all(r["owner"] != r["reviewer"] and r["result"] == BODY for r in result["routes"]))
        with auto_run.transaction(self.path / "board.sqlite3", write=False) as db:
            prompts = [row[0] for row in db.execute("SELECT prompt FROM dispatches ORDER BY id")]
        self.assertEqual(len(prompts), 4)
        self.assertEqual(len(host.prompts), 4)
        host.prompts.clear()
        replay = auto_run.run(self.plan, self.path, host, timeout_seconds=20, poll_interval=0)
        self.assertEqual(replay["routes"], result["routes"])
        self.assertFalse(host.prompts)
        return prompts

    def test_all_four_frames_have_exact_goal_and_independent_per_source_originals(self):
        version = getattr(PeerRPC, "inline_evidence_version", None)
        for pos, prompt in enumerate(self.play(version)):
            header, _, body = prompt.partition("Project task: ")
            data = json.loads(body)
            self.assertEqual(data["goal"], GOAL)
            self.assertEqual(data["acceptance"], "KEEP-ACCEPT")
            self.assertEqual(data["route"], self.plan["routes"][pos // 2])
            ctx = data["context"]
            records = ctx["cross_route_context"] + ([ctx["submission"]] if pos % 2 else [])
            self.assertEqual(len(records), [0, 1, 1, 2][pos])
            self.assertEqual(header.split("\n").count(NOTE), int(bool(pos)))
            if pos >= 2:
                source = records[0]
                self.assertEqual((source["from_route"], source["source_attempt"], source["source_dispatch_id"]),
                                 ("a", 1, 1))
            for row in records:
                self.assertNotIn("findings", row)
                self.assertEqual(row["evidence"], [{"reference": "fixture", "findings_and_observation": BODY}])
            self.assertEqual(body.count("END-EVIDENCE"), len(records))
            if pos % 2:
                self.assertIn("Independently verify", header)
        self.assertEqual(version, 1)

    def test_no_capability_uses_full_shape(self):
        for prompt in self.play(None)[1:]:
            self.assertNotIn(NOTE, prompt)
            self.assertIn('"observation":', prompt)
            self.assertIn('"findings":', prompt)

    def test_cold_pending_review_restores_original_fields_when_transport_changes(self):
        first = Host(lambda data: work(data["context"], findings=BODY))
        first.inline_evidence_version = 1
        dispatch = auto_run.Run.dispatch

        def stop(runner, pending, peers):
            if any(row["stage"] == "review" for row in pending):
                raise KeyboardInterrupt
            return dispatch(runner, pending, peers)

        with patch.object(auto_run.Run, "dispatch", stop), self.assertRaises(KeyboardInterrupt):
            auto_run.run(self.plan, self.path, first, timeout_seconds=20, poll_interval=0)
        with auto_run.transaction(self.path / "board.sqlite3", write=False) as db:
            saved = db.execute("SELECT prompt FROM dispatches WHERE state='ready'").fetchone()[0]
        self.assertIn(NOTE, saved)
        received = []

        def legacy(data):
            ctx = data["context"]
            received.append(data)
            return review(ctx) if "submission" in ctx else work(ctx, findings=BODY)

        next_host = Host(legacy)
        next_host.inline_evidence_version = 2
        result = auto_run.run(self.plan, self.path, next_host, timeout_seconds=20, poll_interval=0)
        self.assertEqual(result["status"], "completed", result["message"])
        self.assertEqual(len(received), 3)
        self.assertEqual(received[0]["context"]["submission"], work({"cross_route_context": []}, findings=BODY))
        self.assertEqual(received[0]["goal"], GOAL)
        self.assertEqual(next(iter(next_host.turns))[1], saved.partition("\n")[0])

    def test_no_approximate_equality_or_cross_reference_folding(self):
        def more(row):
            row["evidence"].append(dict(reference="other", observation=BODY + " "))
        for prompt in self.play(1, more)[1:]:
            self.assertNotIn(NOTE, prompt)
            self.assertIn('"reference":"other"', prompt)
            self.assertIn("END-EVIDENCE ", prompt)

    def test_same_marker_cannot_authorize_corrupt_review_after_restart(self):
        first = Host(lambda data: work(data["context"], findings=BODY))
        first.inline_evidence_version = 1
        dispatch = auto_run.Run.dispatch

        def stop(runner, pending, peers):
            if any(row["stage"] == "review" for row in pending):
                raise KeyboardInterrupt
            return dispatch(runner, pending, peers)

        with patch.object(auto_run.Run, "dispatch", stop), self.assertRaises(KeyboardInterrupt):
            auto_run.run(self.plan, self.path, first, timeout_seconds=20, poll_interval=0)
        with auto_run.transaction(self.path / "board.sqlite3") as db:
            db.execute("UPDATE dispatches SET prompt=replace(prompt,'END-EVIDENCE','WRONG') WHERE state='ready'")
        for version in (1, None):
            resumed = Host(lambda data: review(data["context"]))
            resumed.inline_evidence_version = version
            with self.assertRaises(auto_run.AutoRunError):
                auto_run.run(self.plan, self.path, resumed, timeout_seconds=20, poll_interval=0)
            self.assertFalse(resumed.prompts)

    def test_mutation_at_prompt_creation_is_rejected_before_the_host(self):
        first = Host(lambda data: work(data["context"], findings=BODY))
        first.inline_evidence_version = 1
        runner = auto_run.Run(self.plan, self.path, first, 20, 2, 0)
        runner.setup()
        with auto_run.transaction(self.path / "board.sqlite3") as db:
            db.execute("CREATE TRIGGER mutate AFTER INSERT ON dispatches WHEN NEW.stage='review' BEGIN "
                       "UPDATE dispatches SET prompt=replace(prompt,'END-EVIDENCE','WRONG') WHERE id=NEW.id; END")
        with self.assertRaises(auto_run.AutoRunError):
            runner.execute()
        self.assertTrue(all("submission" not in item["context"] for item in first.prompts))

    def test_unknown_versions_and_nonidentical_observations_stay_literal(self):
        row = work({"cross_route_context": []}, findings=BODY)
        ctx = {"cross_route_context": [], "submission": row}
        for v in (False, True, 0, None, 1.0, 2, "1"):
            self.assertIs(auto_run.inline_context(ctx, v), ctx)
        for different in (BODY + " ", BODY.replace("e\u0301", "é"), BODY[:-1], BODY.lower(), ""):
            row["evidence"][0]["observation"] = different
            self.assertIs(auto_run.inline_context(ctx, 1), ctx)
        row["evidence"][0]["observation"] = BODY
        row["evidence"][0]["extra"] = "metadata"
        self.assertIs(auto_run.inline_context(ctx, 1), ctx)
        del row["evidence"][0]["extra"]
        row["evidence"][0]["observation"] = row["findings"] = "short"
        self.assertIs(auto_run.inline_context(ctx, 1), ctx)

    def test_only_the_matching_row_changes_and_source_is_never_mutated(self):
        row = work({"cross_route_context": []}, findings=BODY)
        original = dict(row, from_route="A", source_attempt=1, source_dispatch_id=4)
        other = dict(row, from_route="B", source_attempt=2, source_dispatch_id=9, findings="Other")
        ctx = dict(cross_route_context=[original, other], previous_version=row)
        before = auto_run.encode(ctx)
        projected = auto_run.inline_context(ctx, 1)
        self.assertEqual(auto_run.encode(ctx), before)
        self.assertEqual(projected["previous_version"], row)
        first, second = projected["cross_route_context"]
        self.assertNotIn("findings", first)
        self.assertEqual(first["evidence"][0]["findings_and_observation"], BODY)
        self.assertEqual(second, other)
        self.assertEqual([r["source_dispatch_id"] for r in (first, second)], [4, 9])

    def frame(self, value, encoding="utf-8"):
        rpc = PeerRPC(self.path, codex=sys.executable)
        stream = io.BytesIO()
        pipe = io.TextIOWrapper(stream, encoding=encoding, errors="replace")
        rpc.process = SimpleNamespace(stdin=pipe)
        self.addCleanup(pipe.close)
        message = {"id": 1, "method": "turn/start", "params": {"input": [{"type": "text", "text": value}]}}
        rpc._send(message)
        raw = stream.getvalue()
        self.assertEqual(json.loads(raw), message)
        self.assertEqual(len(raw.decode().splitlines()), 1)
        return raw

    def test_utf8_wire_retains_all_characters_with_one_frame(self):
        raw = self.frame(BODY + "\r\n\u0085\u2029\x00")
        self.assertIn("证据".encode(), raw)
        self.assertLess(len(raw), len(json.dumps(BODY).encode()))

    def test_non_utf8_pipe_or_lone_surrogate_cannot_silently_replace_text(self):
        self.assertTrue(self.frame("☀", "ascii").isascii())
        self.assertTrue(self.frame("🧭\ud800").isascii())


if __name__ == "__main__":
    unittest.main()
