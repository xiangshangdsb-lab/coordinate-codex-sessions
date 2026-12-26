"""Benchmark real coordination code with synthetic peers, never calling a model.

Run the SAME copy of this script with --root pointing to each checkout. Each
sample starts with a fresh directory. Time includes SQL instrumentation, not
tokenization. o200k_base counts are optional reference inputs, not API usage.
"""
import argparse
from collections import Counter
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import re
import sqlite3
from statistics import median
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch


def require(condition, message):
    if not condition:
        raise ValueError(message)


class Traffic:
    def __init__(self):
        self.calls = []
        self.counts = Counter(batches=0, history_lookups=0)

    def record(self, prompts, schema, prefix=None):
        self.counts["batches"] += 1
        for text in prompts.values():
            if prefix:
                text = text.replace(json.dumps(str(prefix), ensure_ascii=False)[1:-1], "/demo")
            # Only replace the run-specific dispatch IDs at the start of a prompt.
            text = re.sub(r"^Codex group dispatch [0-9a-f]{16}-", "Codex group dispatch 0123456789abcdef-", text)
            text = re.sub(r"^\[codex-team dispatch [0-9a-f]{48}\]",
                          "[codex-team dispatch " + "0123456789abcdef" * 3 + "]", text)
            self.calls.append((text, auto.encode(schema)))

    def report(self, count_tokens):
        payload = [s for pair in self.calls for s in pair]
        return dict(self.counts, turns=len(self.calls),
                    prompt_chars=sum(len(t) for t, _ in self.calls),
                    schema_chars=sum(len(s) for _, s in self.calls),
                    input_bytes=sum(len(v.encode()) for v in payload),
                    o200k_input=sum(map(count_tokens, payload)) if count_tokens else None,
                    input_sha256=digest(self.calls))


def digest(value):
    return sha256(auto.encode(value).encode()).hexdigest()


@contextmanager
def board_metrics(metrics):
    connect, claim = board.connect, board.claim

    def trace(sql):
        keyword = sql.lstrip().split(None, 1)[0].upper()
        if keyword in ("SELECT", "WITH"):
            metrics["selects"] += 1
        if keyword in ("INSERT", "UPDATE", "DELETE"):
            metrics["write_statements"] += 1

    def rows(cursor, values):
        row = sqlite3.Row(cursor, values)
        if "prompt" in row.keys() and row["prompt"]:
            metrics["saved_prompt_chars"] += len(row["prompt"])
        return row

    def traced(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_trace_callback(trace)
        db.row_factory = rows
        return db

    def counted(*args, **kwargs):
        metrics["claims"] += 1
        return claim(*args, **kwargs)

    with patch.object(board, "connect", traced), patch.object(board, "claim", counted):
        yield


def research(folder, traffic, mode, count):
    # For the two recovery cases, commit both intents but deliver only what the
    # fixture says was received. Poll with zero delay to isolate local work.
    assigned = mode == "assigned"
    routes = [route(f"r{i}", assignee="h" if assigned else None) for i in range(count)]
    goal = "Keep every constraint 约束\n" * (160 if assigned else 1200) + "END-GOAL"
    plan = auto.normalize({"goal": goal, "acceptance": "Check all evidence", "routes": routes,
                           "peers": [{"alias": a} for a in ("abcdefgh" if assigned else "ab")]}, folder)
    finding = "full finding 证据\n" * 250 + "END-EVIDENCE"

    def answer(data):
        ctx = data["context"]
        require(data["goal"] == goal, "Goal changed")
        if "submission" in ctx:
            require(ctx["submission"]["findings"] == finding, "Lost review evidence")
            return review(ctx)
        return work(ctx, findings=finding)

    class Peer(Host):
        team_members = True
        supports_dispatch_events = mode == "undelivered"
        dispatch_event = None
        waiting = None
        polls = 0

        def run_turns(self, prompts, **options):
            traffic.record(prompts, options["output_schema"])
            # Only the deliberately unsent sibling missed the write boundary.
            # Earlier runners ignore the hook and must query history instead.
            if self.dispatch_event:
                for thread in list(prompts)[:1] if traffic.counts["batches"] == 1 else prompts:
                    self.dispatch_event(thread, "sending", None)
            if assigned or traffic.counts["batches"] > 1:
                if mode == "undelivered" and traffic.counts["batches"] == 2:
                    require(prompts == self.waiting, "Retry changed the original request")
                return super().run_turns(prompts, **options)
            first, second = prompts
            self.waiting = {second: prompts[second]}
            delivered = prompts if mode == "poll" else {first: prompts[first]}
            replies = super().run_turns(delivered, **options)
            raise PeerRPCError("Lost remaining receipt", completed_replies={first: replies[first]})

        def find_turn(self, root, marker, **options):
            traffic.counts["history_lookups"] += 1
            if mode == "poll" and root in self.waiting and self.polls < 25:
                self.polls += 1
                return {"status": "inProgress", "live": True}
            return super().find_turn(root, marker, **options)

    def run(peer):
        return auto_run.run(plan, folder, peer, timeout_seconds=180, poll_interval=0)

    peer = Peer(answer)
    with board_metrics(traffic.counts):
        result = run(peer)
        if mode == "undelivered":
            require(result["status"] == "transport_error", "Expected missing delivery")
            resumed = Peer(answer)
            resumed.turns.update(peer.turns)
            resumed.waiting = peer.waiting
            result = run(resumed)
        if mode == "poll":
            require(peer.polls == 25, "Expected all live observations")
        require(result["status"] == "completed" and len(result["routes"]) == count, result["message"])
        require(len(traffic.calls) == 2 * count + int(mode == "undelivered"), "Unexpected turn count")
        for item in result["routes"]:
            require(item["result"] == finding and item["owner"] != item["reviewer"], "Lost independent review")
            require(not assigned or item["owner"] == "h", "Wrong assignee")
        evidence = result["routes"], result["discussion"]
        if not assigned:
            before = len(traffic.calls)
            replay = run(Peer(answer))
            require(replay["status"] == "completed" and evidence == (replay["routes"], replay["discussion"])
                    and len(traffic.calls) == before, "Completed replay changed evidence or sent work")
    traffic.counts["db_bytes"] = (folder / "board.sqlite3").stat().st_size
    return evidence


def summary(folder, traffic):
    # A real first dispatch loses its receipt. Another invocation observes the
    # live turn but times out. The next lookup misses one page, then succeeds.
    root = "88888888-8888-4888-8888-888888888888"
    goal = "目标 preserve every constraint.\n" * 1000 + "END-GOAL"
    evidence = [{"reference": "fixture", "observation": "line 证据\n" * 900 + "END-EVIDENCE"}]
    plan = {"goal": goal, "acceptance": "Check", "peers": [{"alias": "a"}]}
    result = {"peers": [{"alias": "a", "thread_id": root}], "routes": [
        {"id": "only", "result": "Checked", "evidence": auto.encode(evidence),
         "submission": {"disposition": "adopt", "evidence": evidence},
         "review": {"verdict": "accept", "checks": [{"evidence": "Checked"}]}}]}
    answer = {"conclusion": "Saved", "basis": [{"route": "only", "finding": "Checked"}], "limits": []}
    completed = {"status": "completed", "output": auto.encode(answer)}
    pages = iter([{"status": "inProgress", "live": True}, None, completed])
    clock = 0

    def observe(thread, marker, **options):
        traffic.counts["history_lookups"] += 1
        require(thread == root and marker == "coordination-summary-run-1", "Wrong summary recovery")
        return next(pages)

    def send(prompts, **options):
        traffic.record(prompts, options["output_schema"])
        data = json.loads(prompts[root].splitlines()[-1])
        require(data["goal"] == goal and data["reviewed"][0]["evidence"] == evidence, "Truncated summary")
        if len(traffic.calls) == 1:
            raise PeerRPCError("Lost summary receipt")
        return {root: completed["output"]}

    def advance(seconds):
        nonlocal clock
        clock += seconds

    def invoke(budget, first=False):
        deadline = clock + budget

        def remaining():
            if deadline <= clock:
                raise TimeoutError
            return deadline - clock

        rpc = SimpleNamespace(roots={root}, find_turn=observe, run_turns=send)
        return auto.synthesize(rpc, plan, result, folder, remaining, first_summary=first)

    with patch.object(auto.time, "sleep", advance):
        for budget, first, error in [(5, True, PeerRPCError), (1, False, TimeoutError)]:
            try:
                invoke(budget, first)
            except error:
                continue
            raise ValueError("Expected simulated interruption")
        recovered = invoke(5)
    require(recovered == answer and len(set(traffic.calls)) == 1, "Summary or retry drift")
    traffic.counts["simulated_wait_s"] = clock
    return recovered


def rejected_wave(folder, traffic, driver):
    # An exhausted rejection and a missing sibling verdict in the same round.
    root, wave = folder / "project", folder / "wave"
    root.mkdir()
    for label in "ab":
        (root / label).write_bytes(b"old")
    goal = "共享验收要求 preserve source and tests.\n" * 1000 + "final constraint"
    revision = "Include final sentinel in test results " + "check evidence. " * 40 + "last reason"
    plan = {"goal": goal, "tasks": [{"id": k, "files": [k], "goal": "Check " + k} for k in "ab"]}
    driver.write_json(folder / "plan.json", plan)
    authors = reviews = 0

    def turns(prompts, timeout, schema):
        nonlocal authors, reviews
        traffic.record(prompts, schema, wave)
        for text in prompts.values():
            data = json.loads(text[text.index('{"team_plan":'):])
            require(data["team_plan"]["goal"] == goal, "Lost long constraint")
            if schema == driver.PROPOSAL and authors:
                require(data["review_feedback"] == revision, "Lost revision tail")
        if schema == driver.PROPOSAL:
            authors += 1
            return {k: auto.encode({"outcome": "edit", "summary": f"Changed {k} #{authors}",
                                    "edits": [{"path": k, "before": "old", "after": f"new-{k}-{authors}"}]})
                    for k in prompts}
        reviews += 1
        answers = dict.fromkeys(prompts, auto.encode({"approved": True, "reason": "Checked"}))
        if "b" in prompts:
            answers["b"] = auto.encode({"approved": False, "reason": revision if reviews == 1 else "Final rejection"})
        if reviews == 2:
            del answers["a"]
            raise driver.MissingPeerAnswers("No final", answers)
        return answers

    args = ["--workspace", str(root), "--run-dir", str(wave), "--plan", str(folder / "plan.json")]
    with patch.object(driver, "PeerRPC") as host, redirect_stdout(StringIO()), redirect_stderr(StringIO()):
        rpc = host.return_value.__enter__.return_value
        rpc.start_root.side_effect = list("ab")
        rpc.profiles, rpc.permissions, rpc.supports_dispatch_events = {}, {}, False
        rpc.run_turns.side_effect = turns
        code = driver.main(args)
    result = auto.load(wave / "result.json")
    require(code == 1 and "Final rejection" in result["error"] and authors == 2, "Expected final rejection")
    require(all((root / k).read_bytes() == b"old" for k in "ab") and not (wave / "transaction.json").exists(),
            "Unexpected writeback")
    # Only this verdict is shared. An avoided, unnecessary response will not exist.
    return result["status"], result["error"], result["evidence"]["a"]["review"]


def storage():
    # Linux process accounting includes filesystem caching, block rounding and
    # deferred/cancelled writes. Unavailable counters are never reported as zero.
    try:
        counters = dict(line.split() for line in Path("/proc/self/io").read_text().splitlines())
        return {k: int(counters[k + ":"]) for k in ("read_bytes", "write_bytes")}
    except (OSError, KeyError, ValueError):
        return {}


def measure(scenario, counter):
    traffic = Traffic()
    with tempfile.TemporaryDirectory() as temp:
        folder = Path(temp).resolve() / "run"
        folder.mkdir()
        before = storage()
        start = time.perf_counter()
        outcome = scenario(folder, traffic)
        elapsed = (time.perf_counter() - start) * 1000
        after = storage()
    metrics = dict(traffic.report(counter), outcome_sha256=digest(outcome))
    samples = {"elapsed_ms": elapsed}
    for key in ("read_bytes", "write_bytes"):
        samples[key] = after[key] - before[key] if key in before and key in after else None
    return metrics, samples


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--routes", type=int, default=32)
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--tokens", action="store_true", help="Count o200k_base with optional tiktoken")
    args = parser.parse_args()
    if not 1 <= args.routes <= 128 or args.repeat < 1:
        parser.error("Use 1–128 routes and a positive repeat count")
    root = args.root.resolve()
    modules = ("auto", "auto_run", "board", "develop", "dsh_work", "peer_rpc")
    if (not all((root / "scripts" / f"{module}.py").is_file() for module in modules)
            or not (root / "tests" / "test_research_reliability.py").is_file()):
        parser.error(f"Expected a complete source checkout at {root}")
    sys.path[:0] = [str(root / d) for d in ("scripts", "tests")]
    global auto, auto_run, board, PeerRPCError, Host, route, review, work
    import auto
    import auto_run
    import board
    import develop
    import dsh_work
    from peer_rpc import PeerRPCError
    from test_research_reliability import Host, route, review, work

    counter = None
    if args.tokens:
        import tiktoken
        encoding = tiktoken.get_encoding("o200k_base")
        counter = lambda s: len(encoding.encode_ordinary(s))

    scenarios = {
        "summary_timeout": summary,
        "codex_final_rejection": lambda p, m: rejected_wave(p, m, develop),
        "dsh_final_rejection": lambda p, m: rejected_wave(p, m, dsh_work),
        "partial_25_polls": lambda p, m: research(p, m, "poll", 2),
        "undelivered_retry": lambda p, m: research(p, m, "undelivered", 2),
        f"assigned_{args.routes}": lambda p, m: research(p, m, "assigned", args.routes),
    }
    for name, scenario in scenarios.items():
        rows = [measure(scenario, counter) for _ in range(args.repeat)]
        metrics = rows[0][0]
        require(all(row == metrics for row, _ in rows), "Nonrepeatable counts or evidence for " + name)
        medians = {}
        for key in rows[0][1]:
            samples = [sample[key] for _, sample in rows]
            medians[key] = None if None in samples else round(median(samples), 3)
        print(json.dumps(dict(scenario=name, repeat=args.repeat, **metrics, medians=medians),
                         sort_keys=True), flush=True)


if __name__ == "__main__":
    main()
