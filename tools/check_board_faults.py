"""Inject real SQLite pressure and process loss into a synthetic board.

Use a trusted source checkout. The optional --resume-root accepts another
version of the same project. A deliberately ambiguous send stays pending.
Uses local temporary files only. No real model, device or disk exhaustion.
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
from types import SimpleNamespace
from unittest.mock import patch


EXIT = 71
STAGES = ("intent", "started", "verified", "buffered", "applied")
DB = Path("board.sqlite3")
CONNECT = sqlite3.connect


def require(value, message):
    if not value:
        raise AssertionError(message)


def snapshot(db):
    row = db.execute(
        "SELECT d.state, d.sends, r.thread_id, r.turn_id, r.answer_sha256 "
        "FROM dispatches d LEFT JOIN dispatch_delivery r ON d.id=r.dispatch_id WHERE d.id=1"
    ).fetchone()
    if not row:
        return None
    state, sends, thread, turn, digest = row
    if state == "ready":
        require(sends == 0 and thread is None and turn is None and digest is None, "Intent leaked")
        return state
    require(sends == 1 and thread, "Missing or repeated delivery")
    if state in ("applied", "buffered"):
        require(turn and digest and len(digest) == 32, "Missing delivery receipt")
        return state
    require(state == "sent", "Unexpected initial dispatch")
    if digest is not None:
        require(turn and len(digest) == 32, "Missing verified turn")
        return "verified"
    return "started" if turn else "intent"


def check_mode(db):
    require(db.execute("PRAGMA synchronous").fetchone()[0] == 2, "Expected FULL")
    require(db.execute("PRAGMA journal_mode").fetchone()[0] == "delete", "Expected DELETE")


def shared(reader):
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM events").fetchall()


def fill(db):
    # Limit only the writer's SQLite page count and force an overflow allocation.
    pages = db.execute("PRAGMA page_count").fetchone()[0]
    require(db.execute(f"PRAGMA max_page_count={pages}").fetchone()[0] == pages, "Page limit failed")
    db.execute("INSERT INTO events(at,kind,detail) VALUES(0,'pressure',zeroblob(262144))")
    raise AssertionError("SQLITE_FULL not reached")


def manual(api, fault):
    import board
    import auto_run

    def call(action, **kwargs):
        return board.run(SimpleNamespace(command=action.__name__, db=DB, action=action, **kwargs))

    call(board.init, goal="Goal", acceptance="Check", lead="a")
    for name in "ab":
        call(board.join, actor=name, thread=name)
    calls = []
    trace = []

    class Writer(sqlite3.Connection):
        def __exit__(self, *args):
            outcome = super().__exit__(*args)
            if fault == "lost_ack" and self.total_changes:
                raise TimeoutError("Synthetic missing COMMIT response")
            return outcome

    def instrument(*args, **kwargs):
        db = CONNECT(*args, factory=Writer, **kwargs)
        db.execute("PRAGMA busy_timeout=45")
        db.set_trace_callback(lambda sql: trace.append(sql.split()[0].upper()))
        return db

    def send(db, args):
        calls.append(True)
        check_mode(db)
        require(db.execute("PRAGMA busy_timeout").fetchone()[0] == 45, "Busy budget changed")
        result = board.tell(db, args)
        if fault == "full":
            fill(db)
        return result

    args = SimpleNamespace(command="tell", db=DB, action=send, actor="a", to="b",
                           kind="evidence", task=None, body="once", reply_to=None)
    with closing(CONNECT(DB)) as lock, patch.object(sqlite3, "connect", instrument):
        if fault == "read_busy":
            lock.execute("BEGIN EXCLUSIVE")
        elif fault == "begin_busy":
            lock.execute("BEGIN IMMEDIATE")
        elif fault == "commit_busy":
            shared(lock)
        try:
            if fault == "read_busy":
                if api == "board":
                    call(board.status)
                else:
                    with auto_run.transaction(DB, write=False) as db:
                        board.status(db, None)
            elif api == "board":
                board.run(args)
            else:
                with auto_run.transaction(DB) as db:
                    send(db, args)
        except sqlite3.OperationalError as exc:
            code = sqlite3.SQLITE_FULL if fault == "full" else sqlite3.SQLITE_BUSY
            require(fault != "lost_ack" and exc.sqlite_errorcode == code, str(exc))
        except TimeoutError:
            require(fault == "lost_ack", "Unexpected timeout")
        else:
            raise AssertionError("Expected a failed call")
    if fault == "read_busy":
        require(trace.count("BEGIN") <= 1, "Read transaction restarted")
        require(call(board.status)["project"]["state"] == "active", "Read failed after unlock")
    require(len(calls) == int(fault not in ("begin_busy", "read_busy")), "Action replayed or skipped")
    require(trace.count("COMMIT") == int(fault in ("commit_busy", "lost_ack")), "Unexpected commit retry")
    expected = int(fault == "lost_ack")
    require(len(board.get_inbox(DB, "b")["messages"]) == expected, "Incorrect message count")
    with closing(CONNECT(DB)) as db:
        require(db.execute("SELECT count(*) FROM events WHERE kind='tell'").fetchone()[0] == expected,
                "Incorrect event count")


def spill():
    """Force dirty pages onto disk before losing the uncommitted writer."""
    import board

    board.run(SimpleNamespace(db=DB, command="init", action=board.init, goal="Original", acceptance="Test", lead="a"))
    with closing(CONNECT(DB)) as db:
        check_mode(db)
        before = DB.stat().st_size
        db.execute("PRAGMA cache_size=4")
        db.execute("UPDATE project SET goal='Uncommitted'")
        db.execute("INSERT INTO events(at,kind,detail) VALUES(0,'spill',zeroblob(1048576))")
        require(DB.stat().st_size > before and Path(str(DB) + "-journal").is_file(), "No journal spill")
        os._exit(EXIT)


def recover_spill():
    import auto_run
    import board

    # A hot rollback journal can require write access. A read must never
    # silently gain permission to recover it.
    try:
        with auto_run.transaction(DB, write=False) as db:
            require(board.project(db)["goal"] == "Original", "Dirty read")
    except sqlite3.OperationalError as exc:
        require(exc.sqlite_errorcode == sqlite3.SQLITE_READONLY_ROLLBACK, str(exc))
    require(Path(str(DB) + "-journal").is_file(), "Reader removed rollback evidence")
    with auto_run.transaction(DB) as db:
        require(board.project(db)["goal"] == "Original", "Uncommitted write survived")
        require(not db.execute("SELECT 1 FROM events WHERE kind='spill'").fetchone(), "Uncommitted event survived")
        require(db.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "Failed disk recovery")


def dispatch(root, phase, fault):
    from check_dispatch_crashes import probe

    class Cut(sqlite3.Connection):
        def __exit__(self, *args):
            if (args[0] or not self.total_changes or
                    not self.execute("SELECT 1 FROM sqlite_master WHERE name='dispatches'").fetchone()
                    or snapshot(self) != phase):
                return super().__exit__(*args)
            check_mode(self)
            if fault == "before":
                os._exit(EXIT)
            if fault == "after":
                super().__exit__(*args)
                os._exit(EXIT)
            # Exit only after the specified SQLite error has actually occurred.
            with closing(CONNECT(DB)) as lock:
                try:
                    if fault == "full":
                        fill(self)
                    shared(lock)
                    super().__exit__(*args)
                except sqlite3.OperationalError as exc:
                    expected = sqlite3.SQLITE_FULL if fault == "full" else sqlite3.SQLITE_BUSY
                    require(exc.sqlite_errorcode == expected and not self.in_transaction, str(exc))
                    os._exit(EXIT)
            raise AssertionError("Unexpected successful COMMIT")

    def instrument(*args, **kwargs):
        db = CONNECT(*args, factory=Cut, **kwargs)
        db.execute("PRAGMA busy_timeout=45")
        return db

    with patch.object(sqlite3, "connect", instrument):
        probe(root, 0)
    raise AssertionError("Did not reach selected phase")


def restart(root, expected):
    import auto
    import auto_run
    from test_research_reliability import route, Host
    from check_dispatch_crashes import probe

    with closing(CONNECT(DB)) as db:
        if expected != "finished":
            require(snapshot(db) == expected, "Unexpected persisted transition")
        require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "Integrity failed")
        require(not db.execute("PRAGMA foreign_key_check").fetchall(), "Foreign keys failed")
        check_mode(db)
    if expected != "intent":
        probe(root, 0)
        return

    class Silent(Host):
        team_members = True
        supports_dispatch_events = True
        dispatch_event = None
        attempts = 0

        def run_turns(self, prompts, **options):
            self.attempts += 1
            raise AssertionError("Cannot resend uncertain work")

    folder = Path.cwd().resolve()
    plan = auto.normalize(dict(goal="Compare", acceptance="Verify", routes=[route("one"), route("two")]), folder)
    host = Silent(None)
    result = auto_run.run(plan, folder, host, timeout_seconds=10, poll_interval=0)
    pending = result.get("pending_deliveries", [])
    require(result["status"] == "transport_error" and host.attempts == 0 and pending
            and pending[0]["state"] == "unknown", "Expected ambiguous delivery")
    with closing(CONNECT(DB)) as db:
        require(snapshot(db) == expected, "Lost unconfirmed send")


def child(root, operation, first, second):
    sys.path[:0] = [str(root / name) for name in ("scripts", "tests", "tools")]
    if operation == "spill":
        spill()
    elif operation == "recover_spill":
        recover_spill()
    elif operation == "manual":
        manual(first, second)
    elif operation == "cut":
        dispatch(root, first, second)
    else:
        restart(root, first)


def run(folder, root, operation, first="", second=""):
    env = {k: os.environ[k] for k in ("PATH", "LANG", "PATHEXT", "SYSTEMROOT", "WINDIR") if k in os.environ}
    env.update(HOME=str(folder), USERPROFILE=str(folder), TEMP=str(folder), TMPDIR=str(folder), TMP=str(folder),
               CODEX_HOME=str(folder / "codex"), DSH_HOME=str(folder / "dsh"))
    entry = ("import runpy, sys\nfrom pathlib import Path\n"
             "runpy.run_path(sys.argv[1])['child'](Path(sys.argv[2]), *sys.argv[3:])")
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-X", "utf8", "-c", entry, Path(__file__).resolve(),
         root, operation, first, second], stdin=subprocess.DEVNULL, cwd=folder, env=env, capture_output=True, timeout=45)
    require(result.returncode == (EXIT if operation in ("cut", "spill") else 0),
            f"{folder.name} {operation} {first}: {result.stderr[-1500:]!r}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--resume-root", type=Path)
    args = parser.parse_args()
    root = args.root.resolve()
    other = (args.resume_root or root).resolve()
    for checkout in {root, other}:
        if not (checkout / "tools/check_dispatch_crashes.py").is_file():
            parser.error("Expected a complete trusted checkout with the dispatch crash probe")
    counts = dict(manual=0, cuts=0, resumed=0, ambiguous=0)
    with tempfile.TemporaryDirectory(prefix="board-fault-") as tmp:
        folder = Path(tmp) / "spill"
        folder.mkdir()
        run(folder, root, "spill")
        run(folder, other, "recover_spill")
        counts["hot_journal"] = 1
        for api in ("board", "transaction"):
            for fault in ("begin_busy", "read_busy", "commit_busy", "full", "lost_ack"):
                folder = Path(tmp) / f"{api}-{fault}"
                folder.mkdir()
                run(folder, root, "manual", api, fault)
                counts["manual"] += 1
        for i, phase in enumerate(STAGES):
            for fault in ("before", "after", "commit_busy", "full"):
                folder = Path(tmp) / f"{phase}-{fault}"
                folder.mkdir()
                run(folder, root, "cut", phase, fault)
                counts["cuts"] += 1
                expected = phase if fault == "after" else ("ready", *STAGES)[i]
                run(folder, other, "restart", expected)
                run(folder, root, "restart", "intent" if expected == "intent" else "finished")
                counts["ambiguous" if expected == "intent" else "resumed"] += 1
    print(json.dumps(dict(synthetic=True, cross_version=root != other, **counts)))


if __name__ == "__main__":
    main()
