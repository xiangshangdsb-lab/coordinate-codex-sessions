"""Isolate cold connection / schema work on seeded boards, without DML or commits."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import statistics
import subprocess
import sys
from tempfile import TemporaryDirectory
import time


def sample(root, count, reuse):
    sys.path[:0] = [str(root / rel) for rel in ("scripts", "tests")]
    import board
    from measure_contention import DB, prepare

    prepare(128)
    with closing(board.connect(DB, "ro")) as db:
        size = db.execute("SELECT coalesce(sum(length(sql)),0) FROM sqlite_master WHERE type='trigger'").fetchone()[0]
    totals = [0] * 4
    clock = time.process_time_ns
    conn = None
    try:
        for i in range(count):
            start = clock()
            if conn is None:
                conn = board.connect(DB)
            opened = clock()
            board.begin_write(conn)
            acquired = clock()
            if conn.execute("SELECT 1 FROM project WHERE id=1").fetchone()[0] != 1:
                raise ValueError("Expected one project")
            queried = clock()
            conn.rollback()
            if not reuse or i == count - 1:
                conn.close()
                conn = None
            ended = clock()
            for idx, point in enumerate((opened - start, acquired - opened, queried - acquired, ended - queried)):
                totals[idx] += point
    finally:
        if conn is not None:
            conn.close()
    return dict(trigger_chars=size, mean_cpu_us=[round(t / count / 1000, 3) for t in totals])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--count", type=int, default=1000)
    parser.add_argument("--pairs", type=int, default=4)
    args = parser.parse_args()
    if not 1 <= args.count <= 10000 or not 1 <= args.pairs <= 20:
        parser.error("Expected 1-10000 connections per run and 1-20 pairs")
    runs = {}
    cases = [(name, root.resolve(), reuse) for name, root in (("base", args.baseline), ("candidate", args.root))
             for reuse in (False, True)]
    entry = ("import json,sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); "
             "from measure_schema_cost import sample; "
             "print(json.dumps(sample(Path(sys.argv[2]),int(sys.argv[3]),int(sys.argv[4]))))")
    for n in range(args.pairs):
        for name, root, reuse in cases[::1 if n % 2 == 0 else -1]:
            key = name + ("_reused" if reuse else "_cold")
            with TemporaryDirectory() as folder:
                env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR", "LANG") if k in os.environ}
                env.update(HOME=folder, USERPROFILE=folder, TEMP=folder, TMP=folder, TMPDIR=folder)
                data = subprocess.check_output(
                    [sys.executable, "-I", "-S", "-B", "-X", "utf8", "-X", "pycache_prefix=cold",
                     "-c", entry, Path(__file__).resolve().parent, root, str(args.count), str(int(reuse))],
                    cwd=folder, env=env, stdin=subprocess.DEVNULL, timeout=120)
            runs.setdefault(key, []).append(json.loads(data))
    print(json.dumps(dict(synthetic=True, sqlite=sqlite3.sqlite_version, count=args.count,
                          phases=["open", "begin", "first_select", "rollback_close"], runs=runs,
                          median_us={k: statistics.median(sum(v["mean_cpu_us"]) for v in vs)
                                     for k, vs in runs.items()})))


if __name__ == "__main__":
    main()
