"""Compare opt-in usage accounting against the same synthetic RPC stream in two checkouts.

Each batch reopens a run directory with four turns, three countable completions,
one malformed usage and one aggregate-only turn. No real process, token or fee.
"""
import argparse
import inspect
from io import StringIO
import json
from pathlib import Path
from statistics import median
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

from measure_efficiency import storage

ROOTS = [str(UUID(int=i)) for i in range(1, 5)]
COUNTS = dict(inputTokens=100, cachedInputTokens=40, cacheWriteInputTokens=4,
              outputTokens=20, reasoningOutputTokens=5, totalTokens=120)


def messages(batch):
    def raw(index, suffix, usage=COUNTS, n=batch):
        return dict(method="rawResponse/completed", params=dict(
            threadId=ROOTS[index], turnId=f"turn-{n}-{index}", responseId=f"resp-{n}-{suffix}", usage=usage))

    if batch:
        yield raw(3, "late", n=batch - 1)  # Replay on a new RPC connection.
    yield raw(0, "first")  # Arrives before turn/start acknowledgement.
    for i, root in enumerate(ROOTS):
        turn = f"turn-{batch}-{i}"
        yield dict(id=i + 1, result={"turn": {"id": turn}})
        if i == 0:
            yield raw(i, "second")
            yield raw(i, "first")
        elif i == 1:
            yield dict(method="thread/tokenUsage/updated", params=dict(
                threadId=root, turnId=turn, tokenUsage={"total": COUNTS, "last": COUNTS}))
        elif i == 2:
            yield raw(i, "invalid", {**COUNTS, "cachedInputTokens": True})
        else:
            yield raw(i, "late")
            yield raw(i, "wrong-turn", n=-1)
        item = dict(type="agentMessage", phase="final_answer", text="ok")
        yield dict(method="turn/completed", params=dict(threadId=root, turn=dict(
            id=turn, status="completed", items=[item])))


def sample(driver, supported, enabled, batches):
    with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", COORDINATE_HOST_USAGE=str(int(enabled))):
        path = Path(tmp).resolve()
        args = {"run_directory": path} if supported else {}
        before = storage()
        start = time.perf_counter()
        for batch in range(batches):
            rpc = driver(path, codex=sys.executable, **args)
            rpc.roots.update(ROOTS)
            wire = "".join(json.dumps(event) + "\n" for event in messages(batch))
            def deliver(request, *, deadline):
                if request["method"] != "turn/start":
                    raise ValueError("Unexpected transport request")
                if request["id"] == len(ROOTS):
                    rpc._read_stdout(SimpleNamespace(stdout=StringIO(wire)), rpc.messages)

            with patch.object(rpc, "_send", side_effect=deliver) as send:
                results = rpc.run_turns(dict.fromkeys(ROOTS, "fixture"), timeout=10)
                if results != dict.fromkeys(ROOTS, "ok") or send.call_count != len(ROOTS):
                    raise ValueError("Unexpected dispatch or completion")
        elapsed = (time.perf_counter() - start) * 1000
        after = storage()
        db = path / "usage.sqlite3"
        usage = None
        if enabled and supported:
            usage = rpc.usage.summary()
            if (usage["bound_turns"] != 4 * batches or usage["turns_with_usage"] != 2 * batches
                    or usage["responses"] != 3 * batches or usage["unknown_responses"] != batches
                    or usage["conflicts"] or usage["tokens"]["total"] != 360 * batches):
                raise ValueError(f"Unexpected synthetic usage: {usage}")
        elif db.exists():
            raise ValueError("Unexpected accounting database")
        metrics = dict(elapsed_ms=elapsed, database_bytes=db.stat().st_size if db.exists() else 0)
        for key in ("read_bytes", "write_bytes"):
            metrics[key] = after[key] - before[key] if key in before and key in after else None
        return usage, metrics


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--batches", type=int, default=32)
    parser.add_argument("--repeat", type=int, default=5)
    args = parser.parse_args()
    scripts = args.root.resolve() / "scripts"
    if not (scripts / "peer_rpc.py").is_file() or not 1 <= args.batches <= 128 or args.repeat < 1:
        parser.error("Expected source checkout, 1–128 batches and a positive repeat count")
    sys.path.insert(0, str(scripts))
    from peer_rpc import PeerRPC
    supported = "run_directory" in inspect.signature(PeerRPC).parameters
    if supported != (scripts / "peer_usage.py").is_file():
        parser.error("Mismatched host usage module and transport")
    for enabled in (False, True):
        rows = [sample(PeerRPC, supported, enabled, args.batches) for _ in range(args.repeat)]
        if any(row[0] != rows[0][0] for row in rows):
            raise ValueError("Nonrepeatable synthetic accounting")
        values = {}
        for key in rows[0][1]:
            samples = [row[1][key] for row in rows]
            values[key] = None if None in samples else round(median(samples), 3)
        print(json.dumps(dict(synthetic=True, opt_in=enabled, supported=supported, repeat=args.repeat,
                              requests=4 * args.batches, usage=rows[0][0], medians=values), sort_keys=True))


if __name__ == "__main__":
    main()
