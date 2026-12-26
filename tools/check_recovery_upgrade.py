"""Check cold recovery in both directions using the two generations of real ZIPs.

Each source-side COMMIT is interrupted in its own child. Resume in the other
version, replay in the original version and compare the persisted evidence.
"""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory

from check_dispatch_crashes import invoke, require
from check_upgrade import EDITIONS, MAIN, release


def extract(directory, name, version, current):
    root, _ = release(MAIN / "dist" / version / (name + ".zip"), directory / version, current)
    fixture = Path("tests/test_research_reliability.py")
    if not (root / fixture).exists():
        # Only the fixture for the simulated host. All runtime code is from the ZIP.
        (root / "tests").mkdir(exist_ok=True)
        shutil.copyfile(MAIN / fixture, root / fixture)
    return root


def receipts(folder):
    with closing(sqlite3.connect((folder / "board.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(dispatches)")}
        fmt = "d.reply_format" if "reply_format" in columns else "NULL"
        rows = db.execute(
            f"SELECT {fmt}, d.proof, d.output, r.answer_sha256, d.sends, r.confirmed, r.thread_id, r.turn_id "
            "FROM dispatches d JOIN dispatch_delivery r ON r.dispatch_id=d.id ORDER BY d.id"
        ).fetchall()
        require(len(rows) == 4, "Lost delivery")
        for tag, proof, text, digest, sends, phase, _, _ in rows:
            # A crash may leave only the ACK. History recovery does not fabricate a receipt.
            require(sends == 1 and ((phase == "verified" and digest and len(digest) == 32)
                                    or (phase == "started" and digest is None and proof == "T")),
                    "Inconsistent or repeated action")
            if tag is not None:
                require(tag == "R" and proof == "V" and sha256(text.encode()).digest() == digest,
                        "Retained answer differs from the confirmed reply")
        return rows


def exercise(source, restore, directory):
    directory.mkdir()
    count = invoke(source, directory, 0)
    require(count > 0, "No commit boundaries")
    for cut in range(1, count + 1):
        folder = directory / str(cut)
        folder.mkdir()
        invoke(source, folder, cut)
        invoke(restore, folder, 0)
        saved = receipts(folder)
        invoke(source, folder, 0)
        require(saved == receipts(folder), f"Replaying commit {cut} changed a receipt")
    return count


def main():
    with TemporaryDirectory(prefix="upgrade-recovery-") as tmp:
        directory = Path(tmp).resolve()
        for name, previous, current in EDITIONS:
            old = extract(directory, name, previous, False)
            new = extract(directory, name, current, True)
            for direction, source, restore in (("upgrade", old, new), ("downgrade", new, old)):
                cuts = exercise(source, restore, directory / (name + "-" + direction))
                print(json.dumps(dict(edition=name, direction=direction, hard_exits=cuts, resumes=cuts, replays=cuts)),
                      flush=True)


if __name__ == "__main__":
    main()
