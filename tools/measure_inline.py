"""Measure the actual turn/start frames on a local pipe, without starting a model.

The original mixed probe still checks the DAG and the answers. An independent
receiver reconstructs each logical record using only that same input frame.
"""
import argparse
import json
import os
from pathlib import Path
from statistics import median
import subprocess
import sys
from threading import Thread
from types import SimpleNamespace

import measure_efficiency as base
import measure_mixed as mixed
from measure_efficiency import require

NOTE = "In input evidence, findings_and_observation is both the full finding and the full observation for that reference. Check it independently."


def expand(text, stats):
    header, sep, data = text.partition("Project task: ")
    require(sep, "Missing project")
    task = json.loads(data)
    ctx = task["context"]
    copies = 0
    for row in ctx["cross_route_context"] + ([ctx["submission"]] if "submission" in ctx else []):
        for item in row.get("evidence", []):
            if "findings_and_observation" in item:
                require("findings" not in row and len(row["evidence"]) == 1 and
                        set(item) == {"reference", "findings_and_observation"}, "Ambiguous evidence")
                row["findings"] = item["observation"] = item.pop("findings_and_observation")
                copies += 1
    require(header.split("\n").count(NOTE) == int(bool(copies)), "Missing or unexpected evidence legend")
    stats["joint_fields"] += copies
    return header.replace(NOTE + "\n", "") + sep + base.auto.encode(task)


def exercise(folder, traffic, raw, driver, fixture, counts, mode):
    logical = base.Traffic()
    rpc = driver(folder, codex=sys.executable, team_members=True, register_v1_roots=False)
    reader, writer = os.pipe()
    frames = []
    errors = []

    class PipeHost(fixture):
        inline_evidence_version = getattr(rpc, "inline_evidence_version", None) if mode != "full" else None

        def run_turns(self, prompts, **options):
            rpc.roots.update(self.roots)
            schema = json.loads(traffic.calls[-1][1])
            if mode == "full":
                require("findings_and_observation" not in next(iter(prompts.values())), "Unexpected projection")

            def receive():
                try:
                    for root, original in prompts.items():
                        line = source.readline()
                        request = json.loads(line)
                        params = request["params"]
                        require(request["method"] == "turn/start" and params["threadId"] == root
                                and params["input"] == [{"type": "text", "text": original}]
                                and params["outputSchema"] == schema, "Altered frame")
                        frames.append(len(line))
                        expanded = expand(params["input"][0]["text"], traffic.counts)
                        logical.record({root: expanded}, schema)
                        output = fixture.run_turns(self, {root: expanded})[root]
                        turn = f"turn-{request['id']}"
                        rpc.messages.put(dict(id=request["id"], result={"turn": {"id": turn}}))
                        item = dict(type="agentMessage", phase="final_answer", text=output)
                        rpc.messages.put(dict(method="turn/completed", params=dict(threadId=root, turn=dict(
                            id=turn, status="completed", items=[item]))))
                except Exception as exc:
                    errors.append(exc)
                    source.close()

            worker = Thread(target=receive, daemon=True)
            worker.start()
            try:
                replies = rpc.run_turns(prompts, timeout=10, output_schema=schema)
            finally:
                worker.join(timeout=2)
                if errors:
                    raise errors[0]
                require(not worker.is_alive(), "Pipe did not settle")
            return replies

    mixed.Host = PipeHost
    with os.fdopen(reader, "rb") as source, os.fdopen(writer, "w", encoding="utf-8", errors="replace") as sink:
        rpc.process = SimpleNamespace(stdin=sink)
        outcome = mixed.mixed(folder, traffic, raw)
        rpc.process = None
    require(len(frames) == len(traffic.calls) == len(logical.calls), "Missing frames")
    restored = logical.report(None)
    traffic.counts["logical_prompt_chars"] = restored["prompt_chars"]
    traffic.counts["logical_input_sha256"] = restored["input_sha256"]
    traffic.counts["pipe_bytes"] = sum(frames)
    traffic.counts["max_frame_bytes"] = max(frames)
    counts[:] = traffic.calls
    return outcome


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--routes", type=int, default=128)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--full", action="store_true", help="Use the unmodified evidence shape")
    parser.add_argument("--ranks", type=Path, help="Optional local o200k_base.tiktoken vocabulary for Node")
    args = parser.parse_args()
    if not 32 <= args.routes <= 128 or args.repeat < 1:
        parser.error("Expected 32–128 routes and a positive repeat count")
    root = args.root.resolve()
    sys.path[:0] = [str(root / subdir) for subdir in ("scripts", "tests")]
    import auto
    import auto_run
    import board
    from peer_rpc import PeerRPC
    from test_research_reliability import Host, review, work
    mixed.auto, mixed.auto_run, mixed.review, mixed.work = auto, auto_run, review, work
    base.auto, base.board = auto, board
    raw = mixed.project(args.routes)
    calls = []
    mode = "full" if args.full else "default"
    rows = [base.measure(lambda path, t: exercise(path, t, raw, PeerRPC, Host, calls, mode), None)
            for _ in range(args.repeat)]
    first = rows[0][0]
    require(all(report == first for report, _ in rows), "Nonrepeatable frames or responses")
    stats = {}
    for key in rows[0][1]:
        samples = [cost[key] for _, cost in rows]
        stats[key] = None if None in samples else round(median(samples), 3)
    if args.ranks:
        program = Path(__file__).with_name("count_o200k.cjs")
        counts = subprocess.check_output(["node", program, args.ranks.resolve()],
                                         input=json.dumps(calls, ensure_ascii=False).encode(), timeout=180)
        first["o200k_input"] = json.loads(counts)
    print(json.dumps(dict(repeat=args.repeat, mode=mode, synthetic=True, **first, medians=stats), sort_keys=True))


if __name__ == "__main__":
    main()
