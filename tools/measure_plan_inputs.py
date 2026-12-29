"""Measure V1 plan preparation through the transport boundary, entirely offline."""
import argparse
import gc
import json
from pathlib import Path
from statistics import median
import sys
import tempfile
import time
import tracemalloc
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import develop


class Prepared(Exception):
    pass


def measure(parent, tasks, per_task, size, repeat):
    root = parent / "work"
    root.mkdir()
    data = b"\xff" * size
    (root / "shared").write_bytes(data)
    rows = []
    for i in range(tasks):
        names = [f"input-{i}-{j}" for j in range(per_task)]
        for name in names:
            (root / name).write_bytes(data)
        target = f"output-{i}"
        (root / target).write_bytes(b"before")
        rows.append(dict(id=f"t{i}", goal="Read only assigned inputs", files=[target],
                         read_files=["shared", *names], depends_on=[]))
    plan = parent / "plan.json"
    plan.write_text(json.dumps(dict(goal="Fixture", tasks=rows)), encoding="utf-8")
    args = SimpleNamespace(plan=plan, resume=False, timeout=60, codex="unused")
    live, peak, elapsed = [], [], []

    def stop(*args, **kwargs):
        end = time.perf_counter_ns()
        current, high = tracemalloc.get_traced_memory()
        elapsed.append((end - start) / 1e6)
        live.append(current)
        peak.append(high)
        raise Prepared

    with patch.object(develop, "PeerRPC", stop):
        for n in range(repeat):
            directory = parent / str(n)
            directory.mkdir()
            gc.collect()
            tracemalloc.start()
            try:
                start = time.perf_counter_ns()
                develop.run(args, root, directory, {})
                raise AssertionError("Missing transport boundary")
            except Prepared:
                pass
            finally:
                tracemalloc.stop()
    return dict(tasks=tasks, readonly_bytes=(1 + tasks * per_task) * size, samples=repeat,
                median_live_bytes=median(live), median_peak_bytes=median(peak), median_ms=round(median(elapsed), 3))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", type=int, default=5, choices=range(1, 32))
    args = parser.parse_args()
    for case in [(2, 1, 128), (10, 0, 1048576), (10, 2, 1048576)]:
        with tempfile.TemporaryDirectory() as tmp:
            print(json.dumps(measure(Path(tmp).resolve(), *case, args.repeat)))
