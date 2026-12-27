"""Fixed-time growing-board benchmark for a caller showing the newest N records.

Four senders (configurable) contend with two readers scheduled every second
and a finite protected runner. Readers refresh the latest event and recipient
message windows. Full mode uses the earlier public APIs then slices. Page mode
uses one fresh bounded page per refresh. This measures the cost of *this*
demand, not streaming the entire archive. Verify each observed window against
append-only history after the run, then compare on the same frozen board.

Latency includes operations admitted before the common stop and drained after
it. Throughput counts only completions in the measured window. No retries.
Cumulative Linux I/O is process accounting, not device traffic. Peak RSS
includes timings. File peaks and Linux RSS samples are lower bounds.
"""

from argparse import ArgumentParser
from array import array
from collections import Counter, defaultdict
from contextlib import closing
import hashlib
from itertools import zip_longest
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from measure_contention import DB, address, clock, io_counts, mailbox, meter, peak_rss, percentile, prepare, receipts

SECOND = 10**9
READERS = ("events", "inbox")


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def window(items, cutoff, more):
    if cutoff is None and not items and more is False:
        cutoff = 0
    require(type(cutoff) is int and cutoff >= 0 and type(more) is bool, "Bad cutoff or continuation")
    require(all("token" not in item for item in items), "Nonpublic field")
    encoded = json.dumps(items, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return [cutoff, more, len(items), hashlib.sha256(encoded.encode()).hexdigest()]


def read(board, path, kind, limit, mode):
    if mode == "page":
        options = {"actor": "b"} if kind == "inbox" else {}
        page = board.read_page(path, kind, limit=limit, reverse=True, **options)
        return window(page["items"], page["cutoff"], page["more"])
    if kind == "inbox":
        rows = board.get_inbox(path, "b")["messages"]
    else:
        rows = board.run(SimpleNamespace(command="status", db=path))["events"]
    # Older APIs expose only the latest visible id, not a global high-water mark.
    return window(rows[:-limit - 1:-1], rows[-1]["id"] if rows else 0, len(rows) > limit)


def verify_windows(db, kind, limit, seen):
    tbl, where = ("events", "") if kind == "events" else ("messages", "AND recipient='b'")
    upper = db.execute(f"SELECT coalesce(max(id),0) FROM {tbl}").fetchone()[0]
    previous = 0
    for sample in seen:
        cutoff = sample[0]
        require(previous <= cutoff <= upper, "Invalid or regressing cutoff")
        previous = cutoff
        rows = [dict(r) for r in db.execute(
            f"SELECT * FROM {tbl} WHERE id<=? {where} ORDER BY id DESC LIMIT ?", (cutoff, limit + 1))]
        if kind == "events":
            for row in rows:
                row["detail"] = json.loads(row["detail"])
        require(sample == window(rows[:limit], cutoff, len(rows) > limit), "Window mismatch")


def verify(db, cfg, workers):
    # Both tables are append-only here. Stream them in commit order, including
    # records that did not fall in any periodic latest-N sample.
    messages = db.execute("SELECT id,body,sender,recipient,task_id FROM messages ORDER BY id")
    events = db.execute("SELECT actor,task_id,detail FROM events WHERE kind='tell' ORDER BY id")
    counts = Counter()
    for message, event in zip_longest(messages, events):
        require(message is not None and event is not None, "Lost message or event")
        key, body, sender, recipient, task = message
        index = ord(sender) - ord("a")
        name = f"writer{index}"
        require(0 <= index < cfg.writers and body == f"{name}/{counts[name]}", "Gap or duplicate")
        require((sender, recipient, task) == address(index, counts[name], cfg.routes, cfg.seed, True),
                "Wrong sender, recipient or target")
        require((event[0], event[1]) == (sender, task) and json.loads(event[2]) == {
            "message_id": key, "recipient": recipient}, "Wrong message attribution")
        counts[name] += 1
    for i in range(cfg.writers):
        name = f"writer{i}"
        require(counts[name] == workers[name]["completed"] > 0, "No progress or incorrect count")
    for kind in READERS:
        require(workers[kind]["windows"], "No reader progress")
        verify_windows(db, kind, cfg.limit, workers[kind].pop("windows"))
    db.row_factory = None
    stages, expected = receipts(db, cfg.routes)
    require(stages == expected and db.execute("SELECT count(*) FROM dispatches").fetchone()[0] ==
            len(expected), "Missing or duplicate delivery")
    require(db.execute("SELECT count(*) FROM tasks WHERE state='accepted' AND attempt=1 "
                       "AND reviewer<>owner").fetchone()[0] == cfg.routes, "Invalid acceptance")
    require(db.execute("PRAGMA integrity_check").fetchone()[0] == "ok" and
            not db.execute("PRAGMA foreign_key_check").fetchall(), "Invalid board")
    require(db.execute("PRAGMA journal_mode").fetchone()[0] == "delete" and
            db.execute("PRAGMA synchronous").fetchone()[0] == 2, "Unexpected storage settings")
    return dict(messages=sum(counts.values()), deliveries=len(expected),
                events=db.execute("SELECT count(*) FROM events").fetchone()[0])


def window_gap(start, stop, points):
    previous, longest = start, 0
    for t in points:
        if t > stop:
            break
        longest = max(longest, t - previous)
        previous = t
    return max(longest, stop - previous)


def worker(root, name, cfg):
    sys.path[:0] = [str(Path(root) / rel) for rel in ("scripts", "tests")]
    import board

    if name == "replay":
        result = {kind: read(board, DB, kind, cfg.limit, cfg.mode) for kind in READERS}
        print(json.dumps(result))
        return
    if name == "dispatch":
        action = prepare(cfg.routes)
    points = array("Q")
    samples = defaultdict(lambda: array("Q"))
    polls = Counter()
    windows = []
    instrument = meter(name, samples, points, polls)
    Path(name + ".ready").touch()
    while not Path("go").exists():
        time.sleep(.001)
    start = int(Path("go").read_text())
    stop = start + cfg.seconds * SECOND
    due = start
    cpu = time.process_time_ns()
    initial = io_counts()
    outbox = mailbox(board, cfg.reuse_writer if name.startswith("writer") else None)
    with patch.object(sqlite3, "connect", instrument), outbox as send:
        if name == "dispatch":
            action()
        elif name.startswith("writer"):
            while (before := clock()) < stop:
                i = len(points)
                sender, recipient, task = address(int(name[6:]), i, cfg.routes, cfg.seed, True)
                send(actor=sender, to=recipient, kind="evidence", body=f"{name}/{i}", task=task, reply_to=None)
                samples["hot" if task == "r0" else "cold"].append(clock() - before)
                require(len(points) == i + 1, "Expected exactly one message commit")
        else:
            while due < stop:
                time.sleep(max(0, (due - clock()) / SECOND))
                before = clock()
                if before >= stop:
                    break
                windows.append(read(board, DB, name, cfg.limit, cfg.mode))
                now = clock()
                points.append(now)
                samples["refresh"].append(now - before)
                due = start + ((now - start) // SECOND + 1) * SECOND
    elapsed = clock() - start
    cpu_ms = round((time.process_time_ns() - cpu) / 1e6, 3)
    io = {k: v - initial[k] for k, v in io_counts().items() if k in initial}
    stats = dict(elapsed_ms=round(elapsed / 1e6, 3), peak_rss_bytes=peak_rss(), cpu_ms=cpu_ms,
                 linux_io=io or None, polls=polls, completed=len(points), in_window=sum(t <= stop for t in points))
    if name in READERS:
        stats.update(windows=windows, missed_slots=cfg.seconds - len(points))
    stats["per_second"] = round(stats["in_window"] / cfg.seconds, 4)
    stats["window_gap_ms"] = round(window_gap(start, stop, points) / 1e6, 3)
    stats["max_gap_ms"] = round(max((t - prev for prev, t in zip([start, *points], points)), default=0) / 1e6, 3)
    stats["first_ms"] = round((points[0] - start) / 1e6, 3) if points else None
    stats["progress"] = [0] * ((cfg.seconds + 29) // 30)
    for t in points:
        if t < stop:
            stats["progress"][(t - start) // (30 * SECOND)] += 1
    stats["samples"] = samples
    Path(name + ".json").write_text(json.dumps(stats, default=list))


def launch(root, name, cfg):
    entry = ("import json,sys;from types import SimpleNamespace;sys.path.insert(0,sys.argv[1]);"
             "import measure_soak as m;m.worker(*sys.argv[2:4],SimpleNamespace(**json.loads(sys.argv[4])))")
    spec = dict(reuse_writer=cfg.reuse_writer, seconds=cfg.seconds, routes=cfg.routes, seed=cfg.seed, mode=cfg.mode, limit=cfg.limit)
    return [sys.executable, "-I", "-S", "-B", "-X", "utf8", "-X", "pycache_prefix=cold",
            "-c", entry, Path(__file__).resolve().parent,
            root, name, json.dumps(spec)]


def memory(pid):
    if sys.platform.startswith("linux"):
        try:
            return int(Path(f"/proc/{pid}/statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE")
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            return None
    return None


def sizes(folder):
    seen = {}
    for suffix in ("", "-journal", "-wal", "-shm"):
        try:
            size = (folder / (str(DB) + suffix)).stat().st_size
        except FileNotFoundError:
            size = 0
        except PermissionError:
            size = None
        seen[suffix[1:] or "db"] = size
    return seen


def run(folder, cfg):
    names = ["dispatch", *READERS, *(f"writer{i}" for i in range(cfg.writers))]
    env = {k: os.environ[k] for k in ("PATH", "LANG", "PATHEXT", "SYSTEMROOT", "WINDIR") if k in os.environ}
    env.update(HOME=str(folder), USERPROFILE=str(folder), TEMP=str(folder), TMPDIR=str(folder), TMP=str(folder),
               CODEX_HOME=str(folder / "codex"), DSH_HOME=str(folder / "dsh"))
    options = dict(cwd=folder, env=env, stdin=subprocess.DEVNULL)
    procs = {}
    peaks = Counter()
    growth = []
    start = None
    try:
        for name in names:
            procs[name] = subprocess.Popen(launch(cfg.root, name, cfg), **options)
        deadline = clock() + (cfg.seconds + 240) * SECOND
        while any(p.poll() is None for p in procs.values()):
            if clock() > deadline:
                raise TimeoutError("Soak deadline exceeded")
            if any(p.poll() for p in procs.values()):
                raise RuntimeError("Soak worker failed")
            if start is None and all((folder / (name + ".ready")).exists() for name in names):
                start = clock()
                (folder / "start").write_text(str(start))
                (folder / "start").replace(folder / "go")
            if start is not None:
                current = sizes(folder)
                for kind, size in current.items():
                    if size is not None:
                        peaks[kind] = max(peaks[kind], size)
                elapsed = (clock() - start) / SECOND
                if elapsed >= 30 * len(growth) and elapsed < cfg.seconds:
                    growth.append(dict(seconds=round(elapsed, 3), sizes=current, peak_bytes=dict(peaks),
                                       rss={name: memory(p.pid) for name, p in procs.items() if p.poll() is None}))
            time.sleep(.005)
        require(all(p.returncode == 0 for p in procs.values()), "Soak worker failed")
    finally:
        for p in procs.values():
            if p.poll() is None:
                p.kill()
            p.wait()

    roles = defaultdict(lambda: defaultdict(list))
    workers = {}
    for name in names:
        row = workers[name] = json.loads((folder / (name + ".json")).read_text())
        raw = row.pop("samples")
        row["latency_ms"] = {k: percentile(v) for k, v in raw.items()}
        for metric, values in raw.items():
            roles[name.rstrip("0123456789")][metric].extend(values)
    with closing(sqlite3.connect((folder / DB).as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        report = verify(db, cfg, workers)
    if cfg.compare_root:
        frozen = []
        for root, mode in ((cfg.compare_root, "full"), (cfg.root, cfg.mode)):
            scenario = SimpleNamespace(**{**vars(cfg), "mode": mode})
            frozen.append(json.loads(subprocess.check_output(launch(root, "replay", scenario),
                                                           **options, timeout=120)))
        for kind in READERS:
            require(frozen[0][kind][1:] == frozen[1][kind][1:], "Different frozen-board result")
        report["frozen_match"] = True
    sent = sum(w["in_window"] for name, w in workers.items() if name.startswith("writer"))
    report.update(synthetic=True, seed=cfg.seed, writers=cfg.writers, routes=cfg.routes, mode=cfg.mode,
                  reuse_writer=cfg.reuse_writer, seconds=cfg.seconds, limit=cfg.limit, windows_verified=True, sqlite=sqlite3.sqlite_version,
                  os=sys.platform, growth=growth, sampled_peak_bytes=dict(peaks), final_bytes=sizes(folder),
                  messages_per_second=round(sent / cfg.seconds, 4), workers=workers,
                  role_ms={name: {key: percentile(v) for key, v in group.items()} for name, group in roles.items()})
    print(json.dumps(report, sort_keys=True))


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--compare-root", type=Path, help="Old checkout for a post-run frozen-board comparison")
    parser.add_argument("--routes", type=int, default=128, choices=range(2, 129), metavar="2-128")
    parser.add_argument("--writers", type=int, default=4, choices=range(1, 9))
    parser.add_argument("--seconds", type=int, default=225, choices=range(1, 3601), metavar="1-3600")
    parser.add_argument("--limit", type=int, default=64, choices=range(1, 257), metavar="1-256")
    parser.add_argument("--seed", type=int, default=601)
    parser.add_argument("--mode", choices=("full", "page"), required=True)
    parser.add_argument("--reuse-writer", choices=("reuse", "poll", "yield", "gap"),
                        help="Reproduce a synthetic-only writer experiment")
    cfg = parser.parse_args()
    for root in (cfg.root, cfg.compare_root):
        if root and not (root / "tests/test_research_reliability.py").is_file():
            parser.error("Expected a trusted source checkout with test fixtures")
    cfg.root = cfg.root.resolve()
    if cfg.compare_root:
        cfg.compare_root = cfg.compare_root.resolve()
    with tempfile.TemporaryDirectory(prefix="board-soak-") as temp:
        run(Path(temp).resolve(), cfg)


if __name__ == "__main__":
    main()
