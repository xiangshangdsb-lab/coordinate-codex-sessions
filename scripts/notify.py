"""Queue a work-board notification and verify delivery through a receipt."""

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

from board import BoardError, connect, get_inbox, get_message, sender_envelope


def reserve_attempt(path, message_id, actor, retry):
    # An ACK or pause can arrive while this sender waits for another writer.
    # Use the same snapshot for eligibility, destination and reservation.
    with closing(connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        message = sender_envelope(db, message_id, actor)
        if message["ack_at"] is not None:
            return message, None
        if not message["thread_id"]:
            raise BoardError("thread_missing", "Recipient has no registered Codex thread.")
        if message["project_state"] != "active":
            raise BoardError("project_inactive", "Notifications require an active board.")
        db.execute(
            """CREATE TABLE IF NOT EXISTS notification_attempts(
                id INTEGER PRIMARY KEY,
                message_id INTEGER NOT NULL,
                started_at REAL NOT NULL,
                state TEXT NOT NULL,
                detail TEXT
            )"""
        )
        prior = db.execute(
            "SELECT * FROM notification_attempts WHERE message_id=? ORDER BY id DESC LIMIT 1",
            (message_id,),
        ).fetchone()
        now = time.time()
        if prior and (not retry or (prior["state"] == "sending" and now - prior["started_at"] < 90)):
            return message, None
        record = db.execute(
            "INSERT INTO notification_attempts(message_id, started_at, state) VALUES (?, ?, 'sending')",
            (message_id, now),
        )
        return message, record.lastrowid


def latest_attempt(path, message_id):
    with closing(connect(path, "ro")) as db:
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='notification_attempts'"
        ).fetchone() is None:
            return None
        row = db.execute(
            "SELECT * FROM notification_attempts WHERE message_id=? ORDER BY id DESC LIMIT 1",
            (message_id,),
        ).fetchone()
        return dict(row) if row else None


def receipt(path, actor, message_id, wait=0):
    deadline = time.monotonic() + wait
    while True:
        message = get_message(path, message_id, actor)
        remaining = deadline - time.monotonic()
        if message["ack_at"] is not None or remaining <= 0:
            return {
                "message_id": message_id,
                "recipient": message["recipient"],
                "ack_at": message["ack_at"],
                "notification": latest_attempt(path, message_id),
            }
        time.sleep(min(0.5, remaining))


def queue_message(args, message):
    envelope = json.dumps(
        {
            "board": str(args.db),
            "actor": message["recipient"],
            "message": args.message,
            "thread": message["thread_id"],
        },
        ensure_ascii=False,
    )
    prompt = (
        "Codex collaboration notification. If you are a participant in this board, use "
        "$codex-team to read your inbox, acknowledge this message after "
        "reading it, and continue the agreed work. Check your registered thread identity. "
        "Board coordinates: " + envelope
    )
    command = [args.cli, "queue", "--thread", message["thread_id"], "--message", prompt, "--resume"]
    if args.remote:
        command.extend(["--remote", args.remote])
    if args.remote_auth_token_env:
        command.extend(["--remote-auth-token-env", args.remote_auth_token_env])
    try:
        process = subprocess.run(
            command,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=args.timeout,
        )
    except subprocess.TimeoutExpired:
        return "unknown", "Codex queue timed out. Check the receipt before retrying."
    except OSError as exc:
        return "failed", str(exc)
    output = (process.stderr + "\n" + process.stdout).strip()[-2000:]
    if process.returncode:
        return "failed", output or "Codex queue returned exit code %s." % process.returncode
    return "queued", output


def send(args):
    message, attempt_id = reserve_attempt(args.db, args.message, args.actor, args.retry)
    if attempt_id is not None:
        state, detail = queue_message(args, message)
        with closing(connect(args.db)) as db, db:
            db.execute(
                "UPDATE notification_attempts SET state=?, detail=? WHERE id=?",
                (state, detail, attempt_id),
            )
    return receipt(args.db, args.actor, args.message, args.wait)


def wait_inbox(path, actor, seconds):
    deadline = time.monotonic() + seconds
    while True:
        inbox = get_inbox(path, actor, unread=True)
        remaining = deadline - time.monotonic()
        if inbox["messages"] or remaining <= 0:
            return inbox
        time.sleep(min(0.5, remaining))


def bounded_seconds(low, high):
    def parse(value):
        seconds = int(value)
        if not low <= seconds <= high:
            raise argparse.ArgumentTypeError("expected %s–%s seconds" % (low, high))
        return seconds

    return parse


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path, help="Absolute board database path")
    commands = parser.add_subparsers(dest="command", required=True)
    queue = commands.add_parser("send")
    queue.add_argument("--actor", required=True)
    queue.add_argument("--message", required=True, type=int)
    queue.add_argument("--cli", default="codex")
    queue.add_argument("--remote")
    queue.add_argument("--remote-auth-token-env")
    queue.add_argument("--timeout", type=bounded_seconds(1, 60), default=25)
    queue.add_argument("--wait", type=bounded_seconds(0, 45), default=0, help="Seconds to wait for ACK")
    queue.add_argument("--retry", action="store_true", help="Explicitly attempt another wake")
    check = commands.add_parser("receipt")
    check.add_argument("--actor", required=True)
    check.add_argument("--message", required=True, type=int)
    check.add_argument("--wait", type=bounded_seconds(0, 45), default=0)
    wait = commands.add_parser("wait")
    wait.add_argument("--actor", required=True)
    wait.add_argument("--seconds", type=bounded_seconds(0, 45), default=20)
    args = parser.parse_args()
    if not args.db.is_absolute() or not args.db.is_file():
        parser.error("--db must be the absolute path to an existing board")
    try:
        if args.command == "send":
            if args.remote_auth_token_env and not args.remote:
                parser.error("--remote-auth-token-env requires --remote")
            result = send(args)
        elif args.command == "receipt":
            result = receipt(args.db, args.actor, args.message, args.wait)
        else:
            result = wait_inbox(args.db, args.actor, args.seconds)
    except (BoardError, sqlite3.Error, OSError) as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1
    print(json.dumps(result))
    attempt = result.get("notification")
    if args.command == "send" and result["ack_at"] is None and attempt:
        return int(attempt["state"] in ("failed", "unknown"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
