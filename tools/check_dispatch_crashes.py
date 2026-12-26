"""Interrupt each observed board COMMIT in a fresh child and check cold recovery.

Run against a trusted source checkout from v1.6.16 / v2.2.26 or later. The
SQLite trace callback runs before each COMMIT statement, including read-only
transactions. This simulates process loss, not power loss or torn writes.
"""

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from unittest.mock import patch


CRASH = 73


def require(condition, message):
    if not condition:
        raise ValueError(message)


def check_boundary(database, thread, marker, turn=None, output=None):
    # An independent reader must see every receipt before the host advances,
    # even if several other starts or replies are already available locally.
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=1)) as conn:
        row = conn.execute(
            "SELECT d.state, d.sends, r.thread_id, r.turn_id, r.answer_sha256 "
            "FROM dispatches d JOIN dispatch_delivery r ON r.dispatch_id=d.id WHERE d.id=?",
            (int(marker.rsplit("-", 1)[-1]),),
        ).fetchone()
    digest = hashlib.sha256(output.encode("utf-8")).digest() if output is not None else None
    require(row == ("sent", 1, thread, turn, digest), f"Uncommitted or conflicting evidence for {marker}")


def probe(root, cut):
    """Executed only in an isolated process with a private working directory."""
    sys.path[:0] = [str(root / "tests"), str(root / "scripts")]
    from test_research_reliability import Host, review, route, work
    import auto
    import auto_run
    import board

    folder = Path.cwd().resolve()
    database = folder / "board.sqlite3"
    archive = folder / "synthetic-host.jsonl"
    connect = board.connect
    commits = 0

    def trace(statement):
        nonlocal commits
        if statement.strip().upper() == "COMMIT":
            commits += 1
            if commits == cut:
                os._exit(CRASH)

    def traced(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.set_trace_callback(trace)
        return conn

    def answer(data):
        ctx = data["context"]
        return review(ctx) if "submission" in ctx else work(ctx, findings=data["route"]["id"])

    def records():
        if not archive.exists():
            return []
        return [json.loads(line) for line in archive.read_text(encoding="utf-8").splitlines()]

    class Fixture(Host):
        team_members = True
        supports_dispatch_events = True
        dispatch_event = None

        def __init__(self):
            super().__init__(answer)
            for thread, marker, _, _, receipt in records():
                self.turns[thread, marker] = receipt

        def run_turns(self, prompts, **options):
            replies = {}
            markers = {}
            for thread, prompt in prompts.items():
                marker = markers[thread] = prompt.partition("\n")[0]
                self.dispatch_event(thread, "sending", None)
                check_boundary(database, thread, marker)
                require((thread, marker) not in self.turns, "Repeated dispatch")
                replies.update(super().run_turns({thread: prompt}, **options))
                data = self.prompts[-1]
                stage = "review" if "submission" in data["context"] else "work"
                receipt = self.turns[thread, marker]
                receipt["turn_id"] = "turn-" + marker.rsplit("-", 1)[-1]
                # Preserve the host's view independently of the SQLite transaction.
                with archive.open("a", encoding="utf-8") as out:
                    print(json.dumps([thread, marker, stage, data["route"]["id"], receipt]), file=out, flush=True)
                    os.fsync(out.fileno())
            for thread, marker in reversed(list(markers.items())):
                turn = self.turns[thread, marker]["turn_id"]
                for _ in range(2):
                    self.dispatch_event(thread, "started", turn)
                    check_boundary(database, thread, marker, turn)
            for thread, output in replies.items():
                marker = markers[thread]
                turn = self.turns[thread, marker]["turn_id"]
                for _ in range(2):
                    self.dispatch_event(thread, "verified", output)
                    check_boundary(database, thread, marker, turn, output)
            return replies

    plan = auto.normalize(dict(goal="Compare", acceptance="Verify", routes=[route("one"), route("two")]), folder)
    with patch.object(board, "connect", traced):
        result = auto_run.run(plan, folder, Fixture(), timeout_seconds=30, poll_interval=0)
    require(result["status"] == "completed", result["message"])
    require(len(result["routes"]) == 2 and all(
        row["owner"] != row["reviewer"] and row["result"] == row["id"] for row in result["routes"]
    ), "Missing evidence or independent review")
    actions = records()
    require(sorted((stage, task) for _, _, stage, task, _ in actions) == [
        ("review", "one"), ("review", "two"), ("work", "one"), ("work", "two"),
    ] and len({row[1] for row in actions}) == 4, "Missing or duplicate host action")
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as conn:
        require(conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "Board integrity check failed")
        require(not conn.execute("PRAGMA foreign_key_check").fetchall(), "Missing board references")
        require(conn.execute(
            "SELECT COUNT(*) FROM dispatches WHERE state='applied' AND sends=1"
        ).fetchone() == (4,), "Expected four settled dispatches")
    print(commits)


def invoke(root, folder, cut):
    env = {key: os.environ[key] for key in ("PATH", "LANG", "PATHEXT", "SYSTEMROOT", "WINDIR") if key in os.environ}
    env.update(HOME=str(folder), USERPROFILE=str(folder), TEMP=str(folder), TMPDIR=str(folder), TMP=str(folder),
               CODEX_HOME=str(folder / "codex"), DSH_HOME=str(folder / "dsh"))
    entry = ("import runpy, sys\nfrom pathlib import Path\n"
             "runpy.run_path(sys.argv[1])['probe'](Path(sys.argv[2]), int(sys.argv[3]))")
    child = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-X", "utf8", "-c", entry, Path(__file__).resolve(), root, str(cut)],
        stdin=subprocess.DEVNULL, cwd=folder, env=env, capture_output=True, timeout=45,
    )
    require(child.returncode == (CRASH if cut else 0),
            f"Case {folder.name} cut {cut} returned {child.returncode} {child.stderr[-1500:]!r}")
    return None if cut else int(child.stdout)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    root = parser.parse_args().root.resolve()
    if not (root / "scripts/auto_run.py").is_file() or not (root / "tests/test_research_reliability.py").is_file():
        parser.error("Expected a source checkout with research scripts and tests")
    with tempfile.TemporaryDirectory(prefix="dispatch-crash-") as scratch:
        directory = Path(scratch)
        count = invoke(root, directory, 0)
        require(count > 0, "No board commits observed")
        for cut in range(1, count + 1):
            folder = directory / str(cut)
            folder.mkdir()
            invoke(root, folder, cut)
            invoke(root, folder, 0)
            invoke(root, folder, 0)
    print(json.dumps(dict(synthetic=True, commit_statements=count, hard_exits=count,
                          successful_resumes=count, completed_replays=count, unique_actions_per_run=4)))


if __name__ == "__main__":
    main()
