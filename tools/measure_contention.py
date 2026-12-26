"""Compare trusted source checkouts using the same isolated contention probe.

One real protected runner, N message writers and M snapshot readers start
together on a fresh SQLite board. Keep the runner lock and SQLite defaults.
Each writer attempts --rounds unique messages once, each reader takes that
many full task snapshots (excluding event history). Require every message and
event, every work/review pair, three durable receipts per action, independent
acceptance, clean integrity/foreign keys and zero timeouts. Timing is descriptive.

Times in ms use nearest rank. A write spans open through successful transaction
exit with DML, including BEGIN IMMEDIATE lock wait. Begin times include failed acquisition
attempts before success, excluding setup scripts. Commit times only the exit.
Read times include the independent receipt checks and snapshot queries.
Progress includes the initial wait. A writer making no progress by the first
writer's finish is flagged, not assumed permanently starved. Journal sizes are
sampled lower bounds. Linux /proc/self/io counters cover worker activity, not
physical disk traffic. Peak RSS includes imports and probe instrumentation.
With --skew, each writer uses a different sender. Four of five messages
share a hot task. The other visits use a seeded rotation of cold tasks.
Read acquisition includes the first statement returning a snapshot. It is
an upper bound on the lock wait. "polls" counts observed SQLITE_BUSY returns
to Python, never SQLite's internal native retries. The per-writer progress
fraction is measured when the first message writer finishes. "held" spans
successful BEGIN through transaction exit (including commit, if any). The
first 300 ms dispatch BEGIN divides sender writes into those that finished
before, overlapped, or began at/after that point. No switch means all before.
This timing establishes exposure, not causality.
"""

import argparse
from collections import Counter, defaultdict
from contextlib import closing, contextmanager, nullcontext
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch


DB = Path("board.sqlite3")
clock = time.perf_counter_ns


def percentile(samples):
    values = sorted(samples)
    if not values:
        return {"n": 0}
    return dict(n=len(values), over_1s=sum(x >= 1e9 for x in values), **{
        label: round(values[math.ceil(len(values) * fraction) - 1] / 1e6, 3)
        for label, fraction in (("p50", .5), ("p95", .95), ("p99", .99), ("max", 1))
    })


def writer_tail(samples):
    """Largest component of each of the slowest ceil(1%) message writes.

    Join by operation only for the one-commit-per-message senders.
    The runner has read-only and setup transactions on a different cadence.
    """
    phases = ("begin", "write_body", "commit")
    writes = samples["write"]
    if any(len(samples[key]) != len(writes) for key in phases):
        raise ValueError("Cannot pair sender operations")
    n = (len(writes) + 99) // 100
    result = dict(n=n, begin=0, commit=0, write_body=0, other=0)
    for i in sorted(range(len(writes)), key=writes.__getitem__, reverse=True)[:n]:
        parts = {key: samples[key][i] for key in phases}
        parts["other"] = writes[i] - sum(parts.values())
        if parts["other"] < 0:
            raise ValueError("Invalid timing boundary")
        result[max(parts, key=parts.get)] += 1
    return result


def peak_rss():
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("faults", wintypes.DWORD),
                        ("peak", ctypes.c_size_t), ("other", ctypes.c_size_t * 7)]

        counters = Counters()
        counters.cb = ctypes.sizeof(counters)
        if ctypes.windll.kernel32.K32GetProcessMemoryInfo(
                wintypes.HANDLE(-1), ctypes.byref(counters), counters.cb):
            return counters.peak
    elif sys.platform.startswith("linux") or sys.platform == "darwin":
        import resource
        value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return value if sys.platform == "darwin" else value * 1024
    return None


def io_counts():
    try:
        values = dict(line.split(": ") for line in Path("/proc/self/io").read_text().splitlines())
        return {key: int(values[key]) for key in ("read_bytes", "write_bytes")}
    except (OSError, KeyError):
        return {}


def prepare(routes):
    import auto
    import auto_run
    from test_research_reliability import Host, review, route, work

    def require(condition, message):
        if not condition:
            raise ValueError(message)

    def check_boundary(path, thread, marker, turn=None, output=None):
        # A different board connection must already see each delivery boundary.
        with auto_run.transaction(path, write=False) as db:
            row = db.execute(
                "SELECT d.state,d.sends,r.thread_id,r.turn_id,r.answer_sha256 "
                "FROM dispatches d JOIN dispatch_delivery r ON d.id=r.dispatch_id WHERE d.id=?",
                (int(marker.rsplit("-", 1)[1]),),
            ).fetchone()
        digest = hashlib.sha256(output.encode("utf-8")).digest() if output is not None else None
        require(row is not None and tuple(row) == ("sent", 1, thread, turn, digest), "Missing receipt")

    def answer(data):
        context = data["context"]
        return review(context) if "submission" in context else work(context, findings=data["route"]["id"])

    class Peer(Host):
        team_members = True
        supports_dispatch_events = True
        dispatch_event = None

        def run_turns(self, prompts, **options):
            for thread, prompt in prompts.items():
                marker = prompt.partition("\n")[0]
                require((thread, marker) not in self.turns, "Duplicate host action")
                self.dispatch_event(thread, "sending", None)
                check_boundary(DB.resolve(), thread, marker)
                turn = "turn-" + marker.rsplit("-", 1)[1]
                self.dispatch_event(thread, "started", turn)
                check_boundary(DB.resolve(), thread, marker, turn)
            replies = super().run_turns(prompts, **options)
            for thread, output in replies.items():
                marker = prompts[thread].partition("\n")[0]
                self.dispatch_event(thread, "verified", output)
                check_boundary(DB.resolve(), thread, marker, "turn-" + marker.rsplit("-", 1)[1], output)
            return replies

    plan = auto.normalize(dict(goal="Synthetic", acceptance="Verify",
                               peers=[dict(alias=alias) for alias in "abcdefgh"],
                               routes=[route(f"r{i}") for i in range(routes)]), Path.cwd())
    peer = Peer(answer)
    runner = auto_run.Run(plan, Path.cwd(), peer, 180, 2, 0)
    runner.setup()
    runner.ensure_peers()
    runner.seed_tasks()

    def dispatch():
        result = auto_run.run(plan, Path.cwd(), peer, timeout_seconds=180, poll_interval=0)
        if result["status"] == "transport_error" and "database is locked" in result["message"]:
            # run_turns wraps exceptions from the independent observer in a transport error.
            raise sqlite3.OperationalError("database is locked")
        require(result["status"] == "completed", result["message"])
        require(len(peer.turns) == 2 * routes and all(
            item["result"] == item["id"] and item["owner"] != item["reviewer"] for item in result["routes"]
        ), "Lost work or independent review")

    return dispatch


def address(writer, index, routes, seed, skew):
    if not skew:
        return "a", "b", None
    actor = chr(ord("a") + writer)
    recipient = chr(ord("a") + (writer + 1) % 8)
    # Every fifth visit cycles across all non-hot routes.
    target = 0 if index % 5 else 1 + (index // 5 + writer + seed) % (routes - 1)
    return actor, recipient, f"r{target}"


def exposure(rows, switch_ns):
    groups = dict(before=0, overlap=0, after=0)
    for name, row in rows.items():
        if name.startswith("writer"):
            writes = row["samples"].get("write", [])
            if len(writes) != len(row["progress"]):
                raise ValueError("Cannot pair completed writes with timestamps")
            for end, elapsed in zip(row["progress"], writes):
                if switch_ns is None or end <= switch_ns:
                    groups["before"] += 1
                elif end - elapsed < switch_ns:
                    groups["overlap"] += 1
                else:
                    groups["after"] += 1
    return groups


def meter(name, samples, progress, polls, admissions=None):
    connect = sqlite3.connect

    class Meter(sqlite3.Connection):
        immediate = False
        begin_start = None
        acquired = None
        reading = False
        short = False
        prior_changes = None

        def __enter__(self):
            if self.prior_changes is not None:
                self.reading = self.immediate = self.short = False
                self.acquired = self.begin_start = None
                self.opened = clock()
            self.prior_changes = self.total_changes
            return super().__enter__()

        def execute(self, sql, *args, **kwargs):
            if admissions is not None and sql == "PRAGMA busy_timeout=300":
                self.short = True
            if sql == "BEGIN":
                self.reading = True
                self.begin_start = clock()
            elif sql.startswith("BEGIN IMMEDIATE"):
                if not self.immediate:
                    self.begin_start = clock()
                    if self.short:
                        admissions.setdefault("first_short_ns", self.begin_start)
                        admissions["short_begins"] = admissions.get("short_begins", 0) + 1
                self.immediate = True
            elif not (self.reading and self.acquired is None
                      and (sql.startswith("SELECT") or sql == "PRAGMA schema_version")):
                return super().execute(sql, *args, **kwargs)
            try:
                result = super().execute(sql, *args, **kwargs)
            except sqlite3.OperationalError as exc:
                if getattr(exc, "sqlite_errorcode", None) == getattr(sqlite3, "SQLITE_BUSY", 5):
                    polls["read" if self.reading else "write"] += 1
                raise
            if sql != "BEGIN":
                self.acquired = clock()
                samples["snapshot" if self.reading else "begin"].append(self.acquired - self.begin_start)
            return result

        def executescript(self, sql, *args, **kwargs):
            # Setup includes schema checks. Do not count those as a timed BEGIN or a read.
            self.immediate = sql.startswith("BEGIN IMMEDIATE")
            return super().executescript(sql, *args, **kwargs)

        def __exit__(self, *args):
            changing = self.total_changes > (self.prior_changes or 0)
            before = clock()
            result = super().__exit__(*args)
            after = clock()
            if args[0] is None:
                if self.acquired is not None:
                    samples["read_body" if self.reading else "write_body"].append(before - self.acquired)
                    if not self.reading:
                        samples["held"].append(after - self.acquired)
                if changing:
                    samples["commit"].append(after - before)
                    samples["write"].append(after - self.opened)
                    progress.append(after)
                elif not self.immediate:
                    samples["read"].append(after - self.opened)
                    if name.startswith("reader"):
                        progress.append(after)
            return result

    def instrument(*args, **kwargs):
        before = clock()
        conn = connect(*args, factory=Meter, **kwargs)
        conn.opened = before
        return conn

    return instrument


def _writer_identity(path):
    info = path.stat()
    if not info.st_ino:
        raise ValueError("Missing file identity for writer experiment")
    return info.st_dev, info.st_ino, info.st_uid, info.st_gid, info.st_mode


@contextmanager
def experimental_writer(board, db, mode):
    """Reproduce rejected contenders only on synthetic boards owned by the probe."""
    path = Path(db).absolute()
    owner = os.getpid()
    enabled = True
    resolved = path.resolve(strict=True)
    original = _writer_identity(resolved)
    reuse = os.access in os.supports_effective_ids
    last_commit = None

    def check_path():
        if _writer_identity(path) != original or (
                reuse and not os.access(path, os.R_OK | os.W_OK, effective_ids=True)):
            raise board.BoardError("board_identity", "Board or access changed during message writer scope")

    def send(*, actor, to, kind, body, task=None, reply_to=None):
        nonlocal enabled, last_commit
        if not enabled or os.getpid() != owner:
            raise board.BoardError("writer_closed", "Open a new message writer")
        # Any exception leaves the handle unusable, including ambiguous commit errors.
        enabled = False
        try:
            board.identifier(actor)
            board.identifier(to)
            if task is not None:
                board.identifier(task)
            if kind not in board.MESSAGE_KINDS or not isinstance(body, str) or not body.strip():
                raise ValueError
            if reply_to is not None and (type(reply_to) is not int or not 1 <= reply_to < 2**63):
                raise ValueError
        except (argparse.ArgumentTypeError, TypeError, ValueError) as exc:
            raise board.BoardError("usage", "Invalid message arguments") from exc
        args = argparse.Namespace(actor=actor, to=to, kind=kind, body=body, task=task, reply_to=reply_to)
        if last_commit is not None and mode == "yield":
            time.sleep(0)
        elif last_commit is not None and mode == "gap":
            # Preserve a short gap for other users of the board when removing
            # connection setup. No transaction, lock or snapshot spans this wait.
            remaining = 150_000 - (time.monotonic_ns() - last_commit)
            if remaining > 0:
                time.sleep(remaining / 1e9)
        check_path()
        with (nullcontext(shared) if reuse else closing(board.connect(resolved))) as conn, conn:
            board.begin_write(conn, dispatch=mode == "poll")
            check_path()
            board.project(conn)
            result = board.tell(conn, args)
            check_path()
        try:
            check_path()
        except (OSError, board.BoardError) as exc:
            raise board.BoardError("message_uncertain", "Board changed after commit. Check before any resend") from exc
        if reuse and mode in ("gap", "yield"):
            last_commit = time.monotonic_ns()
        enabled = True
        return result

    # Without an effective-ID access check, reopen per message.
    with (closing(board.connect(resolved)) if reuse else nullcontext()) as shared:
        try:
            yield send
        finally:
            enabled = False


def mailbox(board, reuse):
    if reuse:
        return experimental_writer(board, DB, reuse)
    return nullcontext(lambda **data: board.run(SimpleNamespace(db=DB, command="tell", action=board.tell, **data)))


def worker(root, name, routes, rounds, seed, skew, reuse=False):
    sys.path[:0] = [str(root / "scripts"), str(root / "tests")]
    import auto_run
    import board

    samples = defaultdict(list)
    progress = []
    busy = 0
    polls = Counter()
    admissions = {}
    instrument = meter(name, samples, progress, polls, admissions if name == "dispatch" else None)

    if name == "dispatch":
        action = prepare(routes)
    Path(name + ".ready").touch()
    while not Path("go").exists():
        time.sleep(.001)
    start = int(Path("go").read_text())
    initial = io_counts()
    cpu = time.process_time_ns()
    outbox = mailbox(board, reuse if name.startswith("writer") else None)
    with patch.object(sqlite3, "connect", instrument), outbox as send:
        for index in range(1 if name == "dispatch" else rounds):
            try:
                if name == "dispatch":
                    action()
                elif name.startswith("writer"):
                    sender, recipient, task = address(int(name[6:]), index, routes, seed, skew)
                    before = clock()
                    send(actor=sender, to=recipient, kind="evidence", body=f"{name}/{index}", task=task, reply_to=None)
                    samples["call"].append(clock() - before)
                else:
                    with auto_run.transaction(DB, write=False) as db:
                        snapshot = board.status(db, None, include_events=False)
                        if len(snapshot["tasks"]) != routes:
                            raise ValueError("Incomplete snapshot")
                    time.sleep(.001)
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                    raise
                busy += 1  # Do not retry or hide a missed write.
                break
    elapsed = clock() - start
    cpu_ms = round((time.process_time_ns() - cpu) / 1e6, 3)
    io = {k: v - initial[k] for k, v in io_counts().items() if k in initial}
    stats = dict(samples=samples, polls=dict(polls), progress=[t - start for t in progress], elapsed=elapsed, busy=busy, cpu_ms=cpu_ms,
                 peak_rss_bytes=peak_rss(), linux_io=io or None)
    if name == "dispatch":
        first = admissions.pop("first_short_ns", None)
        stats["first_short_ns"] = first - start if first is not None else None
        stats["short_begins"] = admissions.get("short_begins", 0)
    Path(name + ".json").write_text(json.dumps(stats))


def receipts(db, routes):
    stages = Counter(db.execute(
        "SELECT d.task_id, d.stage FROM dispatches d JOIN dispatch_delivery r ON d.id=r.dispatch_id "
        "JOIN participants p ON p.alias=d.actor AND p.thread_id=r.thread_id "
        "WHERE d.state='applied' AND d.sends=1 AND r.turn_id='turn-'||d.id AND length(r.answer_sha256)=32 "
        "AND d.proof='V' AND r.confirmed='verified'"))
    required = Counter((f"r{i}", stage) for i in range(routes) for stage in ("work", "review"))
    return stages, required


def verify(folder, config):
    path = folder / DB
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        expected = Counter((f"writer{i}/{j}", *address(i, j, config.routes, config.seed, config.skew))
                           for i in range(config.writers) for j in range(config.rounds))
        messages = {row[0]: row[1:] for row in db.execute(
            "SELECT id, body, sender, recipient, task_id FROM messages")}
        actual = Counter(messages.values())
        events = Counter()
        for actor, task, detail in db.execute("SELECT actor, task_id, detail FROM events WHERE kind='tell'"):
            row = json.loads(detail)
            events[actor, row["recipient"], task, row["message_id"]] += 1
        stages, required = receipts(db, config.routes)
        checks = dict(
            integrity=db.execute("PRAGMA integrity_check").fetchall() == [("ok",)],
            foreign_keys=not db.execute("PRAGMA foreign_key_check").fetchall(),
            messages=expected == actual and db.execute("SELECT count(*) FROM messages").fetchone()[0] == len(expected),
            events=events == Counter((*value[1:], key) for key, value in messages.items()),
            deliveries=stages == required and db.execute("SELECT count(*) FROM dispatches").fetchone()[0] == len(required),
            reviews=db.execute("SELECT count(*) FROM tasks WHERE state='accepted' AND attempt=1 "
                               "AND reviewer<>owner").fetchone()[0] == config.routes,
        )
        count, size = db.execute("SELECT count(*), sum(length(CAST(detail AS BLOB))) FROM events").fetchone()
        return dict(checks=checks, messages=len(messages), missing=sum((expected - actual).values()),
                    extra=sum((actual - expected).values()), deliveries=sum(stages.values()), events=count,
                    event_detail_bytes=size, db_bytes=path.stat().st_size,
                    journal_mode=db.execute("PRAGMA journal_mode").fetchone()[0])


def run(folder, config):
    names = ["dispatch"] + [f"writer{i}" for i in range(config.writers)] + [
        f"reader{i}" for i in range(config.readers)]
    env = {key: os.environ[key] for key in ("PATH", "LANG", "PATHEXT", "SYSTEMROOT", "WINDIR") if key in os.environ}
    env.update(HOME=str(folder), USERPROFILE=str(folder), TEMP=str(folder), TMPDIR=str(folder), TMP=str(folder),
               CODEX_HOME=str(folder / "codex"), DSH_HOME=str(folder / "dsh"))
    entry = ("import runpy, sys\nfrom pathlib import Path\n"
             "runpy.run_path(sys.argv[1])['worker'](Path(sys.argv[2]), sys.argv[3], int(sys.argv[4]), "
             "int(sys.argv[5]), int(sys.argv[6]), int(sys.argv[7]), sys.argv[8])")
    processes = []
    journal = {kind: 0 for kind in ("journal", "wal", "shm")}
    try:
        for name in names:
            processes.append(subprocess.Popen(
                [sys.executable, "-I", "-S", "-B", "-X", "utf8", "-X", "pycache_prefix=cold",
                 "-c", entry, Path(__file__).resolve(),
                 config.root, name, str(config.routes), str(config.rounds), str(config.seed), str(int(config.skew)),
                 config.reuse_writer or ""],
                cwd=folder, env=env, stdin=subprocess.DEVNULL))
        deadline = time.monotonic() + 240
        started = False
        while any(p.poll() is None for p in processes):
            if time.monotonic() >= deadline:
                raise TimeoutError("Worker deadline exceeded")
            if any(p.poll() for p in processes):
                raise RuntimeError("Contention worker failed")
            if not started and all((folder / (name + ".ready")).exists() for name in names):
                (folder / "start").write_text(str(clock()))
                (folder / "start").replace(folder / "go")
                started = True
            if started:
                for suffix in journal:
                    try:
                        size = (folder / f"{DB}-{suffix}").stat().st_size
                    except (FileNotFoundError, PermissionError):
                        continue
                    journal[suffix] = max(journal[suffix], size)
            time.sleep(.002)
        if any(p.returncode for p in processes):
            raise RuntimeError("Contention worker failed")
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
            process.wait()
    rows = {name: json.loads((folder / (name + ".json")).read_text()) for name in names}
    switch = rows["dispatch"].pop("first_short_ns")
    rows["dispatch"]["first_short_ms"] = round(switch / 1e6, 3) if switch is not None else None
    exposed = exposure(rows, switch)
    first_finish = min(row["elapsed"] for name, row in rows.items() if not name.startswith("reader"))
    first_sender = min(row["elapsed"] for name, row in rows.items() if name.startswith("writer"))
    samples = defaultdict(list)
    roles = defaultdict(lambda: defaultdict(list))
    for name, row in rows.items():
        for metric, timings in row.pop("samples").items():
            samples[metric].extend(timings)
            roles[name.rstrip("0123456789")][metric].extend(timings)
        points = row.pop("progress")
        row["at_first_sender"] = sum(t <= first_sender for t in points)
        row["first_ms"] = round(points[0] / 1e6, 3) if points else None
        row["completed"] = len(points)
        row["by_first_writer_finish"] = sum(t <= first_finish for t in points)
        gaps = (b - a for a, b in zip([0] + points, points + [row["elapsed"]]))
        row["max_gap_ms"] = round(max(gaps) / 1e6, 3)
        row["elapsed_ms"] = round(row.pop("elapsed") / 1e6, 3)
    result = verify(folder, config)
    sent = [row["at_first_sender"] for name, row in rows.items() if name.startswith("writer")]
    elapsed = max(row["elapsed_ms"] for row in rows.values())
    result.update(seed=config.seed, reuse_writer=config.reuse_writer, skew=config.skew, elapsed_ms=elapsed, writer_exposure=exposed,
                  messages_per_second=round(result["messages"] * 1000 / elapsed, 3),
                  min_sender_fraction=round(min(sent) / config.rounds, 5))
    result.update(synthetic=True, routes=config.routes, rounds=config.rounds, sampled_peak_bytes=journal,
                  latency_ms={k: percentile(v) for k, v in samples.items()}, workers=rows,
                  role_ms={name: {k: percentile(v) for k, v in group.items()} for name, group in roles.items()},
                  sqlite=sqlite3.sqlite_version, os=sys.platform, busy=sum(row["busy"] for row in rows.values()))
    result["checks"]["progress"] = all(
        row["completed"] == config.rounds if name != "dispatch" else row["completed"] > 0
        for name, row in rows.items())
    if not result["busy"] and result["checks"]["progress"]:
        result["writer_tail"] = writer_tail(roles["writer"])
    print(json.dumps(result, sort_keys=True))
    return 0 if all(result["checks"].values()) and not result["busy"] else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--routes", type=int, default=128)
    parser.add_argument("--rounds", type=int, default=1000)
    parser.add_argument("--writers", type=int, default=4)
    parser.add_argument("--readers", type=int, default=1)
    parser.add_argument("--seed", type=int, default=501)
    parser.add_argument("--skew", action="store_true", help="Distinct senders, 80 percent hot task visits")
    parser.add_argument("--reuse-writer", choices=("reuse", "poll", "yield", "gap"),
                        help="Reproduce a synthetic-only writer experiment")
    config = parser.parse_args()
    if config.skew and config.routes < 2:
        parser.error("--skew requires at least 2 routes")
    config.root = config.root.resolve()
    if not (1 <= config.routes <= 128 and 1 <= config.rounds <= 10000
            and 1 <= config.writers <= 8 and 1 <= config.readers <= 4):
        parser.error("Use 1–128 routes, 1–10000 rounds, 1–8 writers and 1–4 readers")
    if not (config.root / "tests/test_research_reliability.py").is_file():
        parser.error("Expected a trusted source checkout with tests")
    with tempfile.TemporaryDirectory(prefix="board-contention-") as scratch:
        return run(Path(scratch).resolve(), config)


if __name__ == "__main__":
    sys.exit(main())
