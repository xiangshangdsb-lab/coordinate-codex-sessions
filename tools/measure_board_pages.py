"""Compare complete public traversals of the same synthetic board, in fresh processes.

Capture peak Python allocations in a separate traversal. Peak process RSS is
sampled before that pass. Consumers hash records incrementally in both modes.
The original status orders tasks by insertion, so normalize that section by
the task key before comparing with the paged view.
"""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import tracemalloc
from types import SimpleNamespace

from measure_contention import peak_rss
from measure_event_pages import build, io, require, verify


def read(board, path, view, paged, size):
    checksum = hashlib.sha256()
    counts = {}
    frames = 0

    def accept(section, items):
        for item in items:
            require("token" not in item, "Non-public data")
            checksum.update(json.dumps([section, item], sort_keys=True).encode("ascii") + b"\n")
        counts[section] = counts.get(section, 0) + len(items)

    if paged:
        options = dict(actor="b") if view == "inbox" else {}
        complete = False
        with closing(board.read_pages(path, view, limit=size, **options)) as pages:
            for frame in pages:
                frames += 1
                require(not complete and frames == frame["sequence"], "Broken sequence")
                accept(frame["section"], frame["items"])
                complete = not frame["more"]
        require(complete, "Incomplete traversal")
    elif view == "inbox":
        accept(view, board.get_inbox(path, "b")["messages"])
    else:
        state = board.run(SimpleNamespace(command="status", db=path))
        state["project"] = [state["project"]]
        state["tasks"].sort(key=lambda row: row["id"])
        for section, rows in state.items():
            accept(section, rows)
    return dict(rows=counts, sha256=checksum.hexdigest(), calls=frames or 1)


def run_child(root, db, view, mode, size):
    sys.path.insert(0, str(Path(root) / "scripts"))
    import board
    before = io()
    start = time.perf_counter()
    result = read(board, db, view, mode == "page", size)
    ms = (time.perf_counter() - start) * 1000
    after = io()
    rss = peak_rss()
    tracemalloc.start()
    again = read(board, db, view, mode == "page", size)
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    require(result == again, "Allocation pass differs")
    print(json.dumps(dict(result, elapsed_ms=round(ms, 3), peak_rss_bytes=rss, peak_python_bytes=peak,
                          linux_io={k: after[k] - before[k] for k in before.keys() & after.keys()})))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--rows", type=int, default=40000)
    parser.add_argument("--seed", type=int, default=601)
    parser.add_argument("--limit", type=int, default=128)
    parser.add_argument("--page-first", action="store_true")
    args = parser.parse_args()
    if not 128 <= args.rows <= 100000 or not 1 <= args.limit <= 256:
        parser.error("Use 128–100000 synthetic messages and a limit of 1–256")
    for root in (args.baseline, args.root):
        if not (root / "scripts" / "board.py").is_file():
            parser.error("Expected trusted source checkouts")
    sys.path.insert(0, str(args.baseline.resolve() / "scripts"))
    import board
    result = dict(synthetic=True, seed=args.seed, limit=args.limit, page_first=args.page_first)
    entry = ("import sys; sys.path.insert(0,sys.argv[1]); from measure_board_pages import run_child; "
             "run_child(*sys.argv[2:6],int(sys.argv[6]))")
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp).resolve() / "board.sqlite3"
        result["fixture"] = build(board, path, False, args)
        with closing(board.connect(path, "ro")) as db:
            verify(db, args)
        for view in ("snapshot", "inbox"):
            seen = result[view] = {}
            for mode in (("page", "full") if args.page_first else ("full", "page")):
                root = args.root if mode == "page" else args.baseline
                cmd = [sys.executable, "-I", "-S", "-B", "-X", "utf8", "-c", entry,
                       Path(__file__).resolve().parent, root.resolve(), path, view, mode, str(args.limit)]
                seen[mode] = json.loads(subprocess.check_output(cmd, cwd=tmp, stdin=subprocess.DEVNULL, timeout=180))
            require(all(seen["page"][k] == seen["full"][k] for k in ("rows", "sha256")), "Changed records")
        require(path.stat().st_size == result["fixture"]["db_bytes"], "Unexpected board size")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
