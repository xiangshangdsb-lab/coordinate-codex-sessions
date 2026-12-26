"""Count the local cost of durable turn observations with offline host fixtures.

Use the same script with --root pointing at either checkout. Real SQLite trace
callbacks count statements, and its row factory counts observation bindings
loaded by setup. Time is simulated to exercise 25 polls without waiting. This
does not measure physical disk reads, process RSS, model tokens or online time.
"""

import argparse
from collections import Counter
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
from unittest.mock import patch


def measure(plan, path, host, *, timeout=120):
    import auto_run
    import board

    counters = Counter()
    connect = board.connect

    def trace(statement):
        text = statement.lstrip().upper()
        observed = "OBSERVED_TURNS" in text
        if text.startswith(("SELECT", "WITH")):
            counters["select_statements"] += 1
            counters["observation_selects"] += observed
        if text.startswith(("INSERT", "UPDATE", "DELETE")):
            counters["write_statements"] += 1
            counters["observation_inserts"] += observed and text.startswith("INSERT")
        if text.startswith("BEGIN"):
            counters["transactions"] += 1
        if observed and text.startswith("CREATE TABLE"):
            counters["observation_create_checks"] += 1

    def rows(cursor, values):
        if tuple(column[0] for column in cursor.description) == ("dispatch_id", "thread_id"):
            counters["observation_rows_loaded"] += 1
        return sqlite3.Row(cursor, values)

    def traced(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.set_trace_callback(trace)
        conn.row_factory = rows
        return conn

    before = len(host.prompts)
    with patch.object(board, "connect", traced):
        result = auto_run.run(plan, path, host, timeout_seconds=timeout)
    db = path / "board.sqlite3"
    with closing(board.connect(db, "ro")) as conn:
        present = conn.execute("SELECT 1 FROM sqlite_master WHERE name='observed_turns'").fetchone()
        saved = conn.execute("SELECT count(*) FROM observed_turns").fetchone()[0] if present else 0
        dispatches, sends = conn.execute("SELECT count(*), max(sends) FROM dispatches").fetchone()
    fields = ("select_statements", "write_statements", "transactions", "observation_selects",
              "observation_inserts", "observation_create_checks", "observation_rows_loaded")
    payload = {"routes": result["routes"], "discussion": result["discussion"]}
    return {"status": result["status"], "model_dispatches": len(host.prompts) - before,
            "history_lookups": getattr(host, "lookups", 0), "saved_observations": saved,
            "dispatch_rows": dispatches, "max_sends": sends, "database_bytes": db.stat().st_size,
            **{key: counters[key] for key in fields},
            "result_sha256": sha256(auto_run.encode(payload).encode()).hexdigest()
            if result["status"] == "completed" else None}


def fixtures(count):
    import auto
    import auto_run
    from peer_rpc import PeerRPCError
    from test_research_reliability import Host, review, route, work

    def plan(path, routes=1):
        return auto.normalize({"goal": "Compare", "acceptance": "Independent evidence",
                               "routes": [route(f"r{i}") for i in range(routes)]}, path)

    def answer(item):
        context = item["context"]
        return review(context) if "submission" in context else work(context, findings="Unchanged evidence")

    class Stop(Host):
        def run_turns(self, prompts, **options):
            super().run_turns(prompts, **options)
            raise KeyboardInterrupt

    class Poll(Host):
        def __init__(self, prior, polls):
            super().__init__(answer)
            self.turns.update(prior.turns)
            self.key = next(iter(prior.turns))
            self.polls = polls
            self.lookups = 0

        def find_turn(self, root, marker, **options):
            if (root, marker) == self.key:
                self.lookups += 1
                if self.lookups <= self.polls:
                    return {"status": "inProgress", "live": True}
            return super().find_turn(root, marker, **options)

    class LostReceipts(Host):
        def __init__(self):
            super().__init__(answer)
            self.seen = set()
            self.lookups = 0

        def run_turns(self, prompts, **options):
            super().run_turns(prompts, **options)
            raise PeerRPCError("Offline lost receipt fixture")

        def find_turn(self, root, marker, **options):
            key = root, marker
            self.lookups += 1
            if key not in self.seen:
                self.seen.add(key)
                return {"status": "inProgress", "live": True}
            return super().find_turn(root, marker, **options)

    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        path = root / "fresh"
        yield "fresh", measure(plan(path.parent, count), path, Host(answer))

        for mode in ("warm", "cold"):
            path = root / mode
            request = plan(path.parent)
            prior = Stop(answer)
            try:
                auto_run.run(request, path, prior, timeout_seconds=120)
            except KeyboardInterrupt:
                pass
            else:
                raise RuntimeError("Fixture did not interrupt the saved first work")
            if mode == "cold":
                observed = measure(request, path, Poll(prior, 1_000_000), timeout=1)
                if observed["status"] != "timeout" or observed["model_dispatches"]:
                    raise RuntimeError("First observation should wait without a new model turn")
                yield "cold_first_observation", observed
            yield mode + "_25_polls", measure(request, path, Poll(prior, 25))

        path = root / "history"
        request = plan(path.parent, count)
        result = measure(request, path, LostReceipts())
        if result["status"] != "completed" or result["model_dispatches"] != count * 2 or result["max_sends"] != 1:
            raise RuntimeError("Lost receipts repeated or discarded a work/review turn")
        yield "history", result
        restored = measure(request, path, Host(answer))
        if restored["status"] != "completed" or restored["model_dispatches"]:
            raise RuntimeError("Completed history should not start any new turns")
        yield "completed_history_resume", restored


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="Source checkout to measure")
    parser.add_argument("--routes", type=int, default=16, help="Independent routes in fresh/history fixtures")
    args = parser.parse_args()
    root = args.root.resolve()
    if not (root / "scripts" / "auto_run.py").is_file():
        parser.error("--root must contain scripts/auto_run.py")
    if not 1 <= args.routes <= 128:
        parser.error("--routes must be between 1 and 128")
    sys.path[:0] = [str(root / "scripts"), str(root / "tests")]
    import auto_run

    clock = [100.0]

    def advance(seconds):
        clock[0] += seconds

    with patch.object(auto_run.time, "monotonic", side_effect=lambda: clock[0]), \
            patch.object(auto_run.time, "sleep", side_effect=advance), \
            patch.object(auto_run.time, "time", return_value=1_000_000.0):
        for fixture, result in fixtures(args.routes):
            print(json.dumps({"fixture": fixture, **result}, sort_keys=True), flush=True)


if __name__ == "__main__":
    main()
