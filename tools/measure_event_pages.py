"""Read-only keyset and task-index experiment on two throwaway synthetic boards.

Both fixtures retain every event and message. One adds two indexes *only*
in its own temporary DB. Batches of 128 board.tell calls speed data generation,
not production dispatch. Reads use one snapshot per traversal. The timed pass
includes parsing and hashing, and a separate pass measures SQLite VM steps and
tracemalloc peak Python bytes (not process RSS or SQLite native allocations).
Linux /proc counters are process I/O accounting, not device bytes.
"""

import argparse
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import random
import sqlite3
import sys
import tempfile
import time
import tracemalloc
from types import SimpleNamespace
from unittest.mock import patch


def require(condition, message):
    if not condition:
        raise ValueError(message)


def io():
    try:
        fields = dict(s.split(": ") for s in Path("/proc/self/io").read_text().splitlines())
        return {k: int(fields[k]) for k in ("write_bytes", "read_bytes")}
    except (OSError, KeyError):
        return {}


def generate(seed, rows):
    rng = random.Random(seed)
    for i in range(rows):
        # Cover every task in the prefix. Subsequent traffic targets t0 75% of the time.
        n = i if i < 128 else 0 if rng.randrange(4) else rng.randrange(1, 128)
        to = "c" if i >= 128 and rng.randrange(4) == 0 else "b"
        yield SimpleNamespace(actor="a", to=to, task=f"t{n}", reply_to=None, kind="evidence",
                              body=f"{i} t{n} original 证据\n" + "x" * 128)


def build(board, path, indexed, args):
    before = io()
    start = time.perf_counter_ns()
    clock = SimpleNamespace(time=lambda: 12345.5, monotonic=time.monotonic, sleep=time.sleep)
    with closing(board.connect(path, "rwc")) as db, patch.object(board, "time", clock):
        require(db.execute("PRAGMA synchronous").fetchone()[0] == 2 and
                db.execute("PRAGMA journal_mode").fetchone()[0] == "delete", "Expected FULL / DELETE")
        with db:
            board.begin_write(db, board.SCHEMA)
            board.init(db, SimpleNamespace(lead="a", goal="Compare", acceptance="Verify"))
            for actor in "abc":
                board.join(db, SimpleNamespace(actor=actor, thread="thread-" + actor))
            for i in range(128):
                board.add(db, SimpleNamespace(actor="a", id=f"t{i}", assignee=None, depends=[], resource=[],
                                              question="Check", deliverable="Evidence", acceptance="Review"))
            if indexed:
                db.execute("CREATE INDEX event_task ON events(task_id,id)")
                db.execute("CREATE INDEX inbox_task ON messages(recipient,task_id,id)")
        initial = path.stat().st_size
        data = generate(args.seed, args.rows)
        for first in range(0, args.rows, 128):
            with db:
                board.begin_write(db)
                for _ in range(min(128, args.rows - first)):
                    board.tell(db, next(data))
    ms = (time.perf_counter_ns() - start) / 1e6
    after = io()
    return dict(build_ms=round(ms, 3), initial_bytes=initial, db_bytes=path.stat().st_size,
                build_io={k: after[k] - before[k] for k in before.keys() & after.keys()})


def verify(db, args):
    require(db.execute("PRAGMA integrity_check").fetchone()[0] == "ok" and
            not db.execute("PRAGMA foreign_key_check").fetchall(), "Database integrity failure")
    messages = db.execute("SELECT id,sender,recipient,task_id,body FROM messages ORDER BY id")
    events = db.execute("SELECT actor,task_id,detail FROM events WHERE kind='tell' ORDER BY id")
    for i, expected in enumerate(generate(args.seed, args.rows), 1):
        msg = next(messages)
        event = next(events)
        require(tuple(msg) == (i, "a", expected.to, expected.task, expected.body)
                and tuple(event[:2]) == ("a", expected.task)
                and json.loads(event[2]) == {"message_id": i, "recipient": expected.to}, "Misassigned record")
    require(not messages.fetchone() and not events.fetchone(), "Unexpected extra records")


def read(db, table, task, size, instrument):
    filters = {"recipient": "b"} if table == "messages" else {}
    if task:
        filters["task_id"] = task
    clauses = [name + "=?" for name in filters]
    if size:
        clauses.append("id>?")
    sql = f"SELECT * FROM {table}" + (" WHERE " + " AND ".join(clauses) if clauses else "")
    sql += " ORDER BY id" + (" LIMIT ?" if size else "")
    digest = sha256()
    last = total = queries = largest = steps = 0

    def count():
        nonlocal steps
        steps += 1
        return 0

    with db:
        db.execute("BEGIN")
        if instrument:
            db.set_progress_handler(count, 1)
            tracemalloc.start()
        start = time.perf_counter_ns()
        try:
            while True:
                params = (*filters.values(), last, size) if size else tuple(filters.values())
                page = [dict(row) for row in db.execute(sql, params)]
                queries += 1
                largest = max(largest, len(page))
                for row in page:
                    require(row["id"] > last and all(row[k] == v for k, v in filters.items()), "Order or scope")
                    last = row["id"]
                    if table == "events":
                        row["detail"] = json.loads(row["detail"])
                    digest.update(repr(row).encode("utf-8"))
                    digest.update(b"\n")
                total += len(page)
                if not size or len(page) < size:
                    break
                del page
        finally:
            elapsed = time.perf_counter_ns() - start
            if instrument:
                peak = tracemalloc.get_traced_memory()[1]
                tracemalloc.stop()
                db.set_progress_handler(None, 0)
    metrics = dict(ms=round(elapsed / 1e6, 3))
    if instrument:
        plan = [row[3] for row in db.execute("EXPLAIN QUERY PLAN " + sql, params)]
        metrics = dict(vm_steps=steps, peak_python_bytes=peak, plan=plan)
    return (total, digest.hexdigest(), queries, largest), metrics


def experiment(board, path, args, indexed, expected):
    stats = build(board, path, indexed, args)
    modes = [("all", None), ("paged", args.page_size)]
    if args.indexed_first:
        modes.reverse()
    with closing(board.connect(path, "ro")) as db:
        verify(db, args)
        stats.update(messages=args.rows, tell_events=args.rows, reads={})
        for table, label in (("events", "events"), ("messages", "inbox")):
            for task, suffix in ((None, ""), ("t0", "_hot"), ("t1", "_cold")):
                key = label + suffix
                result = stats["reads"][key] = {}
                for mode, size in modes:
                    values, timing = read(db, table, task, size, False)
                    repeated, cost = read(db, table, task, size, True)
                    require(values == repeated and expected.setdefault(key, values[:2]) == values[:2],
                            f"Inconsistent {key} order, rows or digest")
                    total, digest, queries, largest = values
                    result[mode] = dict(rows=total, digest=digest, queries=queries,
                                        largest_batch=largest, **timing, **cost)
    require(path.stat().st_size == stats["db_bytes"], "Read changed board size")
    return stats


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--rows", type=int, default=40000)
    parser.add_argument("--seed", type=int, default=20261227)
    parser.add_argument("--page-size", type=int, default=256)
    parser.add_argument("--indexed-first", action="store_true", help="Reverse both build and traversal order")
    args = parser.parse_args()
    scripts = args.root.resolve() / "scripts"
    if not (scripts / "board.py").is_file() or not 128 <= args.rows <= 100000 or not 1 <= args.page_size <= 8192:
        parser.error("Use a trusted source root, 128–100000 messages and a 1–8192 page size")
    sys.path.insert(0, str(scripts))
    import board

    report = dict(synthetic=True, sqlite=sqlite3.sqlite_version, seed=args.seed, page_size=args.page_size,
                  indexed_first=args.indexed_first)
    expected = {}
    with tempfile.TemporaryDirectory(prefix="board-pages-") as tmp:
        for indexed in (args.indexed_first, not args.indexed_first):
            key = "indexed" if indexed else "plain"
            report[key] = experiment(board, Path(tmp) / (key + ".sqlite3"), args, indexed, expected)
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main()
