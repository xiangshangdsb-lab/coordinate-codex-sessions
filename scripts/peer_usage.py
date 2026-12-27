"""Read observed raw host token counters for a run, without starting any project work.

Use rawResponse/completed or bound token_usage_record events. The separate
thread/tokenUsage/updated stream can cover many turns, include estimates or
repeat its last increment. Never turn it, arbitrary metadata, or text into usage.
"""
import argparse
from contextlib import closing, contextmanager, nullcontext
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import stat
from threading import Lock, local


_FIELDS = {"inputTokens": "input", "cachedInputTokens": "cached_input",
           "cacheWriteInputTokens": "cache_write_input", "outputTokens": "output",
           "reasoningOutputTokens": "reasoning_output", "totalTokens": "total"}
_ERRORS = (OSError, sqlite3.Error, ValueError, RecursionError)
_MAX_PENDING = 128
_APPLICATION = 0x43545531  # CTU1


def _valid_id(value):
    return (isinstance(value, str) and 0 < len(value) <= 512 and value.isascii()
            and value.isprintable() and " " not in value)


def _counts(data):
    if not isinstance(data, dict):
        return None
    result = {}
    for key in _FIELDS:
        if key == "cacheWriteInputTokens" and key not in data:
            continue  # Omitted by older hosts. Do not claim an observed zero.
        value = data.get(key)
        if type(value) is not int or not 0 <= value < 2**63:
            return None
        result[key] = value
    if (result["inputTokens"] + result["outputTokens"] != result["totalTokens"]
            or result["cachedInputTokens"] + result.get("cacheWriteInputTokens", 0) > result["inputTokens"]
            or result["reasoningOutputTokens"] > result["outputTokens"]):
        return None
    return result


def select_usage(params):
    """Project rawResponse/completed before enqueueing. Never retain usageMetadata."""
    if not isinstance(params, dict):
        return None
    ids = {key: params.get(key) for key in ("threadId", "turnId", "responseId")}
    if not all(map(_valid_id, ids.values())):
        return None
    return {**ids, "usage": _counts(params.get("usage"))}


def _sample(event, thread, turn):
    if not isinstance(event, dict) or event.get("type") != "token_usage_record":
        return None
    data = event.get("payload")
    if (not isinstance(data, dict) or data.get("thread_id") != thread or data.get("turn_id") != turn
            or data.get("session_id", thread) != thread or event.get("session_id", thread) != thread
            or not _valid_id(data.get("response_id")) or not isinstance(data.get("usage"), dict)):
        return None
    usage = data["usage"]
    counts = _counts({key: usage[name + "_tokens"] for key, name in _FIELDS.items()
                      if name + "_tokens" in usage})
    if counts is not None:
        return _key(data["response_id"]), json.dumps(counts, separators=(",", ":"))


class RolloutSamples:
    """Bounded projection during permission verification. Retain no event data."""

    def __init__(self, thread, turn):
        self.thread, self.turn = thread, turn
        self.samples = {}

    def add(self, event):
        sample = _sample(event, self.thread, self.turn)
        if sample is None:
            return
        response, counts = sample
        if response in self.samples or len(self.samples) < 4096:
            snapshots = self.samples.setdefault(response, set())
            if len(snapshots) < 2:
                snapshots.add(counts)

    def read_line(self, line):
        if len(line) <= 65536 and '"token_usage_record"' in line:
            try:
                self.add(json.loads(line))
            except (ValueError, RecursionError):
                pass  # Missing or torn accounting records are not permission evidence.


def _has_rollout(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='rollout'").fetchone()


def _key(*parts):
    return sha256(b"\0".join(s.encode("ascii") for s in parts)).digest()


def _check(db):
    if db.execute("PRAGMA application_id").fetchone()[0] != _APPLICATION:
        raise ValueError("Unknown usage file")


def _writer(db):
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
        _check(db)


class _Connection:
    """Keep at most one handle per active RPC batch, never a transaction."""

    def __init__(self, directory):
        self.path = Path(directory) / "usage.sqlite3"
        self.db = self.identity = None

    def close(self):
        db, self.db = self.db, None
        if db is not None:
            db.close()

    def _identity(self):
        info = self.path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or self.identity and not os.path.samestat(self.identity, info)):
            raise ValueError("Invalid or replaced usage file")
        return info

    @contextmanager
    def transaction(self, *, create=False, readonly=False):
        if self.identity is None:
            self.path = self.path.absolute()
        new = False
        try:
            info = self._identity()
        except FileNotFoundError:
            if self.identity:
                raise  # Do not silently recreate a vanished run ledger.
            if not create:
                yield None
                return
            os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            info = self._identity()
            new = True
        if self.identity and (info.st_size != self.identity.st_size
                              or info.st_mtime_ns != self.identity.st_mtime_ns
                              or info.st_ctime_ns != self.identity.st_ctime_ns):
            self.close()  # Revalidate bytes after an external writer or truncation.
        if self.db is None:
            self.identity = info
            mode = "ro" if readonly else "rw"
            self.db = sqlite3.connect(self.path.as_uri() + "?mode=" + mode, uri=True, timeout=0.025)
            self._identity()
            self.db.execute("PRAGMA trusted_schema=OFF")
        with self.db as db:
            if new:
                # Small hash and counter rows. This affects fresh databases only.
                db.execute("PRAGMA page_size=2048")
                db.execute("BEGIN IMMEDIATE")
                db.execute(f"PRAGMA application_id={_APPLICATION}")
                db.execute("CREATE TABLE turns(id BLOB PRIMARY KEY) WITHOUT ROWID")
                db.execute("CREATE TABLE responses(id BLOB PRIMARY KEY, owner BLOB NOT NULL, "
                           "counts TEXT, conflict INTEGER NOT NULL) WITHOUT ROWID")
            else:
                if readonly:
                    db.execute("BEGIN")
                _check(db)
            yield db
        self.identity = self._identity()


def _record(db, owner, response, counts):
    # One response can only belong to one bound turn. Conflicts are sticky,
    # independent of arrival order. A missing sample never overrides a valid one.
    db.execute("""
        INSERT INTO responses(id, owner, counts, conflict)
        SELECT ?, id, ?, 0 FROM turns WHERE id=?
        ON CONFLICT(id) DO UPDATE SET
            counts = coalesce(counts, excluded.counts),
            conflict = (conflict OR owner != excluded.owner OR
                        (counts IS NOT NULL AND excluded.counts IS NOT NULL AND counts != excluded.counts))
    """, (response, counts, owner))


def _empty(coverage="unknown"):
    return dict(source="rawResponse/completed", coverage=coverage, bound_turns=0,
                turns_with_usage=0, responses=0, unknown_responses=0, conflicts=0,
                tokens=dict.fromkeys(_FIELDS.values()))


def usage_summary(directory):
    """Read-only snapshot. Upstream coverage can never be inferred from a turn ending."""
    report = _empty()
    try:
        with closing(_Connection(directory)) as conn, conn.transaction(readonly=True) as db:
            if db is None:
                return report
            bound = {row[0] for row in db.execute("SELECT id FROM turns")}
            report["bound_turns"] = len(bound)
            owners = set()
            totals = dict.fromkeys(_FIELDS.values(), 0)
            query = "SELECT owner, counts, conflict, 0 FROM responses"
            if _has_rollout(db):
                query = ("SELECT owner, counts, conflict, rollout.id IS NOT NULL "
                         "FROM responses LEFT JOIN rollout USING(id)")
            sources = set()
            for owner, counts, conflict, local_sample in db.execute(query):
                sources.add("token_usage_record" if local_sample else "rawResponse/completed")
                if owner not in bound or conflict not in (0, 1):
                    raise ValueError("Invalid response binding")
                if conflict or counts is None:
                    report["unknown_responses"] += 1
                    report["conflicts"] += int(bool(conflict))
                    continue
                data = _counts(json.loads(counts)) if isinstance(counts, str) else None
                if data is None:
                    raise ValueError("Invalid persisted usage")
                owners.add(owner)
                report["responses"] += 1
                for key, name in _FIELDS.items():
                    if key not in data:
                        totals[name] = None
                    elif totals[name] is not None:
                        totals[name] += data[key]
            if sources:
                report["source"] = " + ".join(sorted(sources))
            if report["responses"]:
                report.update(turns_with_usage=len(owners), coverage="partial", tokens=totals)
            return report
    except _ERRORS:
        return _empty("unavailable")


class UsageLedger:
    """Opt-in only. Accounting errors must never cause an RPC to be retried."""

    def __init__(self, directory):
        self.directory = directory
        self._waiting = {}
        self._lock = Lock()
        self._unavailable = False
        self._active = local()

    @contextmanager
    def session(self):
        """Reuse SQLite statements on the calling thread only. Late events can reopen."""
        previous = getattr(self._active, "connection", None)
        self._active.connection = conn = _Connection(self.directory)
        try:
            yield
        finally:
            self._active.connection = previous
            try:
                conn.close()
            except _ERRORS:
                with self._lock:
                    self._unavailable = True

    @contextmanager
    def _database(self, *, create=False):
        conn = getattr(self._active, "connection", None)
        handle = nullcontext(conn) if conn else closing(_Connection(self.directory))
        with handle as current, current.transaction(create=create) as db:
            yield db

    def expect(self, thread):
        """Allow early notifications only for a start request about to be sent."""
        if _valid_id(thread):
            with self._lock:
                self._waiting[_key(thread)] = {}

    def cancel(self, thread):
        if _valid_id(thread):
            with self._lock:
                self._waiting.pop(_key(thread), None)

    def bind(self, thread, turn):
        """Bind only pairs independently acknowledged by the host for our requests."""
        if not _valid_id(thread) or not _valid_id(turn):
            return
        owner = _key(thread, turn)
        with self._lock:
            pending = self._waiting.pop(_key(thread), {})
            if self._unavailable:
                return
            try:
                with self._database(create=True) as db:
                    matching = [(r, samples) for (key, r), samples in pending.items() if key == owner]
                    if not matching and db.execute("SELECT 1 FROM turns WHERE id=?", (owner,)).fetchone():
                        return
                    _writer(db)
                    db.execute("INSERT OR IGNORE INTO turns VALUES(?)", (owner,))
                    for response, snapshots in matching:
                        for counts in snapshots or (None,):
                            _record(db, owner, response, counts)
            except _ERRORS:
                self._unavailable = True

    def observe(self, params):
        sample = select_usage(params)
        if sample is None:
            return
        thread = sample["threadId"]
        owner = _key(thread, sample["turnId"])
        response = _key(sample["responseId"])
        counts = json.dumps(sample["usage"], separators=(",", ":")) if sample["usage"] is not None else None
        with self._lock:
            if self._unavailable:
                return  # A busy or broken observer must not stall every RPC event.
            try:
                with self._database() as db:
                    row = None if db is None else db.execute("""
                        SELECT r.owner, r.counts, r.conflict FROM turns t
                        LEFT JOIN responses r ON r.id=? WHERE t.id=?
                    """, (response, owner)).fetchone()
                    if row is not None:
                        previous, saved, conflict = row
                        if conflict or (previous == owner and (counts is None or counts == saved)):
                            return
                        # The read above owns no write lock. Recheck attribution
                        # after reserving the writer and resolve races in SQL.
                        _writer(db)
                        _record(db, owner, response, counts)
                        return
            except _ERRORS:
                self._unavailable = True
                return
            early = self._waiting.get(_key(thread))
            # Keep at most two distinct snapshots per response. This suffices
            # to quarantine a conflict even after the pending buffer fills.
            key = owner, response
            if early is not None and (key in early or len(early) < _MAX_PENDING):
                snapshots = early.setdefault(key, set())
                if counts is not None and len(snapshots) < 2:
                    snapshots.add(counts)

    def record_rollout(self, thread, turn, records):
        if not _valid_id(thread) or not _valid_id(turn) or self._unavailable:
            return
        owner = _key(thread, turn)
        try:
            # Never run a caller's iterator under the RPC lock or a transaction.
            if isinstance(records, RolloutSamples):
                if (thread, turn) != (records.thread, records.turn):
                    return
                batch = records
            else:
                batch = RolloutSamples(thread, turn)
                for event in records:
                    batch.add(event)
            samples = batch.samples
        except Exception:
            return  # A failed provider must not interrupt host work.
        if not samples:
            return
        with self._lock:
            if self._unavailable:
                return
            try:
                with self._database() as db:
                    if db is None or not db.execute("SELECT 1 FROM turns WHERE id=?", (owner,)).fetchone():
                        return
                    for response, snapshots in samples.items():
                        row = db.execute("SELECT owner, counts, conflict FROM responses WHERE id=?",
                                         (response,)).fetchone()
                        if row and (row[2] or (row[0] == owner and snapshots == {row[1]})):
                            continue
                        if not db.in_transaction:
                            _writer(db)
                            db.execute("CREATE TABLE IF NOT EXISTS rollout(id BLOB PRIMARY KEY) WITHOUT ROWID")
                        for counts in snapshots:
                            _record(db, owner, response, counts)
                        db.execute("INSERT OR IGNORE INTO rollout SELECT ? FROM turns WHERE id=?",
                                   (response, owner))
            except _ERRORS:
                self._unavailable = True

    def summary(self):
        with self._lock:
            return _empty("unavailable") if self._unavailable else usage_summary(self.directory)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path)
    print(json.dumps(usage_summary(parser.parse_args().run_dir), sort_keys=True))
