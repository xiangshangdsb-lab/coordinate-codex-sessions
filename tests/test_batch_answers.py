"""V1 dispatch checkpoints must preserve every event without repeatedly encoding long replies."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import develop_checkpoint as cp


def canonical(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, allow_nan=False, separators=(",", ":"))


class BatchAnswers(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.path = self.folder / "dispatch.json"
        self.rpc = SimpleNamespace(supports_dispatch_events=True, dispatch_event=None)
        self.roots = ['z', 'n"', '新', 'f', 'a', '😀', 'y', 'x', 'b', 'e']
        self.prompts = {k: "prepare " + k for k in self.roots}
        self.answers = {k: ('答复 ' + k + '\n😀\t"\\\r\ud800') * 1100 for k in self.roots}

    def read(self):
        raw = self.path.read_text("ascii")
        data = json.loads(raw)["data"]
        body = canonical(data)
        digest = hashlib.sha256(body.encode("ascii")).hexdigest()
        self.assertEqual(raw, '{"sha256":"' + digest + '","data":' + body + '}\n')
        return data["batches"][-1]

    def test_out_of_order_answers_keep_each_event_with_linear_encoding_work(self):
        seen, sent, answers = [], {}, {}
        encode = cp._encode

        def measure(value):
            raw = encode(value)
            seen.append(len(raw))
            return raw

        def observe(root, stage, value):
            if stage == "verified":
                answers[root] = value
            else:
                sent[root] = value
            batch = self.read()
            self.assertEqual(batch["answers"], answers)
            self.assertEqual(batch["sent"], sent)

        def deliver(prompts, *_):
            for root in prompts:
                self.rpc.dispatch_event(root, "sending", None)
                self.rpc.dispatch_event(root, "started", "turn-" + root)
            for root in reversed(prompts):
                self.rpc.dispatch_event(root, "verified", self.answers[root])
            return {}

        self.rpc.dispatch_event = observe
        self.rpc.run_turns = deliver
        with patch.object(cp, "_encode", measure):
            result = cp.Checkpoint(self.folder, {}).run(self.rpc, self.prompts, 60, {}, stage="review")
        self.assertEqual(list(result.items()), list(self.answers.items()))
        self.assertEqual(answers, self.answers)
        self.assertLess(sum(seen), 2 * len(canonical(self.answers)))

    def test_mutable_access_mid_batch_cannot_reuse_an_obsolete_answer(self):
        state = cp.Checkpoint(self.folder, {})
        first, second = self.roots[:2]
        changed = "X" + self.answers[first][1:]

        def deliver(prompts, *_):
            self.rpc.dispatch_event(first, "verified", self.answers[first])
            exposed = state.data["batches"][-1]["answers"]
            exposed[first] = changed
            self.rpc.dispatch_event(second, "started", "ack")
            self.assertEqual(self.read()["answers"][first], changed)
            exposed[first] = self.answers[first]
            self.rpc.dispatch_event(second, "verified", "ok")
            return {}

        self.rpc.run_turns = deliver
        result = state.run(self.rpc, {first: "one", second: "two"}, 60, {})
        self.assertEqual(result, {first: self.answers[first], second: "ok"})
        self.assertEqual(self.read()["answers"], result)

    def test_failed_replace_preserves_prior_bytes_then_resumes_only_missing_roots(self):
        first, second = self.roots[:2]
        prompts = {first: "one", second: "two"}
        snapshots = []

        def stop(outgoing, *_):
            self.rpc.dispatch_event(first, "verified", self.answers[first])
            snapshots.append(self.path.read_bytes())
            with patch("os.replace", side_effect=OSError("not published")):
                self.rpc.dispatch_event(second, "sending", None)

        self.rpc.run_turns = stop
        with self.assertRaisesRegex(OSError, "not published"):
            cp.Checkpoint(self.folder, {}).run(self.rpc, prompts, 60, {})
        self.assertEqual(self.path.read_bytes(), snapshots[0])
        self.assertEqual(list(self.folder.iterdir()), [self.path])

        def finish(outgoing, *_):
            self.assertEqual(list(outgoing), [second])
            self.rpc.dispatch_event(second, "verified", self.answers[second])
            return {}

        self.rpc.run_turns = finish
        resumed = cp.Checkpoint(self.folder, {}, resume=True)
        self.assertEqual(resumed.run(self.rpc, prompts, 60, {}), {k: self.answers[k] for k in prompts})
        self.assertEqual(self.read()["answers"], {k: self.answers[k] for k in prompts})

    def test_extended_old_batch_and_null_reply_survive_a_cold_resume(self):
        first, second, third = self.roots[:3]
        prompts = {k: "inspect" for k in (first, second, third)}

        def pause(*_):
            self.rpc.dispatch_event(first, "verified", self.answers[first])
            raise KeyboardInterrupt

        self.rpc.run_turns = pause
        with self.assertRaises(KeyboardInterrupt):
            cp.Checkpoint(self.folder, {}).run(self.rpc, prompts, 60, {})
        data = json.loads(self.path.read_bytes())["data"]
        batch = data["batches"][0]
        batch["answers"][second] = None
        batch["additional"] = {"prior": [1, "保留"]}
        self.path.write_text(json.dumps(dict(data=data, sha256=hashlib.sha256(canonical(data).encode()).hexdigest()),
                                        indent=2), encoding="utf-8")

        def finish(outgoing, *_):
            self.assertEqual(list(outgoing), [third])
            self.rpc.dispatch_event(third, "verified", "new")
            return {}

        self.rpc.run_turns = finish
        with self.assertRaises(cp.MissingPeerAnswers) as raised:
            cp.Checkpoint(self.folder, {}, resume=True).run(self.rpc, prompts, 60, {})
        self.assertEqual(raised.exception.replies, {first: self.answers[first], third: "new"})
        batch["answers"][third] = "new"
        self.assertEqual(self.read(), batch)

    def test_same_root_in_next_batch_and_conflicting_evidence(self):
        first, second = self.roots[:2]
        prompts = {first: "one", second: "two"}
        state = cp.Checkpoint(self.folder, {})
        expected = {k: self.answers[k] for k in prompts}
        self.rpc.run_turns = lambda *_: expected
        self.assertEqual(state.run(self.rpc, prompts, 60, {}), expected)
        original = self.read()
        changed = "X" + expected[first][1:]

        def conflict(*_):
            self.rpc.dispatch_event(first, "verified", changed)
            self.rpc.dispatch_event(first, "verified", expected[first])

        self.rpc.run_turns = conflict
        with self.assertRaises(cp.PeerRPCError):
            state.run(self.rpc, prompts, 60, {})
        latest = self.read()
        self.assertEqual(latest["answers"], {first: changed})
        self.assertIn(first, latest["failed"])
        self.assertEqual(json.loads(self.path.read_bytes())["data"]["batches"][0], original)
        with self.assertRaisesRegex(ValueError, "failed turns"):
            cp.load_context(self.folder, for_resume=True)

    def test_interleaved_runs_do_not_share_evidence_or_discard_a_later_batch(self):
        early, late = self.roots[:2]
        prompts = {early: "A", late: "B"}
        other = self.folder / "parallel"
        other.mkdir()
        second = SimpleNamespace(supports_dispatch_events=True, dispatch_event=None)
        outer_reply = self.answers[early]
        inner_reply = "Z" + outer_reply[1:]

        def nested(*_):
            second.dispatch_event(early, "verified", inner_reply)
            second.dispatch_event(late, "verified", "inside")
            return {}

        def outer(*_):
            self.rpc.dispatch_event(early, "verified", outer_reply)
            nested_state = cp.Checkpoint(other, {})
            self.assertEqual(nested_state.run(second, prompts, 60, {}), {early: inner_reply, late: "inside"})
            self.rpc.dispatch_event(late, "verified", "outside")
            return {}

        second.run_turns = nested
        self.rpc.run_turns = outer
        state = cp.Checkpoint(self.folder, {})
        state.run(self.rpc, prompts, 60, {})
        self.assertEqual(self.read()["answers"], {early: outer_reply, late: "outside"})
        self.assertEqual(json.loads((other / "dispatch.json").read_bytes())["data"]["batches"][0]["answers"],
                         {early: inner_reply, late: "inside"})

        self.rpc.run_turns = lambda *_: {late: "later"}
        state.run(self.rpc, {late: "next"}, 60, {})
        data = json.loads(self.path.read_bytes())["data"]
        later = data["batches"][-1]
        del data["batches"][0]["answers"][late]
        envelope = dict(data=data, sha256=hashlib.sha256(canonical(data).encode()).hexdigest())
        self.path.write_text(json.dumps(envelope), encoding="utf-8")
        resumed = cp.Checkpoint(self.folder, {}, resume=True)
        self.assertEqual(resumed.run(self.rpc, prompts, 60, {}), {early: outer_reply, late: "later"})
        self.assertEqual(self.read(), later)
        self.rpc.run_turns = lambda *_: self.fail("duplicate later dispatch")
        self.assertEqual(resumed.run(self.rpc, {late: "next"}, 60, {}), {late: "later"})


if __name__ == "__main__":
    unittest.main()
