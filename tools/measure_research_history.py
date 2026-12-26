"""Measure local retry-history and revision-context reads on completed offline runs.

Use the same script with --root pointing at each source checkout. Two fixtures
produce two/four work attempts with formal revisions; a third adds 16 handoffs
one source at a time, producing successful rechecks of the same candidate.
Each main evidence text is 4096 characters unless --text-characters changes it.

Setup finishes before tracing. Reported characters crossed the SQLite/Python
boundary; allocations are the peak during one instrumented read. These are not
physical disk I/O, network/model tokens, process RSS or whole-run timing. All
history remains stored, and each result is checked against the complete history.
"""

import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import tracemalloc


def measure_read(runner, operation, task, stage, expected):
    metrics = Counter()
    columns = set()

    def authorize(action, table, column, *_):
        if action == sqlite3.SQLITE_READ and table == "dispatches":
            columns.add(column)
        return sqlite3.SQLITE_OK

    def count_rows(cursor, values):
        row = sqlite3.Row(cursor, values)
        metrics["returned_rows"] += 1
        metrics["returned_body_characters"] += sum(
            len(row[name]) for name in ("prompt", "output") if name in row.keys() and row[name] is not None)
        return row

    # Use a fresh read transaction and count rows returned by real SQLite.
    import auto_run
    with auto_run.transaction(runner.db, write=False) as conn:
        conn.set_authorizer(authorize)
        conn.row_factory = count_rows
        tracemalloc.start()
        try:
            actual = (runner.dispatch_history(conn, task, stage) if operation == "dispatch_history"
                      else runner.revision_context(conn, task))
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
    if operation == "dispatch_history":
        actual = [{key: row[key] for key in ("id", "state", "inputs", "error")} for row in actual]
    if actual != expected or (operation == "revision_context" and list(actual) != list(expected)):
        raise RuntimeError(f"{operation} changed the history contract")
    return {"operation": operation, **metrics, "peak_python_bytes": peak,
            "dispatch_columns_read": sorted(columns),
            "result_sha256": sha256(json.dumps(actual, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()}


def measure_fixture(attempts, sources, characters):
    import auto
    import auto_run
    from test_research_reliability import Host, review, route, work

    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder).resolve()
        routes = [route("target")]
        for index in range(sources):
            routes.append(route(f"source-{index:02}", ["target" if index == 0 else f"source-{index - 1:02}"]))
        plan = auto.normalize({"goal": "Compare", "acceptance": "Check complete evidence", "routes": routes}, path)

        def answer(item):
            name, context = item["route"]["id"], item["context"]
            if "submission" in context:
                verdict = "revise" if name == "target" and context["attempt"] < attempts else "accept"
                value = review(context, verdict=verdict, note="r" * characters)
                value["checks"][0]["evidence"] = "c" * characters
                return value
            value = work(context, findings="w" * characters, handoffs=("target",) if name != "target" else ())
            value["evidence"][0]["observation"] = "e" * characters
            for handoff in value["handoffs"]:
                handoff["observation"] = "h" * characters
            return value

        result = auto_run.run(plan, path, Host(answer), timeout_seconds=120, max_rounds=attempts)
        if result["status"] != "completed":
            raise RuntimeError(result["message"])
        runner = auto_run.Run(plan, path, Host(None), 60, attempts, 1)
        stage = "recheck" if sources else "review"
        with auto_run.transaction(runner.db, write=False) as conn:
            task = dict(conn.execute("SELECT id, attempt FROM tasks WHERE id = 'target'").fetchone())
            complete = conn.execute(
                "SELECT * FROM dispatches WHERE task_id = 'target' ORDER BY id DESC").fetchall()
            history = [row for row in reversed(complete) if row["attempt"] == task["attempt"] and row["stage"] == stage]
            expected_history = [{key: row[key] for key in ("id", "state", "inputs", "error")} for row in history]
            expected_context = {}
            for row in complete:
                if row["state"] == "applied" and row["stage"] not in expected_context:
                    value = json.loads(row["output"])
                    expected_context[row["stage"]] = runner.submission(value) if row["stage"] == "work" else value
            total_rows = conn.execute("SELECT count(*) FROM dispatches").fetchone()[0]
        expected_target_rows = attempts * 2 + sources
        if len(complete) != expected_target_rows or any(row["state"] != "applied" for row in complete):
            raise RuntimeError("The fixture did not preserve every target work/review/recheck")
        if len(history) != (sources or 1):
            raise RuntimeError("The fixture did not produce the expected same-candidate history")
        metadata = {"fixture": f"late_sources_{sources}" if sources else f"work_attempts_{attempts}",
                    "routes": len(routes), "text_characters": characters, "total_dispatch_rows": total_rows,
                    "target_applied_rows": len(complete), "history_rows": len(history),
                    "history_body_characters": sum(len(row["prompt"]) + len(row["output"]) for row in history),
                    "applied_output_characters": sum(len(row["output"]) for row in complete)}
        before = runner.db.read_bytes()
        readings = [measure_read(runner, "dispatch_history", task, stage, expected_history),
                    measure_read(runner, "revision_context", task, stage, expected_context)]
        if runner.db.read_bytes() != before:
            raise RuntimeError("Read-only measurements changed the saved history")
        return {**metadata, "readings": readings}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="Source checkout to measure")
    parser.add_argument("--text-characters", type=int, default=4096, help="Characters in each main evidence text")
    args = parser.parse_args()
    root = args.root.resolve()
    if not (root / "scripts" / "auto_run.py").is_file() or not (root / "tests" / "test_research_reliability.py").is_file():
        parser.error("--root must contain the research runner and test_research_reliability.py")
    if not 1 <= args.text_characters <= 12000:
        parser.error("--text-characters must be between 1 and 12000")
    sys.path[:0] = [str(root / "scripts"), str(root / "tests")]
    for attempts, sources in ((2, 0), (4, 0), (1, 16)):
        print(json.dumps(measure_fixture(attempts, sources, args.text_characters), sort_keys=True), flush=True)


if __name__ == "__main__":
    main()
