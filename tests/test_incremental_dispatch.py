"""Fidelity, bounded allocations and recovery using only synthetic participants."""
import gc
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import weakref

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import develop_checkpoint as cp


class IncrementalDispatch(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.rpc = SimpleNamespace(supports_dispatch_events=True, dispatch_event=None)
        self.context = {"plan": {"constraints": ["\t分路🙂\r\n" * 20000, "  ", "\ud800"]}}
        self.path = self.folder / "dispatch.json"

    def test_durable_bytes_and_serialization_budget_on_each_event(self):
        canonical = cp._encode(self.context)
        encoded = 0
        writes = []
        encode = cp._encode
        write = cp.auto.write_text

        def measure(data):
            nonlocal encoded
            raw = encode(data)
            encoded += len(raw)
            return raw

        def inspect(path, text):
            envelope = json.loads(text)
            data = envelope["data"]
            payload = encode(data)
            self.assertEqual(encode(data["context"]), canonical)
            self.assertEqual(envelope["sha256"], cp.hashlib.sha256(payload).hexdigest())
            self.assertIn('"data":' + payload.decode("ascii") + '}', text)
            writes.append(len(data["batches"]))
            write(path, text)

        def deliver(prompts, timeout, schema):
            for root in prompts:
                self.rpc.dispatch_event(root, "sending", None)
                self.rpc.dispatch_event(root, "started", "turn-" + root)
                self.rpc.dispatch_event(root, "verified", "原文 " + root)
            return {}

        self.rpc.run_turns = deliver
        with patch.object(cp, "_encode", measure), patch.object(cp.auto, "write_text", inspect):
            checkpoint = cp.Checkpoint(self.folder, self.context)
            self.context["plan"]["constraints"].clear()
            for key in ("A", "B", "C"):
                checkpoint.run(self.rpc, {key: "check"}, 30, {}, stage="author")
        self.assertEqual(writes, [0] + [1] * 4 + [2] * 4 + [3] * 4)
        self.assertLess(encoded, 3 * len(canonical))
        self.assertEqual(cp._encode(cp.load_context(self.folder)), canonical)

    def test_completed_callback_does_not_pin_previous_batch_until_gc(self):
        self.rpc.run_turns = lambda *args: {"r": "ok"}
        class Prompts(dict):
            pass
        checkpoint = cp.Checkpoint(self.folder, {})
        gc.collect()
        enabled = gc.isenabled()
        gc.disable()
        try:
            prompts = Prompts(r="A" * 500000)
            ref = weakref.ref(prompts)
            checkpoint.run(self.rpc, prompts, 30, {})
            del prompts
            self.assertTrue(ref() is None)
        finally:
            if enabled:
                gc.enable()

    def test_large_batch_keeps_exact_legacy_signatures_and_delivery_order(self):
        raw = {k: ("分路🍃" + k + '\t\r\n"\\') * 9000 + "\ud800" for k in "zqbacfed"}
        schema = {"空": False, "a": ["\n", 0, None, "🧪"]}
        prompts = cp.pack_prompts(raw.items())
        seen = []
        def deliver(outgoing, timeout, model_schema):
            for key, prompt in outgoing.items():
                self.assertEqual(prompt.split("\n", 1)[1], raw[key])
                seen.append(key)
            return {k: k for k in seen}
        self.rpc.run_turns = deliver
        checkpoint = cp.Checkpoint(self.folder, {})
        checkpoint.run(self.rpc, prompts, 30, schema, stage="review")
        self.assertEqual(seen, list(raw))
        batch = cp._read(self.folder)["batches"][0]
        self.assertEqual(batch["signature"], cp._digest([0, raw, schema]))
        self.assertEqual(dict(prompts), raw)
        self.rpc.run_turns = lambda *a: self.fail("duplicate dispatch")
        prior = cp.Checkpoint(self.folder, {}, resume=True)
        self.assertEqual(prior.run(self.rpc, raw, 30, schema), {k: k for k in raw})
        changed = cp.pack_prompts(dict(raw, z=raw["z"][:-1] + "!").items())
        with self.assertRaisesRegex(ValueError, "replay mismatch"):
            cp.Checkpoint(self.folder, {}, resume=True).run(self.rpc, changed, 30, schema)

    def test_partial_restart_keeps_future_batches_and_rejects_changed_context(self):
        def pause(prompts, *args):
            self.rpc.dispatch_event("b", "verified", "B")
            raise KeyboardInterrupt
        self.rpc.run_turns = lambda prompts, *args: {k: k.upper() for k in prompts}
        checkpoint = cp.Checkpoint(self.folder, self.context)
        first, second = {"a": "first"}, {"b": "second", "c": "third"}
        checkpoint.run(self.rpc, first, 30, {})
        self.rpc.run_turns = pause
        with self.assertRaises(KeyboardInterrupt):
            checkpoint.run(self.rpc, second, 30, {})
        with self.assertRaisesRegex(ValueError, "context changed"):
            cp.Checkpoint(self.folder, dict(self.context, extra=True), resume=True)
        data = cp._read(self.folder)
        data["extra"] = {"opaque": True}
        data["batches"].append({"next": "must survive"})
        self.path.write_text(json.dumps(dict(data=data, sha256=cp._digest(data))), encoding="utf-8")
        def remaining(prompts, *args):
            self.assertEqual(list(prompts), ["c"])
            return {"c": "C"}
        self.rpc.run_turns = remaining
        resumed = cp.Checkpoint(self.folder, self.context, resume=True)
        self.assertEqual(resumed.run(self.rpc, first, 30, {}), {"a": "A"})
        self.assertEqual(resumed.run(self.rpc, second, 30, {}), {"b": "B", "c": "C"})
        final = cp._read(self.folder)
        self.assertEqual(final["extra"], data["extra"])
        self.assertEqual(final["batches"][-1], data["batches"][-1])
        self.assertEqual(final["batches"][0], data["batches"][0])

    def test_sealed_evidence_is_not_reencoded_at_each_later_ack(self):
        payload = "证据🙂\n" * 8000
        seen = []
        encode = cp._encode
        total = 0
        def measure(value):
            nonlocal total
            raw = encode(value)
            total += len(raw)
            return raw
        def deliver(prompts, *_):
            for key in prompts:
                if seen:
                    seen[-1](key, "started", "late")
                self.rpc.dispatch_event(key, "sending", None)
                self.rpc.dispatch_event(key, "started", key)
                self.rpc.dispatch_event(key, "verified", payload + key)
                seen.append(self.rpc.dispatch_event)
            return {}
        self.rpc.run_turns = deliver
        with patch.object(cp, "_encode", measure):
            checkpoint = cp.Checkpoint(self.folder, {"goal": "source" * 900})
            for i in range(10):
                checkpoint.run(self.rpc, {str(i): "do"}, 30, {})
        batches = cp._read(self.folder)["batches"]
        self.assertEqual([b["answers"] for b in batches], [{str(i): payload + str(i)} for i in range(10)])
        self.assertLess(total, 3 * len(encode(batches)))

    def test_exposing_mutable_state_invalidates_context_and_closed_batch_caches(self):
        self.rpc.run_turns = lambda prompts, *args: {k: "ack" for k in prompts}
        state = cp.Checkpoint(self.folder, self.context)
        for key in ("a", "b"):
            state.run(self.rpc, {key: "check"}, 30, {})
        exposed = state.data
        exposed["context"]["note"] = "changed"
        exposed["batches"][0]["answers"]["a"] = "updated"
        state._save()
        self.assertEqual(cp._read(self.folder), exposed)
        previous = self.path.read_bytes()
        exposed["context"]["invalid"] = float("nan")
        with self.assertRaises(ValueError):
            state._save()
        self.assertEqual(self.path.read_bytes(), previous)
