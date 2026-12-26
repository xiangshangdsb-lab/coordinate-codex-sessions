"""Profile board reads and work_context JSON parsing on two deterministic offline peers.

Run from the repository root. Counts are accumulated decoding work, not peak
memory, network usage, or model tokens. Timing includes local instrumentation.
"""
import argparse
from collections import Counter
import json
from pathlib import Path
import sys
import tempfile
import time
from unittest.mock import patch

ROOT = Path.cwd()
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "tests")]
import auto
import auto_run
import board
from test_research_reliability import Host, review, route, work


def measure(count, *, chain=False):
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp).resolve()
        plan = auto.normalize({"goal": "Compare", "cwd": str(path), "acceptance": "Review evidence",
                               "routes": [route(f"r{i}", [f"r{i-1}"] if chain and i else [])
                                          for i in range(count)]}, path)

        def answer(data):
            context = data["context"]
            if "submission" in context:
                return review(context)
            return work(context, findings="a" * 1000)

        metrics = Counter()
        loads = json.loads
        method = auto_run.Run.work_context.__code__

        def counted(payload, *args, **kwargs):
            if sys._getframe(1).f_code is method:
                metrics["calls"] += 1
                metrics["characters"] += len(payload)
            return loads(payload, *args, **kwargs)

        connect = board.connect

        def trace(statement):
            if statement.lstrip().upper().startswith(("SELECT", "WITH")):
                metrics["reads"] += 1

        def traced(*args, **kwargs):
            conn = connect(*args, **kwargs)
            conn.set_trace_callback(trace)
            return conn

        start = time.monotonic()
        with patch.object(json, "loads", counted), patch.object(board, "connect", traced):
            result = auto_run.run(plan, path, Host(answer), timeout_seconds=180)
        if result["status"] != "completed" or len(result["routes"]) != count:
            raise RuntimeError(result["status"])
        return [count, metrics["reads"], metrics["calls"], metrics["characters"], (path / "board.sqlite3").stat().st_size,
                round(time.monotonic() - start, 3)]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chain", action="store_true", help="Make each route depend on the previous one")
    args = parser.parse_args()
    print("routes,reads,decodes,characters,sqlite_bytes,elapsed_seconds")
    for routes in (16, 32, 64, 128):
        print(*measure(routes, chain=args.chain), sep=",", flush=True)
