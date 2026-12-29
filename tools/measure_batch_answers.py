"""Alternate V1 dispatches against the released encoder. No host, model or user data."""
import argparse
from contextlib import ExitStack
import hashlib
import importlib.util
import json
import math
from pathlib import Path
import statistics
import sys
import tempfile
import time
import tracemalloc
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import develop_checkpoint as current

CASES = ("low", "short", "mixed", "wave", "interleaved", "resume", "large")


def require(ok, message):
    if not ok:
        raise AssertionError(message)


def baseline(folder):
    package = ROOT / "dist/v1.6.37/codex-team.zip"
    require(hashlib.sha256(package.read_bytes()).hexdigest() ==
            "b4a9383077c1b8fcb4ac84f50ba1f8f2ff9100f0168e47944385711be57701e0", "baseline ZIP drift")
    with ZipFile(package) as archive:
        path = archive.extract("codex-team/scripts/develop_checkpoint.py", folder)
    spec = importlib.util.spec_from_file_location("released_checkpoint", path)
    prior = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(prior)
    return prior


def exercise(cp, old, case, sample):
    keys = list("zdbgaycpfx"[:2 if case == "low" else 10])
    prompts = {k: "Check " + k for k in keys}
    row = "Field 0001, original text.  保留换行。😀\r\n"
    count = 3000 if case == "large" else 360
    replies = {k: k + row * (2 if case in ("low", "short") or case == "mixed" and i != len(keys) - 1 else count)
               for i, k in enumerate(keys)}
    rpc = SimpleNamespace(supports_dispatch_events=True, dispatch_event=None)
    resume = case == "resume"
    sent = []
    writes = []
    encoded = 0
    counter = iter(range(1, 100))
    write, encode = cp.auto.write_text, cp._encode

    def persist(path, text):
        write(path, text)
        raw = path.read_bytes()
        writes.append((len(raw), hashlib.sha256(raw).hexdigest()))

    def measure(obj):
        nonlocal encoded
        data = encode(obj)
        encoded += len(data)
        return data

    def deliver(outgoing, *_):
        actors = list(outgoing)
        for key in actors:
            sent.append(key)
            rpc.dispatch_event(key, "sending", None)
            if case == "interleaved":
                rpc.dispatch_event(key, "started", "ack-" + key)
                rpc.dispatch_event(key, "verified", replies[key])
        if case != "interleaved":
            for key in actors:
                rpc.dispatch_event(key, "started", "ack-" + key)
            for key in reversed(actors):
                rpc.dispatch_event(key, "verified", replies[key])
        return {k: replies[k] for k in actors}

    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        with ExitStack() as stack:
            # Deterministic synthetic markers allow comparison of EVERY saved envelope.
            def marker():
                return f"[codex-team dispatch {next(counter):048x}]"
            for module in {old, cp}:
                stack.enter_context(patch.object(module, "_marker", marker))
            if resume:
                def stop(outgoing, *_):
                    deliver(keys[:5])
                    raise InterruptedError
                rpc.run_turns = stop
                try:
                    old.Checkpoint(folder, {}).run(rpc, prompts, 60, {}, stage="review")
                except InterruptedError:
                    pass
            rpc.run_turns = deliver
            if sample == "audit":
                stack.enter_context(patch.object(cp.auto, "write_text", persist))
                stack.enter_context(patch.object(cp, "_encode", measure))
            if sample == "peak":
                tracemalloc.start()
                stack.callback(tracemalloc.stop)
            start = time.perf_counter_ns()
            result = cp.Checkpoint(folder, {}, resume=resume).run(rpc, prompts, 60, {}, stage="review")
            elapsed = (time.perf_counter_ns() - start) / 1e6
            peak = tracemalloc.get_traced_memory()[1] if sample == "peak" else None
        require(sent == keys and list(result.items()) == list(replies.items()), "lost, reordered or repeated answer")
        rpc.run_turns = lambda *_: require(False, "unexpected old reader dispatch")
        require(old.Checkpoint(folder, {}, resume=True).run(rpc, prompts, 60, {}, stage="review") == replies,
                "rollback failed")
        return elapsed, peak, writes, encoded


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", type=int, default=21)
    parser.add_argument("--case", choices=CASES, action="append")
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("positive repeat required")
    with tempfile.TemporaryDirectory() as tmp:
        old = baseline(tmp)
        for case in args.case or CASES:
            variants = [("released", old), ("current", current)]
            times = {name: [] for name, _ in variants}
            expected = None
            for i in range(args.repeat + 1):
                for name, cp in variants[::(-1 if i % 2 else 1)]:
                    ms = exercise(cp, old, case, "time")[0]
                    if i:
                        times[name].append(ms)
            for name, cp in variants:
                _, _, writes, encoded = exercise(cp, old, case, "audit")
                require(len(writes) == {"low": 8, "resume": 16}.get(case, 32), "changed write count")
                if expected is None:
                    expected = writes
                require(expected == writes, "changed durable bytes")
                peak = exercise(cp, old, case, "peak")[1]
                values = sorted(times[name])
                print(json.dumps(dict(case=case, runtime=name, median_ms=round(statistics.median(values), 3),
                                      p95_ms=round(values[math.ceil(.95 * len(values))-1], 3), peak_bytes=peak,
                                      encoded_bytes=encoded, writes=len(writes), written_bytes=sum(n for n,_ in writes),
                                      tokens=None)), flush=True)


if __name__ == "__main__":
    main()
