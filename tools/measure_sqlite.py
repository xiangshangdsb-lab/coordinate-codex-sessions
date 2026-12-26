"""Trace transaction and commit costs for the synthetic mixed/host-usage probes.

Run in a fresh Python process. Trace callbacks never retain expanded SQL text.
An optional Linux sync counter can supplement this probe (see persistence.md).
"""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import sqlite3
import sys
import time
from unittest.mock import patch

import measure_efficiency as baseline
import measure_host_usage as usage
import measure_mixed as mixed

totals = Counter()
phases = defaultdict(Counter)
settings = set()
connect = sqlite3.connect


def stage():
    frame = sys._getframe(1)
    while frame:
        if frame.f_globals.get("__name__") in ("auto_run", "peer_usage", "measure_mixed"):
            name = frame.f_code.co_name
            if name not in ("transaction", "_database", "_connection", "session", "_writer"):
                return name
        frame = frame.f_back
    return "other"


class Meter(sqlite3.Connection):
    def set_trace_callback(self, callback):
        def record(sql):
            # Only the verb and transaction type. Do not print SQL parameters.
            verb = sql[:40].lstrip().split(None, 1)[0].upper()
            if verb == "BEGIN":
                self.phase = stage()
                self.dml = False
                verb = "immediate" if "IMMEDIATE" in sql[:40].upper() else "deferred"
            elif verb in {"INSERT", "UPDATE", "DELETE", "REPLACE"}:
                verb = "dml"
                self.dml = True
            elif verb in {"SELECT", "WITH"}:
                if not self.in_transaction:
                    self.phase = stage()
                verb = "read"
            elif verb == "COMMIT":
                verb = "commit_dml" if self.dml else "commit_other"
            elif verb == "ROLLBACK":
                verb = "rollback"
            else:
                verb = "other"
            self.count(verb)
            if callback:
                callback(sql)
        super().set_trace_callback(record)

    def count(self, name, value=1):
        totals[name] += value
        phases[self.phase][name] += value

    def __exit__(self, *args):
        active = self.in_transaction
        start = time.perf_counter_ns()
        try:
            return super().__exit__(*args)
        finally:
            if active and args[0] is None:
                self.count("commit_ns", time.perf_counter_ns() - start)


def metered(*args, **kwargs):
    before = time.perf_counter_ns()
    db = connect(*args, factory=Meter, **kwargs)
    db.phase, db.dml = stage(), False
    db.count("open_ns", time.perf_counter_ns() - before)
    db.count("connections")
    db.set_trace_callback(None)
    return db


def read_settings(path):
    # Inspect an existing file between transactions, without changing its policy.
    db = connect(path.as_uri() + "?mode=ro", uri=True)
    try:
        settings.add(tuple(db.execute("PRAGMA " + key).fetchone()[0]
                           for key in ("page_size", "journal_mode", "synchronous")))
    finally:
        db.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("scenario", choices=["mixed", "usage"])
    parser.add_argument("--routes", type=int, default=128)
    parser.add_argument("--batches", type=int, default=32)
    args = parser.parse_args()
    if not 32 <= args.routes <= 128 or not 1 <= args.batches <= 128:
        parser.error("Use 32–128 routes and 1–128 batches")
    root = args.root.resolve()
    sys.path[:0] = [str(root / subdir) for subdir in ("scripts", "tests")]
    import auto
    import auto_run
    import board
    from peer_rpc import PeerRPC
    from test_research_reliability import Host, review, work
    baseline.auto, baseline.board = auto, board
    mixed.auto, mixed.auto_run = auto, auto_run
    mixed.Host, mixed.review, mixed.work = Host, review, work

    def workload(folder, traffic):
        value = mixed.mixed(folder, traffic, raw)
        read_settings(folder / "board.sqlite3")
        return value

    def snapshot(*args, **kwargs):
        report = sample(*args, **kwargs)
        read_settings(args[0].directory / "usage.sqlite3")
        return report

    with patch.object(sqlite3, "connect", metered):
        if args.scenario == "mixed":
            raw = mixed.project(args.routes)
            info, cost = baseline.measure(workload, None)
        else:
            from peer_usage import UsageLedger
            sample = UsageLedger.summary
            with patch.object(UsageLedger, "summary", snapshot):
                info, cost = usage.sample(PeerRPC, True, True, args.batches)
    print(json.dumps(dict(scenario=args.scenario, workload=info, cost=cost, totals=totals,
                          phases=phases, reopened_page_journal_sync=sorted(settings)), sort_keys=True))


if __name__ == "__main__":
    main()
