"""Offline history-page replay and a long-context inventory for two checkouts.

Counts synthetic JSON result bytes (no RPC envelope), not network traffic,
tokens or fees. Page construction and mixed-board execution are not timed.
"""
import argparse
from hashlib import sha256
import json
from pathlib import Path
from statistics import median
import sys
import tempfile
import time

from measure_efficiency import require

ROOT = "00000000-0000-4000-8000-000000000001"
MARKER = "coordination-summary-run"
ANSWER = {"conclusion": "Done", "basis": [{"route": "one", "finding": "Checked"}], "limits": []}
PAGE_SIZE = 20


def transcript(scenario, pages, chars):
    filler = ("synthetic evidence 约束\n" * (chars // 20 + 1))[:chars]
    results = []
    for page in range(pages):
        turns = []
        for j in range(PAGE_SIZE):
            n = page * PAGE_SIZE + j
            label = f"other-{n}"
            if n == 0 and scenario != "missing":
                label = MARKER + "-1"
            elif page == pages - 1 and j == PAGE_SIZE - 1 and scenario == "correction":
                label = MARKER + "-2"
            output = dict(ANSWER, conclusion=label)
            turns.append({"id": f"turn-{n}", "status": "completed", "items": [
                {"type": "userMessage", "content": [{"type": "text", "text": label + "\n" + filler}]},
                {"type": "agentMessage", "phase": "final_answer", "text": json.dumps(output)},
            ]})
        cursor = str(page + 1) if page + 1 < pages else None
        results.append(json.dumps({"data": turns, "nextCursor": cursor}, ensure_ascii=False,
                                  separators=(",", ":")).encode("utf-8"))
    return results


def replay(auto, peer, scenario, results):
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp).resolve() / "run"
        folder.mkdir()
        plan = {"goal": "Investigate", "acceptance": "Check", "peers": [{"alias": "a"}]}
        report = {"peers": [{"alias": "a", "thread_id": ROOT}], "routes": [
            {"id": "one", "result": "ok", "evidence": "checked", "review": {"verdict": "accept"}}]}
        if scenario == "pinned":
            auto.write_json(folder / "summary-turn.json", {"thread": ROOT, "marker": MARKER + "-2"})
        rpc = peer.PeerRPC(folder, codex=sys.executable, team_members=True)
        rpc.roots.add(ROOT)
        stats = dict(pages_read=0, result_bytes=0, turns_read=0, permissions_checked=0)
        decode = 0.0

        def read(method, params, timeout):
            nonlocal decode
            require(method == "thread/turns/list" and params["threadId"] == ROOT
                    and params["itemsView"] == "full" and params["limit"] == PAGE_SIZE,
                    "Unexpected RPC")
            data = results[int(params.get("cursor", "0"))]
            started = time.perf_counter()
            value = json.loads(data)
            decode += time.perf_counter() - started
            stats["pages_read"] += 1
            stats["result_bytes"] += len(data)
            stats["turns_read"] += len(value["data"])
            return value

        def verify(key, deadline):
            require(key == (ROOT, "turn-" + str(0 if scenario == "original" else len(results) * PAGE_SIZE - 1)),
                    "Wrong turn selected for permission verification")
            stats["permissions_checked"] += 1

        def forbid(*args, **kwargs):
            raise ValueError("Recovery attempted to resend")

        rpc._request = read
        rpc.run_turns = forbid
        rpc.host_permissions = object()
        rpc._verify_turn_permissions = verify
        start = time.perf_counter()
        try:
            answer = auto.synthesize(rpc, plan, report, folder, lambda: 30)
        except peer.PeerRPCError as exc:
            if scenario != "missing" or "Unknown delivery" not in str(exc):
                raise
            answer = None
        elapsed = time.perf_counter() - start
        expected = MARKER + ("-1" if scenario == "original" else "-2")
        require(answer == (None if scenario == "missing" else dict(ANSWER, conclusion=expected)),
                "Unexpected summary")
        require(stats["permissions_checked"] == int(scenario != "missing"), "Permission check missing")
        stats["outcome_sha256"] = sha256(auto.encode(answer).encode()).hexdigest()
        return stats, {"elapsed_ms": elapsed * 1000, "decode_ms": decode * 1000}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--pages", type=int, default=16)
    parser.add_argument("--chars", type=int, default=32000)
    parser.add_argument("--repeat", type=int, default=5)
    parser.add_argument("--routes", type=int, help="Inventory long prompts from the 32–128 route mixed workload")
    args = parser.parse_args()
    root = args.root.resolve()
    if (not (root / "scripts/peer_rpc.py").is_file() or args.repeat < 1 or not 1 <= args.pages <= 100
            or not 1 <= args.chars <= 200000 or args.pages * PAGE_SIZE * args.chars > 32000000
            or (args.routes is not None and not 32 <= args.routes <= 128)):
        parser.error("Use a source checkout, positive counts and at most 32M synthetic characters")
    sys.path[:0] = [str(root / subdir) for subdir in ("scripts", "tests")]
    import auto
    import peer_rpc

    for scenario in ("original", "missing", "correction", "pinned"):
        results = transcript("correction" if scenario == "pinned" else scenario, args.pages, args.chars)
        rows = [replay(auto, peer_rpc, scenario, results) for _ in range(args.repeat)]
        require(all(stats == rows[0][0] for stats, _ in rows), "Nonrepeatable history counts")
        medians = {k: round(median(s[k] for _, s in rows), 3) for k in rows[0][1]}
        print(json.dumps(dict(scenario=scenario, pages=args.pages, chars=args.chars, repeat=args.repeat,
                              **rows[0][0], medians=medians), sort_keys=True))
    if args.routes is not None:
        print(json.dumps(inventory(args.routes), sort_keys=True))


def inventory(size):
    """Count exact repeated payloads without changing the prompts or peer identities."""
    import auto
    import auto_run
    import board
    import measure_efficiency as base
    import measure_mixed as mixed
    from test_research_reliability import Host, review, work

    base.auto, base.board = auto, board
    mixed.auto, mixed.auto_run, mixed.Host, mixed.review, mixed.work = auto, auto_run, Host, review, work
    raw = mixed.project(size)
    traffic = base.Traffic()
    with tempfile.TemporaryDirectory() as tmp:
        outcome = mixed.mixed(Path(tmp).resolve(), traffic, raw)
    stats = traffic.report(None)
    # Exclude serialized JSON quotes. Newlines remain escaped, as in the actual prompt.
    constraints = repeated = copies = overlaps = 0
    for prompt, _ in traffic.calls:
        data = json.loads(prompt.partition("Project task: ")[2])
        constraints += sum(len(auto.encode(data[key])) - 2 for key in ("goal", "acceptance"))
        context = data["context"]
        submissions = list(context["cross_route_context"])
        if "submission" in context:
            submissions.append(context["submission"])
        for row in submissions:
            if any(e["observation"] == row["findings"] for e in row["evidence"]):
                overlaps += 1
                repeated += len(auto.encode(row["findings"])) - 2
        copies += 1
    return dict(scenario=f"mixed_context_{size}", turns=stats["turns"], prompt_chars=stats["prompt_chars"],
                constraint_copies=copies, constraint_chars=constraints, same_finding_and_observation=overlaps,
                equal_observation_chars=repeated, reviews=stats["review_submission_checked"],
                input_sha256=stats["input_sha256"], outcome_sha256=base.digest(outcome))


if __name__ == "__main__":
    main()
