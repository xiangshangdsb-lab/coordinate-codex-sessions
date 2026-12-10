"""Profile work_context JSON parsing on two deterministic offline peers.

Run from the repository root. Counts are accumulated decoding work, not peak
memory, network usage, or model tokens. Timing includes local instrumentation.
"""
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
from test_research_reliability import Host, review, route, work


def measure(count):
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp).resolve()
        plan = auto.normalize({"goal": "Compare", "cwd": str(path), "acceptance": "Review evidence",
                               "routes": [route(f"r{i}") for i in range(count)]}, path)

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

        start = time.monotonic()
        with patch.object(json, "loads", counted):
            result = auto_run.run(plan, path, Host(answer), timeout_seconds=180)
        if result["status"] != "completed":
            raise RuntimeError(result["status"])
        return [count, metrics["calls"], metrics["characters"], (path / "board.sqlite3").stat().st_size,
                round(time.monotonic() - start, 3)]


if __name__ == "__main__":
    print("routes,decodes,characters,sqlite_bytes,elapsed_seconds")
    for routes in (16, 32, 64, 128):
        print(*measure(routes), sep=",", flush=True)
