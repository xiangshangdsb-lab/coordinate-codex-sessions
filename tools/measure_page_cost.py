"""Time checked traversals and real CLI JSONL output on the same frozen synthetic board.

Two trusted checkouts, each read in a fresh process. Keep wall, allocation and
instrumented passes separate. All output hashes must match, including framing.
"""
import argparse
from collections import Counter
from contextlib import closing
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from time import perf_counter_ns as clock
import tracemalloc
from unittest.mock import patch

from measure_board_pages import peak_rss, read
from measure_event_pages import build, require, verify


def profile(board, path, view, size):
    """Inclusive tagged operations, including wrapper cost. Do not add to wall samples."""
    counts, elapsed = Counter(), Counter()

    def timed(name, fn):
        def sample(*args, **kw):
            start = clock()
            try:
                return fn(*args, **kw)
            finally:
                elapsed[name] += clock() - start
                counts[name] += 1
        return sample

    class Rows:
        def __init__(self, cursor):
            self.cursor = cursor

        def __iter__(self):
            return self

        def __next__(self):
            return step(self.cursor)

        def fetchone(self):
            return fetchone(self.cursor)

    step = timed("step", next)
    fetchone = timed("fetchone", lambda cur: cur.fetchone())

    class Database:
        def __init__(self, conn):
            self.conn = conn

        def __enter__(self):
            self.conn.__enter__()
            return self

        def __exit__(self, *args):
            return release(self.conn, *args)

        def execute(self, sql, *args):
            category = "control" if sql.startswith(("PRAGMA", "BEGIN")) else "query"
            return Rows(timed(category, self.conn.execute)(sql, *args))

        def __getattr__(self, key):
            return getattr(self.conn, key)

    release = timed("end", lambda db, *args: db.__exit__(*args))
    open_db = timed("connect", board.connect)
    encode = json.JSONEncoder.encode

    def measured(encoder, obj):
        category = "encode_items" if not encoder.allow_nan else "encode_other"
        return timed(category, encode)(encoder, obj)

    count = 0
    options = {"actor": "b"} if view == "inbox" else {}
    with (patch.object(board, "connect", lambda *a: Database(open_db(*a))),
          patch.object(board, "_identity", timed("identity", board._identity)),
          patch.object(json.JSONDecoder, "__init__", timed("decoder_init", json.JSONDecoder.__init__)),
          patch.object(json.JSONDecoder, "decode", timed("decode", json.JSONDecoder.decode)),
          patch.object(json.JSONEncoder, "encode", measured)):
        start = clock()
        for frame in board.read_pages(path, view, limit=size, **options):
            count += len(frame["items"])
        total = clock() - start
    return dict(rows=count, instrumented_ms=round(total/1e6, 3), counts=counts,
                ms={k: round(v/1e6, 3) for k, v in elapsed.items()})


def reader_rss():
    # Linux ru_maxrss can include the benchmark parent's pre-exec buffers.
    # VmHWM is scoped to this process image. Missing measurements stay null.
    if sys.platform.startswith("linux"):
        try:
            with open("/proc/self/status") as status:
                for line in status:
                    if line.startswith("VmHWM:"):
                        _, value, unit = line.split()
                        return int(value) * 1024 if unit == "kB" else None
        except (OSError, ValueError):
            return None
        return None
    return peak_rss()


def child(root, path, view, mode, size, instrument):
    sys.path.insert(0, str(Path(root) / "scripts"))
    import board
    size = int(size)
    start = clock()
    result = read(board, path, view, mode == "page", size)
    result["wall_ms"] = round((clock() - start) / 1e6, 3)
    result["rss"] = reader_rss()
    if instrument:
        tracemalloc.start()
        check = read(board, path, view, mode == "page", size)
        result["python_peak"] = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        require(check["sha256"] == result["sha256"], "Allocation pass differs")
        if mode == "page":
            result["profile"] = profile(board, path, view, size)
            require(result["profile"]["rows"] == sum(result["rows"].values()), "Profile rows differ")
    print(json.dumps(result))


def compare(args, folder, path):
    # -B alone still loads bytecode cached in one of the checkouts.
    python = [sys.executable, "-I", "-S", "-B", "-X", "utf8", "-X", f"pycache_prefix={folder}/cold"]
    entry = ("import sys;sys.path.insert(0,sys.argv[1]);from measure_page_cost import child;"
             "child(*sys.argv[2:])")
    cwd = dict(cwd=folder, stdin=subprocess.DEVNULL, timeout=180)
    modes = [("full", args.baseline), ("old", args.baseline), ("new", args.root)]
    results = []
    for i in range(args.pairs):
        for view in ("snapshot", "inbox"):
            line = {"pair": i+1, "view": view}
            order = modes if (i + (view == "inbox")) % 2 == 0 else modes[::-1]
            for label, root in order:
                mode = "full" if label == "full" else "page"
                cmd = [*python, "-c", entry, Path(__file__).resolve().parent, root, path, view, mode,
                       str(args.limit), "trace" if i == 0 else ""]
                row = line[label] = json.loads(subprocess.check_output(cmd, **cwd))
                if mode == "page":
                    options = ["--actor", "b"] if view == "inbox" else []
                    cmd = [*python, root / "scripts/board.py", "--db", path, "page", view,
                           "--limit", str(args.limit), "--stream", *options]
                    start = clock()
                    data = subprocess.check_output(cmd, **cwd)
                    row["cli_ms"] = round((clock() - start) / 1e6, 3)
                    row["bytes"] = len(data)
                    row["wire_sha256"] = hashlib.sha256(data).hexdigest()
                    require(data.endswith(b"\n") and data.count(b"\n") == row["calls"], "Short output")
                    require(not json.loads(data.rstrip().rsplit(b"\n", 1)[-1])["more"], "Missing final page")
                    del data
            for key in ("sha256", "rows"):
                require(line["full"][key] == line["old"][key] == line["new"][key], "Public data changed")
            require(line["old"]["wire_sha256"] == line["new"]["wire_sha256"], "JSONL changed")
            results.append(line)
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--pairs", type=int, default=4)
    parser.add_argument("--rows", type=int, default=40000)
    parser.add_argument("--seed", type=int, default=601)
    parser.add_argument("--limit", type=int, default=128)
    args = parser.parse_args()
    if not (128 <= args.rows <= 100000 and 1 <= args.limit <= 256 and 1 <= args.pairs <= 12):
        parser.error("Use 128–100000 rows, 1–256 records per page and 1–12 pairs")
    args.baseline, args.root = args.baseline.resolve(), args.root.resolve()
    sys.path.insert(0, str(args.baseline / "scripts"))
    import board
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp).resolve() / "board.sqlite3"
        fixture = build(board, path, False, args)
        with closing(board.connect(path, "ro")) as db:
            verify(db, args)
        digest = hashlib.sha256(path.read_bytes()).digest()
        result = compare(args, tmp, path)
        require(hashlib.sha256(path.read_bytes()).digest() == digest, "Board changed")
        print(json.dumps(dict(synthetic=True, seed=args.seed, limit=args.limit, fixture=fixture, runs=result)))


if __name__ == "__main__":
    main()
