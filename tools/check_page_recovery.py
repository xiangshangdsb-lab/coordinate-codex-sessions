"""Exercise the actual ZIPs with synthetic data only, requiring Python 3.11+.

An old writer creates a board. A candidate CLI reads it in cold processes.
Interrupt a real backpressured reader and change its board from an old process.
Require complete restarts, exact public data, and a successful rollback write.
No private homes, installed host, external services or persistent test data.
"""
from contextlib import closing
from itertools import groupby
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Timer
from types import SimpleNamespace
from uuid import UUID


DB = Path("board.sqlite3")
PYTHON = [sys.executable, "-I", "-S", "-B", "-X", "utf8"]


def require(value, message):
    if not value:
        raise AssertionError(message)


def fixture(action):
    # Imported only inside the isolated old-version process.
    import board

    def call(*args):
        return board.run(board.parse(["--db", str(DB), *args]))

    if action == "rollback":
        with closing(board.connect(DB, "ro")) as db:
            lease = board.task(db, "z", include_token=True)
        call("submit", "--actor", "a", "--task", "z", "--token", lease["token"],
             "--result", "Restored", "--evidence", "Original proof")
        call("review", "--actor", "c", "--task", "z", "--verdict", "accept", "--note", "Checked")
        call("ack", "--actor", "b", "--message", "2")
        return

    call("init", "--lead", "a", "--goal", "原文", "--acceptance", "Retain everything")
    for i, actor in enumerate("cab", 1):
        call("join", "--actor", actor, "--thread", str(UUID(int=i)))
    for name in ("z", "b", "a"):
        call("add", "--actor", "a", "--id", name, "--question", name, "--deliverable", "answer",
             "--acceptance", "verify", "--resource", name, *(("--depends", "z") if name == "a" else ()))
    lease = call("claim", "--actor", "a", "--task", "z")
    # Several MiB of valid events exceed a pipe buffer. Keep each record below
    # the page budget. Never pass the lease to the shell or the parent process.
    for i in range(8):
        call("checkpoint", "--actor", "a", "--task", "z", "--token", lease["token"],
             "--note", str(i) + "x" * 370000)
    with closing(board.connect(DB)) as db, db:
        board.begin_write(db)
        for i in range(1320):
            board.tell(db, SimpleNamespace(actor="a", to="c" if i % 11 == 10 else "b",
                                           kind="evidence", body=f"{i} original\n🧪", reply_to=None,
                                           task="a" if i in (0, 1, 1318) else "z"))
    call("ack", "--actor", "b", "--message", "1")


def command(root, *args):
    return [*PYTHON, root / "scripts/board.py", "--db", DB, *args]


def invoke(options, args):
    result = subprocess.run(args, **options, timeout=45)
    require(result.returncode == 0 and not result.stderr, f"Isolated process failed ({result.returncode})")
    require(b'"token":' not in result.stdout, "Lease field leaked")
    return result.stdout


def verify(options, old, new):
    def original(*args):
        return json.loads(invoke(options, command(old, *args)))

    status = original("status")
    status["project"] = [status["project"]]
    status["tasks"].sort(key=lambda item: item["id"])
    inbox = original("inbox", "--actor", "b")["messages"]
    sections = dict(status, inbox=inbox)

    def compare(view, *flags, limit=64):
        data = invoke(options, command(new, "page", view, "--stream", "--limit", str(limit), *flags))
        frames = [json.loads(line) for line in data.splitlines()]
        reverse = "--reverse" in flags
        expected = list(status) if view == "snapshot" else [view]
        require([key for key, _ in groupby(frames, lambda p: p["section"])] == expected, "Wrong sections")
        for seq, page in enumerate(frames, 1):
            require(page["view"] == view and page["sequence"] == seq and
                    page["actor"] == ("b" if view == "inbox" else None) and
                    page["task"] == ("a" if "--task" in flags else None) and
                    page["unread"] is ("--unread" in flags) and
                    page["more"] is (seq < len(frames)) and page["reverse"] is reverse and
                    len(page["items"]) <= limit, "Invalid frame or completion")
        for section in expected:
            group = [p for p in frames if p["section"] == section]
            rows = sections[section]
            key = "alias" if section == "participants" else "id"
            cutoff = rows[-1][key]
            keys = [row[key] for row in rows]
            if reverse:
                keys.reverse()
            require(all(p["cutoff"] == cutoff for p in group) and group[-1]["through"] == keys[-1],
                    "Changed cutoff or incomplete range")
            endpoints = [p["through"] for p in group]
            require([p["after"] for p in group] == [None] + endpoints[:-1] and
                    endpoints == sorted(set(endpoints), reverse=reverse) and set(endpoints) <= set(keys),
                    "Broken key continuity")
            if "--task" in flags:
                rows = [row for row in rows if row["task_id"] == "a"]
                require(any(not p["items"] and p["more"] for p in group), "Sparse window not exercised")
            if "--unread" in flags:
                rows = [row for row in rows if row["ack_at"] is None]
            require([r for p in group for r in p["items"]] == (rows[::-1] if reverse else rows),
                    f"Original data or order changed in {section}")

    compare("snapshot")
    compare("tasks", "--reverse", limit=1)
    compare("events", limit=2)
    compare("events", "--task", "a", "--reverse")
    compare("inbox", "--actor", "b")
    compare("inbox", "--actor", "b", "--task", "a", "--unread", "--reverse")
    return status, inbox


def interrupt(options, old, new, *, write):
    args = command(new, "page", "events", "--stream", "--limit", "2")
    with subprocess.Popen(args, **options) as proc:
        timer = Timer(30, proc.kill)
        timer.start()
        try:
            # Four small pages precede the multi-MiB checkpoint records.
            for seq in range(1, 5):
                page = json.loads(proc.stdout.readline())
                require(page["sequence"] == seq and page["more"], "Expected a partial stream")
            require(proc.stdout.peek(1) and proc.poll() is None, "Expected an unfinished reader")
            if write:
                invoke(options, command(old, "tell", "--actor", "c", "--to", "b", "--task", "b",
                                        "--kind", "evidence", "--body", "Concurrent commit"))
                require(proc.poll() is None, "Reader did not remain blocked across independent commit")
                remaining, error = proc.stdout.read(), proc.stderr.read()
                proc.wait(timeout=15)
                detail = json.loads(error)
                require(proc.returncode == 1 and detail["error"] == "page_invalidated" and detail["discard"]
                        and all(json.loads(line)["more"] for line in remaining.splitlines()),
                        "Changed board must invalidate the prefix and withhold final completion")
            else:
                proc.kill()
                require(proc.wait(timeout=15) != 0, "Interrupted stream unexpectedly succeeded")
        finally:
            timer.cancel()
            if proc.poll() is None:
                proc.kill()


def main():
    from check_upgrade import EDITIONS, MAIN, isolated_environment, release

    entry = ("import runpy,sys; sys.path.insert(0,sys.argv[1]); "
             "runpy.run_path(sys.argv[2])['fixture'](sys.argv[3])")
    for name, previous, current in EDITIONS:
        with TemporaryDirectory(prefix="page-recovery-") as temp:
            root = Path(temp).resolve()
            old, _ = release(MAIN / "dist" / previous / (name + ".zip"), root / "old", False)
            new, _ = release(MAIN / "dist" / current / (name + ".zip"), root / "new", True)
            options = dict(cwd=root, env=isolated_environment(root), stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            loader = [*PYTHON, "-c", entry, old / "scripts", Path(__file__).resolve()]
            invoke(options, [*loader, "create"])
            before = (root / DB).read_bytes()
            initial = verify(options, old, new)
            interrupt(options, old, new, write=False)
            require(verify(options, old, new) == initial and (root / DB).read_bytes() == before,
                    "Restart after killed reader changed board")
            interrupt(options, old, new, write=True)
            changed = verify(options, old, new)
            require(changed[1][:-1] == initial[1] and changed[1][-1]["body"] == "Concurrent commit",
                    "Concurrent write changed message order")
            invoke(options, [*loader, "rollback"])
            final, inbox = verify(options, old, new)
            require(final["tasks"][-1]["reviewer"] == "c" and final["tasks"][-1]["state"] == "accepted"
                    and inbox[1]["ack_at"] is not None, "Rollback changes missing")
            with closing(sqlite3.connect((root / DB).as_uri() + "?mode=ro", uri=True)) as db:
                require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)] and
                        not db.execute("PRAGMA foreign_key_check").fetchall(), "Corrupt board")
            print(json.dumps(dict(edition=name, previous=previous, current=current, comparisons=24,
                                  forced_exits=1, invalidated=1, rollback=True, events=len(final["events"]),
                                  inbox=len(inbox), synthetic=True)), flush=True)


if __name__ == "__main__":
    main()
