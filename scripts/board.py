"""Transactional task board for cooperating Codex chats."""

import argparse
from contextlib import closing
import json
from pathlib import Path
import re
import secrets
import sqlite3
import sys
import time
from uuid import UUID


SCHEMA = """
CREATE TABLE IF NOT EXISTS project (
    id INTEGER PRIMARY KEY CHECK (id = 1), goal TEXT NOT NULL,
    acceptance TEXT NOT NULL, lead TEXT NOT NULL, state TEXT NOT NULL,
    created_at REAL NOT NULL, paused_at REAL, finished_at REAL,
    summary TEXT, evidence TEXT
);
CREATE TABLE IF NOT EXISTS participants (
    alias TEXT PRIMARY KEY, thread_id TEXT NOT NULL UNIQUE, joined_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY, question TEXT NOT NULL, deliverable TEXT NOT NULL,
    acceptance TEXT NOT NULL, assignee TEXT REFERENCES participants(alias),
    state TEXT NOT NULL, owner TEXT REFERENCES participants(alias),
    token TEXT, lease_until REAL, attempt INTEGER NOT NULL DEFAULT 0,
    checkpoint TEXT, blocked_note TEXT, result TEXT, evidence TEXT,
    reviewer TEXT REFERENCES participants(alias), review_note TEXT
);
CREATE TABLE IF NOT EXISTS dependencies (
    task_id TEXT NOT NULL REFERENCES tasks(id),
    prerequisite TEXT NOT NULL REFERENCES tasks(id),
    PRIMARY KEY (task_id, prerequisite)
);
CREATE TABLE IF NOT EXISTS resources (
    task_id TEXT NOT NULL REFERENCES tasks(id), name TEXT NOT NULL,
    PRIMARY KEY (task_id, name)
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY, sender TEXT NOT NULL REFERENCES participants(alias),
    recipient TEXT NOT NULL REFERENCES participants(alias), kind TEXT NOT NULL,
    body TEXT NOT NULL, task_id TEXT REFERENCES tasks(id),
    reply_to INTEGER REFERENCES messages(id), sent_at REAL NOT NULL, ack_at REAL
);
CREATE INDEX IF NOT EXISTS messages_recipient ON messages(recipient, id);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, at REAL NOT NULL, kind TEXT NOT NULL,
    actor TEXT, task_id TEXT, detail TEXT NOT NULL
);
"""

# Public snapshots and non-owner reads must never materialize lease tokens.
PUBLIC_TASK = ("id,question,deliverable,acceptance,assignee,state,owner,lease_until,attempt,"
               "checkpoint,blocked_note,result,evidence,reviewer,review_note")
TASK_FIELDS = PUBLIC_TASK.split(",")

DEFAULT_LEASE = 900
MESSAGE_KINDS = ("proposal", "question", "evidence", "decision", "review", "blocked")


class BoardError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def connect(path, mode="rw"):
    uri = Path(path).resolve().as_uri()
    conn = sqlite3.connect(f"{uri}?mode={mode}", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def begin_read(conn):
    """Pin a read-only snapshot before running any application query."""
    conn.execute("BEGIN")
    if hasattr(sqlite3, "SQLITE_BUSY"):
        _acquire(conn, conn.execute, "PRAGMA schema_version", 300, reader=True)


def begin_write(conn, schema=None, *, dispatch=False):
    """Acquire only. Optional schema is static, idempotent initialization DDL."""
    sql = "BEGIN IMMEDIATE"
    execute = conn.execute
    if schema is not None:
        sql += ";\n" + schema
        execute = conn.executescript
    # A serialized runner needs a sequence of independently durable receipts.
    # Limit long acquisition stalls under continuous message traffic. Leave
    # the original deadline, schema setup and ordinary writers alone.
    _acquire(conn, execute, sql, 300 if dispatch and schema is None else 2000)


def _acquire(conn, execute, sql, step, *, reader=False):
    budget = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    if budget <= step or not hasattr(sqlite3, "SQLITE_BUSY"):
        execute(sql)
        return
    # Under sustained traffic the native backoff can repeatedly miss short
    # openings. Poll more often only after a long wait, within the same budget.
    deadline = time.monotonic() + budget / 1000
    poll = 3
    try:
        conn.execute(f"PRAGMA busy_timeout={step}")
        while True:
            try:
                cursor = execute(sql)
                if reader:
                    cursor.fetchone()
                return
            except sqlite3.OperationalError as exc:
                if conn.in_transaction != reader or getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY:
                    raise
                remaining = int((deadline - time.monotonic()) * 1000)
                if remaining < 1:
                    raise
                if step != min(poll, remaining):
                    step = min(poll, remaining)
                    conn.execute(f"PRAGMA busy_timeout={step}")
    finally:
        conn.execute(f"PRAGMA busy_timeout={budget}")


def event(conn, kind, actor=None, task_id=None, **detail):
    conn.execute(
        "INSERT INTO events(at, kind, actor, task_id, detail) VALUES (?, ?, ?, ?, ?)",
        (time.time(), kind, actor, task_id, json.dumps(detail, ensure_ascii=False)),
    )


def project(conn):
    row = conn.execute("SELECT * FROM project WHERE id = 1").fetchone()
    if row is None:
        raise BoardError("board_missing", "Initialize the board first")
    return dict(row)


def participant(conn, alias):
    row = conn.execute("SELECT * FROM participants WHERE alias = ?", (alias,)).fetchone()
    if row is None:
        raise BoardError("unknown_actor", f"Participant {alias} has not joined")
    return dict(row)


def require_task(conn, task_id):
    if conn.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,)).fetchone() is None:
        raise BoardError("unknown_task", f"Task {task_id} does not exist")


def task(conn, task_id, include_token=False):
    fields = "*" if include_token else PUBLIC_TASK
    row = conn.execute(f"SELECT {fields} FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None:
        raise BoardError("unknown_task", f"Task {task_id} does not exist")
    result = dict(row)
    result["depends"] = [
        row[0] for row in conn.execute(
            "SELECT prerequisite FROM dependencies WHERE task_id = ? ORDER BY prerequisite",
            (task_id,),
        )
    ]
    result["resources"] = [
        row[0] for row in conn.execute(
            "SELECT name FROM resources WHERE task_id = ? ORDER BY name", (task_id,)
        )
    ]
    return result


def message(conn, message_id):
    row = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
    if row is None:
        raise BoardError("unknown_message", f"Message {message_id} does not exist")
    return dict(row)


def require_lead(conn, actor):
    participant(conn, actor)
    current = project(conn)
    if actor != current["lead"]:
        raise BoardError("lead_required", "Only the project's lead can run this command")
    return current


def require_active(conn, actor):
    participant(conn, actor)
    current = project(conn)
    if current["state"] != "active":
        raise BoardError("project_inactive", f"Project is {current['state']}")


def init(conn, args):
    row = conn.execute("SELECT * FROM project WHERE id = 1").fetchone()
    if row is not None:
        if (row["goal"], row["acceptance"], row["lead"]) == (args.goal, args.acceptance, args.lead):
            return dict(row)
        raise BoardError("board_exists", "A different project already exists at this path")
    conn.execute(
        "INSERT INTO project(id, goal, acceptance, lead, state, created_at) "
        "VALUES (1, ?, ?, ?, 'active', ?)",
        (args.goal, args.acceptance, args.lead, time.time()),
    )
    event(conn, "init", args.lead)
    return project(conn)


def join(conn, args):
    current = project(conn)
    row = conn.execute("SELECT * FROM participants WHERE alias = ?", (args.actor,)).fetchone()
    if row is not None:
        if row["thread_id"] == args.thread:
            return dict(row)
        raise BoardError("actor_bound", f"Participant {args.actor} is already bound to a chat")
    if current["state"] == "finished":
        raise BoardError("project_inactive", "Project is finished")
    if conn.execute("SELECT 1 FROM participants WHERE thread_id = ?", (args.thread,)).fetchone():
        raise BoardError("thread_bound", "That chat is already registered under another alias")
    conn.execute("INSERT INTO participants VALUES (?, ?, ?)", (args.actor, args.thread, time.time()))
    event(conn, "join", args.actor, thread_id=args.thread)
    return participant(conn, args.actor)


def add(conn, args):
    require_active(conn, args.actor)
    if args.assignee:
        participant(conn, args.assignee)
    if conn.execute("SELECT 1 FROM tasks WHERE id = ?", (args.id,)).fetchone():
        raise BoardError("task_exists", f"Task {args.id} already exists")
    for prerequisite in set(args.depends):
        require_task(conn, prerequisite)
    conn.execute(
        "INSERT INTO tasks(id, question, deliverable, acceptance, assignee, state) "
        "VALUES (?, ?, ?, ?, ?, 'ready')",
        (args.id, args.question, args.deliverable, args.acceptance, args.assignee),
    )
    conn.executemany("INSERT INTO dependencies VALUES (?, ?)", ((args.id, item) for item in set(args.depends)))
    conn.executemany("INSERT INTO resources VALUES (?, ?)", ((args.id, item) for item in set(args.resource)))
    event(conn, "add", args.actor, args.id)
    return task(conn, args.id)


def claim(conn, args):
    require_active(conn, args.actor)
    if args.task is not None:
        require_task(conn, args.task)
    now = time.time()
    expired = conn.execute(
        "SELECT id, owner, attempt FROM tasks WHERE state = 'active' AND lease_until <= ?", (now,)
    ).fetchall()
    for row in expired:
        event(conn, "lease_expired", row["owner"], row["id"], attempt=row["attempt"])
    conn.execute(
        "UPDATE tasks SET state = 'ready', owner = NULL, token = NULL, lease_until = NULL "
        "WHERE state = 'active' AND lease_until <= ?", (now,),
    )
    # A nullable OR filter turns a named claim into a full scan on SQLite.
    named = args.task is not None
    predicate = "AND candidate.id = ?" if named else ""
    row = conn.execute(
        f"""
        SELECT candidate.id FROM tasks AS candidate
        WHERE candidate.state = 'ready'
          {predicate}
          AND (candidate.assignee IS NULL OR candidate.assignee = ?)
          AND NOT EXISTS (
              SELECT 1 FROM dependencies AS d JOIN tasks AS p ON p.id = d.prerequisite
              WHERE d.task_id = candidate.id AND p.state <> 'accepted'
          )
          AND NOT EXISTS (
              SELECT 1 FROM resources AS requested
              JOIN resources AS occupied ON occupied.name = requested.name
              JOIN tasks AS t ON t.id = occupied.task_id
              WHERE requested.task_id = candidate.id AND t.state = 'active'
          )
        ORDER BY candidate.rowid LIMIT 1
        """,
        (args.task, args.actor) if named else (args.actor,),
    ).fetchone()
    if row is None:
        if args.task is not None:
            raise BoardError("task_unavailable", f"Task {args.task} is unavailable for {args.actor}")
        return {"task": None}
    task_id = row["id"]
    conn.execute(
        "UPDATE tasks SET state = 'active', owner = ?, token = ?, lease_until = ?, attempt = attempt + 1 "
        "WHERE id = ?", (args.actor, secrets.token_hex(16), now + args.lease_seconds, task_id),
    )
    claimed = task(conn, task_id, include_token=True)
    event(conn, "claim", args.actor, task_id, attempt=claimed["attempt"], lease_until=claimed["lease_until"])
    return claimed


def require_lease(conn, args):
    require_active(conn, args.actor)
    row = task(conn, args.task, include_token=True)
    if (
        row["state"] != "active" or row["owner"] != args.actor or row["token"] != args.token
        or row["lease_until"] <= time.time()
    ):
        raise BoardError("stale_lease", "Task ownership or lease token is no longer current")
    return row


def checkpoint(conn, args):
    row = require_lease(conn, args)
    lease_until = max(row["lease_until"], time.time() + args.lease_seconds)
    conn.execute(
        "UPDATE tasks SET checkpoint = ?, lease_until = ? WHERE id = ?", (args.note, lease_until, args.task)
    )
    event(conn, "checkpoint", args.actor, args.task, note=args.note, lease_until=lease_until)
    return task(conn, args.task)


def submit(conn, args):
    require_lease(conn, args)
    conn.execute(
        "UPDATE tasks SET state = 'review', token = NULL, lease_until = NULL, result = ?, evidence = ?, "
        "reviewer = NULL, review_note = NULL WHERE id = ?",
        (args.result, args.evidence, args.task),
    )
    event(conn, "submit", args.actor, args.task, result=args.result, evidence=args.evidence)
    return task(conn, args.task)


def review(conn, args):
    require_active(conn, args.actor)
    row = task(conn, args.task)
    if row["state"] != "review":
        raise BoardError("task_not_in_review", "Task is unavailable for review")
    if args.attempt is not None and row["attempt"] != args.attempt:
        raise BoardError("stale_review", "Review the current submission before recording a verdict")
    if row["owner"] == args.actor:
        raise BoardError("self_review", "A different participant must review this task")
    state, owner = ("accepted", row["owner"]) if args.verdict == "accept" else ("ready", None)
    conn.execute(
        "UPDATE tasks SET state = ?, owner = ?, reviewer = ?, review_note = ? WHERE id = ?",
        (state, owner, args.actor, args.note, args.task),
    )
    event(conn, "review", args.actor, args.task,
          verdict=args.verdict, note=args.note, owner=row["owner"], attempt=row["attempt"])
    return task(conn, args.task)


def block(conn, args):
    require_lease(conn, args)
    conn.execute(
        "UPDATE tasks SET state = 'blocked', owner = NULL, token = NULL, lease_until = NULL, "
        "blocked_note = ? WHERE id = ?", (args.note, args.task),
    )
    event(conn, "block", args.actor, args.task, note=args.note)
    return task(conn, args.task)


def unblock(conn, args):
    require_active(conn, args.actor)
    require_lead(conn, args.actor)
    if task(conn, args.task)["state"] != "blocked":
        raise BoardError("task_not_blocked", "Only a blocked task can be unblocked")
    conn.execute("UPDATE tasks SET state = 'ready', blocked_note = NULL WHERE id = ?", (args.task,))
    event(conn, "unblock", args.actor, args.task, note=args.note)
    return task(conn, args.task)


def tell(conn, args):
    participant(conn, args.actor)
    participant(conn, args.to)
    if args.actor == args.to:
        raise BoardError("self_message", "Send the message to a different participant")
    if args.task is not None:
        require_task(conn, args.task)
    if args.reply_to is not None:
        parent = message(conn, args.reply_to)
        if {parent["sender"], parent["recipient"]} != {args.actor, args.to}:
            raise BoardError("invalid_reply", "The original message belongs to other participants")
    cursor = conn.execute(
        "INSERT INTO messages(sender, recipient, kind, body, task_id, reply_to, sent_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (args.actor, args.to, args.kind, args.body, args.task, args.reply_to, time.time()),
    )
    event(conn, "tell", args.actor, args.task, message_id=cursor.lastrowid, recipient=args.to)
    return message(conn, cursor.lastrowid)


def inbox(conn, actor, unread=False):
    participant(conn, actor)
    rows = conn.execute(
        "SELECT * FROM messages WHERE recipient = ? AND (? = 0 OR ack_at IS NULL) ORDER BY id",
        (actor, unread),
    )
    return {"messages": [dict(row) for row in rows]}


def ack(conn, args):
    participant(conn, args.actor)
    row = message(conn, args.message)
    if row["recipient"] != args.actor:
        raise BoardError("recipient_required", "Only the message recipient can acknowledge it")
    if row["ack_at"] is None:
        conn.execute("UPDATE messages SET ack_at = ? WHERE id = ?", (time.time(), args.message))
        event(conn, "ack", args.actor, row["task_id"], message_id=args.message)
    return message(conn, args.message)


def status(conn, _args, *, include_events=True):
    current = project(conn)
    participants = [dict(row) for row in conn.execute("SELECT * FROM participants ORDER BY alias")]
    tasks = {}
    for row in conn.execute(f"SELECT {PUBLIC_TASK} FROM tasks ORDER BY rowid"):
        record = dict(zip(TASK_FIELDS, row))
        record["depends"] = []
        record["resources"] = []
        tasks[record["id"]] = record
    for task_id, prerequisite in conn.execute(
            "SELECT task_id, prerequisite FROM dependencies ORDER BY task_id, prerequisite"):
        tasks[task_id]["depends"].append(prerequisite)
    for task_id, name in conn.execute("SELECT task_id, name FROM resources ORDER BY task_id, name"):
        tasks[task_id]["resources"].append(name)
    events = []
    if include_events:
        for row in conn.execute("SELECT * FROM events ORDER BY id"):
            record = dict(row)
            record["detail"] = json.loads(record["detail"])
            events.append(record)
    return {"project": current, "participants": participants, "tasks": list(tasks.values()), "events": events}


def stop(conn, args):
    current = require_lead(conn, args.actor)
    if current["state"] == "paused":
        return current
    if current["state"] != "active":
        raise BoardError("project_inactive", "Project is finished")
    conn.execute("UPDATE project SET state = 'paused', paused_at = ? WHERE id = 1", (time.time(),))
    event(conn, "stop", args.actor)
    return project(conn)


def resume(conn, args):
    current = require_lead(conn, args.actor)
    if current["state"] == "active":
        return current
    if current["state"] != "paused":
        raise BoardError("project_inactive", "Project is finished")
    paused_at = current["paused_at"]
    conn.execute(
        "UPDATE tasks SET lease_until = lease_until + ? WHERE state = 'active' AND lease_until > ?",
        (max(0, time.time() - paused_at), paused_at),
    )
    conn.execute("UPDATE project SET state = 'active', paused_at = NULL WHERE id = 1")
    event(conn, "resume", args.actor)
    return project(conn)


def finish(conn, args):
    current = require_lead(conn, args.actor)
    if current["state"] == "finished" and (current["summary"], current["evidence"]) == (args.summary, args.evidence):
        return current
    require_active(conn, args.actor)
    counts = conn.execute("SELECT COUNT(*), COUNT(CASE WHEN state = 'accepted' THEN 1 END) FROM tasks").fetchone()
    if counts[0] == 0 or counts[0] != counts[1]:
        raise BoardError("unfinished_tasks", f"{counts[1]} of {counts[0]} tasks are accepted")
    conn.execute(
        "UPDATE project SET state = 'finished', finished_at = ?, summary = ?, evidence = ? WHERE id = 1",
        (time.time(), args.summary, args.evidence),
    )
    event(conn, "finish", args.actor)
    return project(conn)


def sender_envelope(conn, message_id, actor):
    """Read the sender, recipient binding and board state in the caller's transaction."""
    participant(conn, actor)
    record = message(conn, message_id)
    if record["sender"] != actor:
        raise BoardError("sender_required", "Only the message sender can notify its recipient")
    record["thread_id"] = participant(conn, record["recipient"])["thread_id"]
    record["project_state"] = project(conn)["state"]
    return record


def get_message(db, message_id, actor):
    with closing(connect(db, "ro")) as conn, conn:
        begin_read(conn)
        return sender_envelope(conn, message_id, actor)


def get_inbox(db, actor, unread=False):
    """Read a participant's inbox without marking any message acknowledged."""
    with closing(connect(db, "ro")) as conn, conn:
        begin_read(conn)
        return inbox(conn, actor, unread)


# Keep these projections explicit, including on databases with additional columns.
_PAGE_SOURCES = {
    "project": ("project", "id", "id,goal,acceptance,lead,state,created_at,paused_at,finished_at,summary,evidence"),
    "participants": ("participants", "alias", "alias,thread_id,joined_at"),
    "tasks": ("tasks", "id", PUBLIC_TASK),
    "events": ("events", "id", "id,at,kind,actor,task_id,detail"),
    "inbox": ("messages", "id", "id,sender,recipient,kind,body,task_id,reply_to,sent_at,ack_at"),
}


_PAGE_BYTES = 1024 * 1024


def _checked_object(pairs):
    value = dict(pairs)
    if len(value) != len(pairs) or "token" in value:
        raise ValueError("Invalid event fields")
    return value


def _too_large():
    return BoardError("page_too_large", "Record exceeds the page budget. Use the original full read")


def _related(conn, item):
    size = 0
    for field, sql in (
        ("depends", "SELECT prerequisite FROM dependencies WHERE task_id=? ORDER BY prerequisite"),
        ("resources", "SELECT name FROM resources WHERE task_id=? ORDER BY name"),
    ):
        item[field] = []
        for value, in conn.execute(sql, (item["id"],)):
            size += 2 + len(json.dumps(value))
            if size > _PAGE_BYTES:
                raise _too_large()
            item[field].append(value)


def _scope(section, actor):
    if section == "inbox":
        return "recipient = ?", [actor]
    return "1", []


def _check_key(section, item):
    if section in ("tasks", "participants") and not (isinstance(item, str) and 1 <= len(item) <= 64):
        raise ValueError("Invalid primary key")


def _last_key(conn, section, actor):
    table, key, _ = _PAGE_SOURCES[section]
    where, values = _scope(section, actor)
    # SQLite allows NULL in a non-integer PRIMARY KEY. A keyset would silently skip it.
    if section in ("tasks", "participants") and conn.execute(
            f"SELECT 1 FROM {table} WHERE {key} IS NULL LIMIT 1").fetchone():
        raise ValueError("Missing primary key")
    last = conn.execute(f"SELECT MAX({key}) FROM {table} WHERE {where}", values).fetchone()[0]
    if last is not None:
        _check_key(section, last)
    return last


def _event_detail(raw, kind, decode):
    if not isinstance(raw, str):
        raise ValueError("Invalid detail encoding")
    detail = decode(raw)
    if not isinstance(detail, dict):
        raise ValueError("Invalid event")
    # SQLite TEXT was already decoded as strict UTF-8. Only a JSON escape
    # could introduce a lone surrogate. Validate decoded keys AND values in
    # that case, including nested ones. The runner can archive a peer string
    # interrupted mid-pair, but no other field receives that exception.
    if "\\u" in raw and re.search(r"\\u[dD][89a-fA-F]", raw):
        checked = detail
        if kind == "unverified_peer_reply" and isinstance(detail.get("text"), str):
            checked = {k: v for k, v in detail.items() if k != "text"}
        json.dumps(checked, ensure_ascii=False).encode("utf-8")
    return detail


def _chunk(conn, section, cutoff, after, actor, task, unread, reverse, limit, encode, decode, lines):
    if cutoff is None:
        return [], None, False
    table, key, fields = _PAGE_SOURCES[section]
    scope, scope_values = _scope(section, actor)
    where = f"{scope} AND {key} <= ?"
    values = [*scope_values, cutoff]
    if after is not None:
        where += f" AND {key} {'<' if reverse else '>'} ?"
        values.append(after)
    order = "DESC" if reverse else "ASC"
    matches, filters = "1", []
    if task is not None:
        matches += " AND task_id = ?"
        filters.append(task)
    if unread:
        matches += " AND ack_at IS NULL"
    # Bound sparse filters too. Only read the bodies of matching rows.
    keys = []
    through = after
    more = False
    for index, (item, keep) in enumerate(conn.execute(
            f"SELECT {key}, {matches} FROM {table} WHERE {where} ORDER BY {key} {order} LIMIT 513",
            [*filters, *values])):
        if index == 512 or len(keys) == limit:
            more = True
            break
        _check_key(section, item)
        through = item
        if keep:
            keys.append(item)
    if not keys:
        return [], through, more
    # Keep the recipient restriction on both queries. For an unfiltered
    # window the endpoints select exactly the same keys in this transaction.
    # Sparse reads still look up only the records selected by the first pass.
    if task is None and not unread:
        selected = f"{key} BETWEEN ? AND ?"
        params = (keys[-1], keys[0]) if reverse else (keys[0], keys[-1])
    else:
        selected = f"{key} IN ({','.join('?' for _ in keys)})"
        params = keys
    names = fields.split(",")
    size = 2  # ASCII JSON list, including brackets. Never split a record.
    items = []
    for row in conn.execute(
            f"SELECT {fields} FROM {table} WHERE {scope} AND {selected} ORDER BY {key} {order}",
            [*scope_values, *params]):
        item = dict(zip(names, row))
        if item[key] != keys[len(items)]:
            raise BoardError("page_corrupt", "Page keys do not match the selected rows")
        if section == "events":
            item["detail"] = _event_detail(item["detail"], item["kind"], decode)
        elif section == "inbox" and not isinstance(item["body"], str):
            raise ValueError("Invalid message")
        elif section == "tasks":
            _related(conn, item)
        # Measure the exact ASCII that the JSONL consumer will receive.
        encoded = encode(item)
        size += len(encoded) + (2 if items else 0)
        if size > _PAGE_BYTES:
            if not items:
                raise _too_large()
            return items, keys[len(items) - 1], True
        items.append(encoded if lines else item)
    if len(items) != len(keys):
        raise BoardError("page_corrupt", "Page is missing selected rows")
    return items, through, more


def _identity(path):
    info = path.stat()
    return (info.st_dev, info.st_ino), info.st_size, info.st_mtime_ns, info.st_ctime_ns


def read_pages(db, view, *, actor=None, task=None, unread=False, limit=64, reverse=False):
    """Stream a checked read. Discard the whole prefix on error or missing final page.

    The continuation is private to this generator. SQLite data_version is only
    comparable on the same open connection. Never hold a transaction at yield.
    """
    yield from _checked_pages(db, view, False, actor=actor, task=task, unread=unread, limit=limit, reverse=reverse)


def read_page_lines(db, view, **options):
    """Yield the same checked pages as ASCII JSON strings, without line terminators."""
    yield from _checked_pages(db, view, True, **options)


def _checked_pages(db, view, lines, *, actor=None, task=None, unread=False, limit=64, reverse=False):
    if (view not in ("events", "inbox", "tasks", "snapshot") or (view == "inbox") != (actor is not None)
            or (unread and view != "inbox") or (task is not None and view not in ("inbox", "events"))
            or type(reverse) is not bool or type(unread) is not bool
            or type(limit) is not int or not 1 <= limit <= 256):
        raise BoardError("usage", "Check the view, actor, filters and page size (1 to 256)")
    sections = ("project", "participants", "tasks", "events") if view == "snapshot" else (view,)
    for name in (actor, task):
        if name is not None and (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", name)):
            raise BoardError("usage", "Invalid actor or task identifier")
    try:
        yield from _read_pages(db, view, sections, actor, task, unread, limit, reverse, lines)
    except (ValueError, RecursionError, TypeError, IndexError):
        raise BoardError("page_corrupt", "Invalid page data. Discard the incomplete read") from None
    except sqlite3.DataError:
        raise _too_large() from None
    except (OSError, sqlite3.Error):
        raise BoardError("page_database", "Cannot read board. Discard all pages and check the database") from None


def _read_pages(db, view, sections, actor, task, unread, limit, reverse, lines):
    encode = json.JSONEncoder(allow_nan=False).encode
    decode = json.JSONDecoder(object_pairs_hook=_checked_object).decode
    source = Path(db).absolute()
    path = source.resolve()
    file_id = _identity(path)[0]
    generation = None
    sequence = 0
    with closing(connect(path, "ro")) as conn:
        if not hasattr(conn, "setlimit"):
            raise BoardError("page_unsupported", "Bounded reads require Python 3.11+. Use the full read")
        conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 2 * _PAGE_BYTES)
        for section in sections:
            after = None
            while True:
                with conn:
                    begin_read(conn)
                    # A replacement can share SQLite's header change counter.
                    # Capture metadata *after* acquiring the snapshot so that
                    # ordinary writes before the first page remain permissible.
                    stamp = _identity(source)
                    current = stamp, conn.execute("PRAGMA data_version").fetchone()[0]
                    if stamp[0] != file_id or (generation is not None and current != generation):
                        raise BoardError("page_invalidated", "Board changed. Discard all pages and read again")
                    if generation is None:
                        generation = current
                        if actor is not None and not conn.execute(
                                "SELECT 1 FROM participants WHERE alias=?", (actor,)).fetchone():
                            raise BoardError("unknown_actor", "Participant has not joined")
                        if not conn.execute("SELECT 1 FROM project WHERE id=1").fetchone():
                            raise BoardError("board_missing", "Initialize the board first")
                        bounds = {kind: _last_key(conn, kind, actor) for kind in sections}
                    items, through, more = _chunk(conn, section, bounds[section], after,
                                                  actor, task, unread, reverse, limit, encode, decode, lines)
                    if _identity(source) != stamp:
                        raise BoardError("page_invalidated", "Board replaced. Discard all pages and read again")
                sequence += 1
                header = dict(view=view, section=section, sequence=sequence, reverse=reverse, actor=actor,
                              task=task, unread=unread, cutoff=bounds[section], after=after, through=through,
                              more=more or section != sections[-1])
                if lines:
                    # Only join whole, already validated JSON values. Never splice database text.
                    yield json.dumps(header)[:-1] + ', "items": [' + ", ".join(items) + "]}"
                else:
                    header["items"] = items
                    yield header
                if not more:
                    break
                after = through


def read_page(db, view, **options):
    """Read just the first window. Pass reverse=True for newest IDs first."""
    with closing(read_pages(db, view, **options)) as pages:
        return next(pages)


class ArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise BoardError("usage", message)


def nonempty(value):
    if not value.strip():
        raise argparse.ArgumentTypeError("Value must contain non-whitespace text")
    return value


def identifier(value):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", value):
        raise argparse.ArgumentTypeError("Use 1–64 letters, digits, underscores or hyphens, beginning with a letter or digit")
    return value


def canonical_uuid(value):
    try:
        parsed = UUID(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Use a canonical Codex chat UUID") from exc
    if str(parsed) != value or not parsed.int:
        raise argparse.ArgumentTypeError("Use a canonical lowercase nonzero Codex chat UUID")
    return value


def positive_int(value):
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Use a positive integer") from exc
    if not 1 <= parsed <= 2**63 - 1:
        raise argparse.ArgumentTypeError("Use a positive integer in the SQLite integer range")
    return parsed


def parse(argv):
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path, help="Path to the shared SQLite database")
    subparsers = parser.add_subparsers(dest="command", required=True)

    def command(action, *, actor=True, text=(), ids=(), optional_ids=()):
        sub = subparsers.add_parser(action.__name__)
        sub.set_defaults(action=action)
        if actor:
            sub.add_argument("--actor", required=True, type=identifier)
        for field in text:
            sub.add_argument(f"--{field}", required=True, type=nonempty)
        for field in ids:
            sub.add_argument(f"--{field}", required=True, type=identifier)
        for field in optional_ids:
            sub.add_argument(f"--{field}", type=identifier)
        return sub

    command(init, actor=False, text=("goal", "acceptance"), ids=("lead",))
    command(join).add_argument("--thread", required=True, type=canonical_uuid)
    add_parser = command(add, text=("question", "deliverable", "acceptance"), ids=("id",), optional_ids=("assignee",))
    add_parser.add_argument("--depends", action="append", default=[], type=identifier)
    add_parser.add_argument("--resource", action="append", default=[], type=lambda value: nonempty(value).strip().casefold())
    claim_parser = command(claim, optional_ids=("task",))
    checkpoint_parser = command(checkpoint, text=("token", "note"), ids=("task",))
    for sub in (claim_parser, checkpoint_parser):
        sub.add_argument("--lease-seconds", type=positive_int, default=DEFAULT_LEASE)
    command(submit, text=("token", "result", "evidence"), ids=("task",))
    review_parser = command(review, text=("note",), ids=("task",))
    review_parser.add_argument("--verdict", choices=("accept", "revise"), required=True)
    review_parser.add_argument("--attempt", type=positive_int, help="Reject the verdict if the submitted attempt has changed")
    command(block, text=("token", "note"), ids=("task",))
    command(unblock, text=("note",), ids=("task",))
    tell_parser = command(tell, text=("body",), ids=("to",), optional_ids=("task",))
    tell_parser.add_argument("--kind", choices=MESSAGE_KINDS, required=True)
    tell_parser.add_argument("--reply-to", type=positive_int)
    command(inbox).add_argument("--unread", action="store_true")
    command(ack).add_argument("--message", required=True, type=positive_int)
    page = subparsers.add_parser("page", help="Read a bounded window or stream a checked sequence")
    page.add_argument("view", choices=("events", "tasks", "inbox", "snapshot"))
    page.add_argument("--actor", type=identifier, help="Required recipient for inbox only")
    page.add_argument("--task", type=identifier, help="Filter events or inbox by task")
    page.add_argument("--unread", action="store_true", help="Unread inbox only, never marks read")
    page.add_argument("--limit", type=positive_int, default=64, help="Maximum records per page (1-256)")
    page.add_argument("--reverse", action="store_true", help="Descending keys, including newest events first")
    page.add_argument("--stream", action="store_true",
                      help="One JSON object per line. Discard all lines on error or missing final page")
    command(status, actor=False)
    command(stop)
    command(resume)
    command(finish, text=("summary", "evidence"))
    return parser.parse_args(argv)


def run(args, *, json_lines=False):
    if args.command == "page":
        stream = read_page_lines if json_lines else read_pages
        read = stream if args.stream else read_page
        return read(args.db, args.view, actor=args.actor, task=args.task, unread=args.unread,
                    limit=args.limit, reverse=args.reverse)
    if args.command == "inbox":
        return get_inbox(args.db, args.actor, args.unread)
    if args.command == "status":
        with closing(connect(args.db, "ro")) as conn, conn:
            begin_read(conn)
            return status(conn, args)
    with closing(connect(args.db, "rwc" if args.command == "init" else "rw")) as conn, conn:
        if args.command == "init":
            begin_write(conn, SCHEMA)
        else:
            begin_write(conn)
            project(conn)
        return args.action(conn, args)


def main(argv=None):
    try:
        args = parse(argv)
        result = run(args, json_lines=True)
        if args.command == "page" and args.stream:
            with closing(result) as pages:
                for line in pages:
                    print(line, flush=True)
            return 0
    except BoardError as exc:
        error = {"error": exc.code, "message": str(exc)}
        if exc.code.startswith("page_"):
            error["discard"] = True
        print(json.dumps(error), file=sys.stderr)
        return 1
    except sqlite3.Error as exc:
        print(json.dumps({"error": "database", "message": str(exc)}), file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
