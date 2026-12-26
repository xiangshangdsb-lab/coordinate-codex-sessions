"""Exercise a wide join with near-limit original working replies and a cold replay.

Run in fresh processes. Peak RSS includes the Python fixture, decoding, and replay.
The default generates 127 independently checked replies, each over 150k characters.
The observer measures text crossing SQLite's row boundary, not disk or model usage.
"""
import argparse
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch

from measure_contention import io_counts, peak_rss
from measure_efficiency import require


def measure(folder, sources, observations):
    import auto
    import auto_run
    import board
    from test_research_reliability import Host, review, route, work

    aliases = "abcdefgh"
    names = [f"r{i:03d}" for i in range(sources)]
    routes = [route(name, assignee=aliases[i % len(aliases)]) for i, name in enumerate(names)]
    routes.append(route("join", names, assignee="h"))
    plan = auto.normalize(dict(goal="Check each source", acceptance="Preserve all evidence",
                               peers=[{"alias": a} for a in aliases], routes=routes), folder)
    visits = set()
    fingerprint = sha256()
    costs = dict(task_evidence_chars=0, submission_text_chars=0, largest_prompt_chars=0,
                 largest_answer_chars=0, turns=0, evidence_pairs=0)
    connect = board.connect

    def meter(cursor, values):
        row = sqlite3.Row(cursor, values)
        for field in row.keys():
            if field in ("evidence", "output") and isinstance(row[field], str):
                costs["task_evidence_chars" if field == "evidence" else "submission_text_chars"] += len(row[field])
        return row

    def instrument(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.row_factory = meter
        return db

    text = "x" * 11980

    def evidence(name):
        # Reserve reply space for the join's mandatory list of consumed inputs.
        count = max(1, observations - 1) if name == "join" else observations
        return [dict(reference=f"source/{name}/{k}", observation=f"{name}/{k}/{text}/{k}/{name}")
                for k in range(count)]

    def answer(task):
        ctx = task["context"]
        name = task["route"]["id"]
        key = (name, "submission" in ctx)
        require(key not in visits, "Duplicate action")
        visits.add(key)
        incoming = ctx["cross_route_context"]
        require(sorted(x["from_route"] for x in incoming) == (names if name == "join" else []), "Bad inputs")
        for source in incoming:
            original = source["from_route"]
            require(source["review_state"] == "accepted" and source["findings"] == text + original
                    and source["evidence"] == evidence(original), "Missing or damaged dependency")
            costs["evidence_pairs"] += 1
        value = dict(work(ctx, findings=text + name), evidence=evidence(name))
        if "submission" in ctx:
            require(ctx["submission"] == value, "Review received different evidence")
            return review(ctx)
        return value

    class Peer(Host):
        team_members = True
        supports_dispatch_events = True
        dispatch_event = None

        def run_turns(self, prompts, **options):
            replies = {}
            for thread, prompt in prompts.items():
                costs["turns"] += 1
                self.dispatch_event(thread, "sending", None)
                self.dispatch_event(thread, "started", f"turn-{costs['turns']}")
                costs["largest_prompt_chars"] = max(len(prompt), costs["largest_prompt_chars"])
                _, body = prompt.split("\n", 1)  # Drop the directory-specific request marker.
                fingerprint.update(body.encode("utf-8"))
                fingerprint.update(b"\0")
                reply = json.dumps(answer(json.loads(body.partition("Project task: ")[2])), ensure_ascii=False)
                costs["largest_answer_chars"] = max(len(reply), costs["largest_answer_chars"])
                self.dispatch_event(thread, "verified", reply)
                replies[thread] = reply
            return replies

        def find_turn(self, *args, **kwargs):
            raise AssertionError("Unexpected resume request")

    def run():
        return auto_run.run(plan, folder, Peer(answer), timeout_seconds=240, poll_interval=0)

    before = io_counts()
    start, cpu = time.perf_counter(), time.process_time()
    with patch.object(board, "connect", instrument):
        result = run()
        require(result["status"] == "completed", result["message"])
        again = run()
    elapsed, process = time.perf_counter() - start, time.process_time() - cpu
    after = io_counts()
    require(again["status"] == "completed" and again["discussion"] == result["discussion"]
            and again["routes"] == result["routes"], "Cold replay changed the result")
    require(len(result["routes"]) == sources + 1 and all(
        item["owner"] == item["assignee"] and item["owner"] != item["reviewer"]
        and item["attempt"] == 1 and item["submission"]["evidence"] == evidence(item["id"])
        for item in result["routes"]), "Invalid final evidence or participant")
    require(costs["turns"] == 2 * (sources + 1) and costs["evidence_pairs"] == 2 * sources, "Incomplete join")
    path = folder / "board.sqlite3"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        receipts = db.execute("SELECT d.output, r.answer_sha256 FROM dispatches d JOIN dispatch_delivery r "
                              "ON d.id=r.dispatch_id WHERE d.state='applied' AND d.sends=1 AND d.reply_format='R'")
        require(sum(sha256(body.encode()).digest() == digest for body, digest in receipts) == costs["turns"],
                "Missing verified output")
        require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
                and not db.execute("PRAGMA foreign_key_check").fetchall(), "Board damage")
    return dict(costs, synthetic=True, sources=sources, observations=observations,
                prompt_body_sha256=fingerprint.hexdigest(), elapsed_ms=round(1000 * elapsed, 3),
                cpu_ms=round(1000 * process, 3), peak_rss_bytes=peak_rss(), db_bytes=path.stat().st_size,
                linux_io={k: after[k] - before[k] for k in before.keys() & after.keys()})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--sources", type=int, default=127)
    parser.add_argument("--observations", type=int, default=12)
    args = parser.parse_args()
    if not 1 <= args.sources <= 127 or not 1 <= args.observations <= 12:
        parser.error("Use 1–127 sources with 1–12 observations")
    sys.path[:0] = [str(args.root.resolve() / folder) for folder in ("scripts", "tests")]
    with TemporaryDirectory() as tmp:
        print(json.dumps(measure(Path(tmp).resolve(), args.sources, args.observations), sort_keys=True))


if __name__ == "__main__":
    main()
