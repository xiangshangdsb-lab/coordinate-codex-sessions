"""Single-writer cost of the synthetic tell path, without concurrent dispatch.

Create a fresh 128-route fixture in another process. Preloaded tools/count_sync.c
therefore sees only measured writes. Four sender identities rotate in one process.
Existing history is generated separately in blocks, like measure_event_pages.py.
Each measured message uses its own real command, transaction and evidence event.
Linux write_bytes and successful pwrite64 counts are distinct accounting layers.
"""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace

from measure_contention import DB, address, io_counts, prepare
from verify_matrix import unique_keys


def message(i, seed):
    writer, index = i % 4, i // 4
    actor, to, task = address(writer, index, 128, seed, True)
    return SimpleNamespace(actor=actor, to=to, task=task, body=f"writer{writer}/{index}",
                           kind="evidence", reply_to=None)


def verify_pair(expected, key, row, event):
    detail = (json.loads(event[2], object_pairs_hook=unique_keys)
              if event is not None and isinstance(event[2], str) else None)
    if (row is None or event is None or not isinstance(detail, dict) or
            type(detail.get("message_id")) is not int or type(row[0]) is not int or
            tuple(row) != (key, expected.actor, expected.to, expected.task, expected.body) or
            tuple(event[:2]) != (expected.actor, expected.task) or
            detail != dict(recipient=expected.to, message_id=key)):
        raise ValueError(f"Missing or misattributed message pair {key}")


def fixture(history, seed):
    import board
    prepare(128)
    with closing(board.connect(DB)) as db:
        for start in range(0, history, 128):
            with db:
                board.begin_write(db)
                for i in range(start, min(history, start + 128)):
                    board.tell(db, message(i, seed))


def measure(path, args):
    import board

    def checked_tell(db, cmd):
        # Synchronous is per connection. Check the writer inside its transaction.
        if (db.execute("PRAGMA synchronous").fetchone()[0] != 2 or
                db.execute("PRAGMA journal_mode").fetchone()[0] != "delete"):
            raise ValueError("Unexpected writer settings")
        return board.tell(db, cmd)

    initial = path.stat().st_size
    before = io_counts()
    started = time.perf_counter_ns()
    total = 0
    for i in range(args.history, args.history + args.count):
        cmd = message(i, args.seed)
        cmd.db, cmd.command, cmd.action = path, "tell", checked_tell
        total += len(cmd.body.encode("utf-8"))
        board.run(cmd)
    elapsed = time.perf_counter_ns() - started
    after = io_counts()

    with closing(board.connect(path, "ro")) as db:
        if (db.execute("PRAGMA synchronous").fetchone()[0] != 2 or
                db.execute("PRAGMA journal_mode").fetchone()[0] != "delete" or
                db.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or
                db.execute("PRAGMA foreign_key_check").fetchone() is not None):
            raise ValueError("Unexpected settings or damaged database")
        page = db.execute("PRAGMA page_size").fetchone()[0]
        messages = db.execute("SELECT id,sender,recipient,task_id,body FROM messages ORDER BY id")
        events = db.execute("SELECT actor,task_id,detail FROM events WHERE kind='tell' ORDER BY id")
        for i in range(args.history + args.count):
            verify_pair(message(i, args.seed), i + 1, messages.fetchone(), events.fetchone())
        if messages.fetchone() is not None or events.fetchone() is not None:
            raise ValueError("Extra message or event")
    return dict(synthetic=True, seed=args.seed, history=args.history, count=args.count, body_bytes=total,
                page_size=page, sqlite=sqlite3.sqlite_version, journal_mode="delete", synchronous=2,
                initial_bytes=initial, db_growth=path.stat().st_size - initial, elapsed_ms=round(elapsed / 1e6, 3),
                linux_io={k: after[k] - before[k] for k in before.keys() & after.keys()} or None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--seed", type=int, default=601)
    parser.add_argument("--history", type=int, default=0)
    parser.add_argument("--count", type=int, default=2048)
    args = parser.parse_args()
    if not 0 <= args.history <= 150000 or not 1 <= args.count <= 8192:
        parser.error("Use 0–150000 historical and 1–8192 measured messages")
    root = args.root.resolve()
    sys.path.insert(0, str(root / "scripts"))
    entry = ("import sys; sys.path[:0] = sys.argv[1:4]; from measure_message_io import fixture; "
             "fixture(int(sys.argv[4]), int(sys.argv[5]))")
    with tempfile.TemporaryDirectory(prefix="message-cost-") as tmp:
        env = {k: os.environ[k] for k in ("PATH", "LANG", "SYSTEMROOT", "WINDIR") if k in os.environ}
        env.update(HOME=tmp, USERPROFILE=tmp, TEMP=tmp, TMPDIR=tmp, TMP=tmp, CODEX_HOME=tmp, DSH_HOME=tmp)
        subprocess.run([sys.executable, "-I", "-S", "-B", "-X", "utf8", "-c", entry, Path(__file__).resolve().parent,
                        root / "scripts", root / "tests", str(args.history), str(args.seed)],
                       env=env, cwd=tmp, check=True, timeout=180, stdin=subprocess.DEVNULL)
        print(json.dumps(measure(Path(tmp).resolve() / DB, args), sort_keys=True))


if __name__ == "__main__":
    main()
