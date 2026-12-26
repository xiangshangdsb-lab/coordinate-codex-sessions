"""Read observed raw host token counters for a run, without starting any project work.

Only rawResponse/completed identifies a single upstream completion. The separate
thread/tokenUsage/updated stream can cover many turns, include estimates or
repeat its last increment. Never turn it, arbitrary metadata, or text into usage.
"""
import argparse
from contextlib import closing, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import stat
from threading import Lock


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


def _key(*parts):
    return sha256(b"\0".join(s.encode("ascii") for s in parts)).digest()


@contextmanager
def _database(directory, *, write=False, create=False):
    path = Path(directory).absolute() / "usage.sqlite3"
    new = False
    try:
        info = path.lstat()
    except FileNotFoundError:
        if not create:
            yield None
            return
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        new = True
    else:
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Invalid usage file")
    mode = "rw" if write else "ro"
    with closing(sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, timeout=0.025)) as db, db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        if new:
            db.execute(f"PRAGMA application_id={_APPLICATION}")
            db.execute("CREATE TABLE turns(id BLOB PRIMARY KEY) WITHOUT ROWID")
            db.execute("CREATE TABLE responses(id BLOB PRIMARY KEY, owner BLOB NOT NULL, "
                       "counts TEXT, conflict INTEGER NOT NULL) WITHOUT ROWID")
        elif db.execute("PRAGMA application_id").fetchone()[0] != _APPLICATION:
            raise ValueError("Unknown usage file")
        yield db


def _record(db, owner, response, counts):
    # One response can only belong to one bound turn. Conflicts are sticky,
    # independent of arrival order. A missing sample never overrides a valid one.
    db.execute("""
        INSERT INTO responses(id, owner, counts, conflict) VALUES(?, ?, ?, 0)
        ON CONFLICT(id) DO UPDATE SET
            counts = coalesce(counts, excluded.counts),
            conflict = (conflict OR owner != excluded.owner OR
                        (counts IS NOT NULL AND excluded.counts IS NOT NULL AND counts != excluded.counts))
    """, (response, owner, counts))


def _empty(coverage="unknown"):
    return dict(source="rawResponse/completed", coverage=coverage, bound_turns=0,
                turns_with_usage=0, responses=0, unknown_responses=0, conflicts=0,
                tokens=dict.fromkeys(_FIELDS.values()))


def usage_summary(directory):
    """Read-only snapshot. Upstream coverage can never be inferred from a turn ending."""
    report = _empty()
    try:
        with _database(directory) as db:
            if db is None:
                return report
            bound = {row[0] for row in db.execute("SELECT id FROM turns")}
            report["bound_turns"] = len(bound)
            owners = set()
            totals = dict.fromkeys(_FIELDS.values(), 0)
            for owner, counts, conflict in db.execute("SELECT owner, counts, conflict FROM responses"):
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
                with _database(self.directory, write=True, create=True) as db:
                    db.execute("INSERT OR IGNORE INTO turns VALUES(?)", (owner,))
                    for (key, response), snapshots in pending.items():
                        if key == owner:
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
                with _database(self.directory, write=True) as db:
                    if db is not None and db.execute("SELECT 1 FROM turns WHERE id=?", (owner,)).fetchone():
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

    def summary(self):
        with self._lock:
            return _empty("unavailable") if self._unavailable else usage_summary(self.directory)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path)
    print(json.dumps(usage_summary(parser.parse_args().run_dir), sort_keys=True))
