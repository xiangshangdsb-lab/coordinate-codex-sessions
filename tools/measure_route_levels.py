"""Measure normalization in a trusted, extracted Codex Team release. No model calls."""
import argparse
import gc
from pathlib import Path
import statistics
import sys
import time


def measure(normalize, count):
    names = [f"r{i}" for i in range(count)]
    routes = [dict(id=k, question=k, deliverable="Evidence", acceptance="Check evidence",
                   depends=[names[i - 1]] if i else [])
              for i, k in reversed(list(enumerate(names)))]
    raw = dict(goal="Check", acceptance="Verify", routes=routes)
    samples = []
    for _ in range(5):
        gc.collect()
        start = time.perf_counter()
        result = normalize(raw, Path.cwd())
        samples.append(time.perf_counter() - start)
        if [r["id"] for r in result["routes"]] != names:
            raise ValueError("Unexpected route order")
        del result
    return statistics.median(samples) * 1000


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("release", type=Path, help="Trusted extracted folder containing scripts/auto.py")
    parser.add_argument("counts", nargs="+", type=int)
    args = parser.parse_args()
    if any(n < 1 for n in args.counts):
        parser.error("Use positive route counts")
    scripts = (args.release / "scripts").resolve(strict=True)
    if not (scripts / "auto.py").is_file():
        parser.error("Expected scripts/auto.py")
    sys.path.insert(0, str(scripts))
    import auto
    if Path(auto.__file__).resolve() != scripts / "auto.py":
        raise RuntimeError("Unexpected auto module")
    for n in args.counts:
        print(f"{n}: {measure(auto.normalize, n):.3f} ms", flush=True)


if __name__ == "__main__":
    main()
