"""Compare fixed and auto-planned V1 dispatch offline. No models or inferred token counts."""
import argparse
from collections import Counter
from contextlib import ExitStack, nullcontext
import json
from pathlib import Path
import statistics
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from measure_mixed import GLOBAL, RULE, Pause, controls, dev, digest, encode, require

CASES = ("repeat", "short", "distinct", "recover", "low")


def source(case):
    tasks = [dict(id="base", goal="Normalize the source table", files=["base"], read_files=["rules"],
                  depends_on=[], acceptance=["Keep all rows"])]
    for i in range(8):
        key = f"t{i}"
        name = i if case == "distinct" else i // 2
        rule = f"Render table {name} per section 0. 保留顺序 👋\r\n" * (1 if case == "short" else 100)
        tasks.append(dict(id=key, title=f"Export {i}", goal=rule, files=[key], read_files=["rules", "base"],
                          depends_on=["base"], deliverables=[f"Attachment {i}  "],
                          acceptance=[f"Check {i}  ", f"\tRecord evidence {key}\n"]))
    tasks.append(dict(id="audit", role="check", files=[], goal="Check the rules independently",
                      depends_on=[], read_files=["rules"], acceptance=["Check zero and Unicode"]))
    if case == "low":
        tasks = [tasks[0], tasks[-1]]
    return dict(GLOBAL, tasks=tasks)


def expected(row):
    return digest(encode(row))


class Transport:
    supports_dispatch_events = True
    dispatch_event = None

    def __init__(self, plan, case):
        self.rows = {t["id"]: t for t in plan["tasks"]}
        self.case = case
        self.counts = Counter()
        self.authored, self.reviewed = Counter(), Counter()
        self.counts["restarts"] = 0
        self.goals = {encode(row["goal"]) for row in self.rows.values() if row["id"].startswith("t")}

    def prepare_wave(self, tasks):
        self.keys = [task["id"] for task in tasks]
        self.roots = iter(self.keys)

    def start_root(self, **kwargs):
        return next(self.roots)

    def resume_root(self, root, **kwargs):
        return root

    def answer(self, root, body, review):
        task = body.get("review_assignment") or body.get("your_assignment") or body["assignment"]
        require((root != task["id"]) == review, "self review")
        require(all(body["team_plan"][k] == value for k, value in GLOBAL.items()), "lost common constraint")
        parts = task.get("parts", [task])
        edits, notes = [], []
        for part in parts:
            key = part["id"]
            row = self.rows[key]
            require(all(part.get(k, task.get(k)) == v for k, v in row.items()), "lost original contract")
            if row["depends_on"]:
                parent = body["neighbors" if review else "upstream"]["base"]
                require(parent["edits"][0]["after"] == expected(self.rows["base"]), "lost upstream evidence")
            if row["files"]:
                edits.append(dict(path=key, before="", after=expected(row)))
            revision = self.authored[key] if review else self.authored[key] + 1
            notes.append(f"[{key}] Evidence {expected(row)} attempt {revision}")
            (self.reviewed if review else self.authored)[key] += 1
        proposal = dict(outcome="edit" if edits else "satisfied", edits=edits, summary="\n".join(notes))
        if not review:
            return proposal
        require(body["proposal"] == proposal, "stale proposal")
        reject = self.case == "recover" and task["id"] == "t0" and self.reviewed["t0"] == 1
        # A single failed criterion is already a rejection, even without a full report.
        reason = proposal["summary"] + " verified"
        if "parts" in task and hasattr(dev, "PART_VERSION"):
            reason = reason.replace("] Evidence", "] PASS Evidence")
        return dict(approved=not reject, reason="[t0] recheck zero" if reject else reason)

    def run_turns(self, prompts, timeout, schema):
        review = schema is dev.REVIEW
        replies = {}
        for root, prompt in prompts.items():
            self.counts["turns"] += 1
            self.dispatch_event(root, "sending", None)
            self.dispatch_event(root, "started", f"turn-{self.counts['turns']}")
            body = json.loads(prompt[prompt.index('{"team_plan":'):])
            reply = encode(self.answer(root, body, review))
            self.counts["wire_bytes"] += len(prompt.encode()) + len(encode(schema).encode()) + len(reply.encode())
            self.counts["prompt_bytes"] += len(prompt.encode())
            self.counts["goal_copies"] += sum(prompt.count(goal) for goal in self.goals)
            self.dispatch_event(root, "verified", reply)
            replies[root] = reply
            if self.case == "recover" and review and not self.counts["restarts"] and self.reviewed["t0"]:
                raise Pause
        return replies


def exercise(case, mode):
    plan = source(case)
    rpc = Transport(plan, case)
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
        base = Path(tmp).resolve()
        root, folder = base / "project", base / "wave"
        root.mkdir()
        folder.mkdir()
        (root / "rules").write_bytes(RULE)
        args = SimpleNamespace(plan=base / "plan.json", resume=False, timeout=90, codex="unused", auto_plan=mode == "auto")
        dev.write_json(args.plan, plan)
        controls(stack, mode)
        stack.enter_context(patch.object(dev, "PeerRPC", lambda *a, **kw: nullcontext(rpc)))
        start = time.perf_counter_ns()
        result = dict(run_dir=str(folder))
        try:
            dev.run(args, root, folder, result)
        except Pause:
            rpc.counts["restarts"] += 1
            args.resume, args.auto_plan = True, False
            result = dict(run_dir=str(folder))
            dev.run(args, root, folder, result)
        elapsed = (time.perf_counter_ns() - start) / 1e6
        outputs = {p.name: p.read_bytes() for p in root.iterdir()}
        originals = {k: expected(row).encode() for k, row in rpc.rows.items() if row["files"]}
        require(result["status"] == "applied" and outputs == dict(originals, rules=RULE), "file or rule changed")
        require(rpc.authored.keys() == rpc.reviewed.keys() == rpc.rows.keys(), "missing task")
        verified = []
        for worker in result["workers"]:
            proof = result["evidence"][worker["task"]]
            require(worker["thread_id"] != worker["reviewer_thread_id"] and proof["approved"], "invalid review")
            for key in worker.get("parts", [worker["task"]]):
                note = f"[{key}] Evidence {expected(rpc.rows[key])} attempt {rpc.authored[key]}"
                review = proof["review"].replace("] PASS Evidence", "] Evidence")
                require(note in proof["summary"] and note in review, "incomplete evidence")
                verified.append(key)
        require(sorted(verified) == sorted(rpc.rows), "missing or duplicated original")
        return dict(rpc.counts, roots=len(rpc.keys), ms=round(elapsed, 3), tasks=len(rpc.rows),
                    authored=sum(rpc.authored.values()), reviewed=sum(rpc.reviewed.values()), tokens=None)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--case", choices=CASES, action="append")
    parser.add_argument("--mode", choices=("serial", "batch", "auto"), action="append")
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("positive repeat required")
    modes = args.mode or ["serial", "batch", "auto"]
    for case in args.case or CASES:
        samples = {mode: [] for mode in modes}
        for i in range(args.repeat):
            offset = i % len(modes)
            for mode in modes[offset:] + modes[:offset]:
                samples[mode].append(exercise(case, mode))
        for mode, rows in samples.items():
            ms = statistics.median(row.pop("ms") for row in rows)
            require(all(r == rows[0] for r in rows), "unstable evidence")
            print(encode(dict(case=case, mode=mode, median_ms=ms, **rows[0])), flush=True)
