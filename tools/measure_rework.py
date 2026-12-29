"""Offline V1 dispatch comparison. Synthetic work units, no model sessions or token estimates."""
import argparse
from collections import Counter
from contextlib import ExitStack, nullcontext
import hashlib
import json
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time
import tracemalloc
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from measure_mixed import RULE, Pause, controls, dev, encode, digest, require

MODES = ("serial", "fixed", "v1.6.34", "planned")
CASES = ("mixed", "repair", "upstream", "holdout")
HOLDOUT_SHA = "e1e62e7c3fef99c8f48e6a837255ef2a5a6c97195901d54d3fc838abfd9f9a21"


def fixture(case):
    if case == "holdout":
        blob = (HERE / "planning_holdout.json").read_bytes()
        require(hashlib.sha256(blob).hexdigest() == HOLDOUT_SHA, "holdout changed")
        return json.loads(blob)
    rows = []
    for i, key in enumerate(["base", "audit", *(f"t{j}" for j in range(8))]):
        goal = ("Generate a regional budget export. 保留负值、空项与币种。\r\n" * 70 if i in (2, 3)
                else "Render an index" if i in (4, 5) else "Write account policy" if i in (6, 7)
                else "Inspect " + key)
        parents = [] if i < 2 else ["t6"] if key == "t7" else ["base"]
        row = dict(id=key, goal=goal, files=[] if key == "audit" else [key], depends_on=parents,
                   read_files=["rules", *parents], acceptance=[f"Verify branch {key} handles {i} rows  "],
                   deliverables=["Check evidence" if key == "audit" else f"Report {i}"])
        if key == "audit":
            row["role"] = "check"
        rows.append(row)
    costs = [3, 4, 9, 8, 2, 1, 6, 2, 5, 1] if case == "mixed" else [3, 4, 3, 2, 2, 1, 6, 2, 5, 1]
    plan = dict(goal="Close department ledgers", acceptance=["Preserve shared source", "No missing exports"], tasks=rows)
    return dict(plan=plan, costs={r["id"]: n for r, n in zip(rows, costs)}, protected=["audit", "t4"],
                reject=None if case == "mixed" else "t2")


class Offline:
    supports_dispatch_events = True
    dispatch_event = None

    def __init__(self, data, case):
        self.data, self.case = data, case
        self.rows = {t["id"]: t for t in data["plan"]["tasks"]}
        self.authors, self.reviews = Counter(), Counter()
        self.stats = Counter(restarts=0, retained=0, author_path=0, review_path=0)
        self.latest = {}
        self.denied = {data["reject"]} if data["reject"] else set()
        if case == "upstream":
            self.denied.add("base")

    def prepare_wave(self, tasks):
        self.groups = {t["id"]: [p["id"] for p in t.get("parts", [t])] for t in tasks}
        self.roots = iter(self.groups)
        require(all(len(ids) == 1 or not set(ids).intersection(self.data["protected"]) for ids in self.groups.values()),
                "protected assignment merged")
        require(sorted(k for ids in self.groups.values() for k in ids) == sorted(self.rows), "incomplete roster")

    def start_root(self, **kwargs):
        return next(self.roots)

    def resume_root(self, root, **kwargs):
        return root

    def note(self, key):
        return f"checked {key} attempt {self.authors[key]}"

    def answer(self, root, body, review):
        task = body.get("review_assignment") or body.get("your_assignment") or body["assignment"]
        owner = task["id"]
        require((root != owner) == review, "reviewer must differ from owner")
        require(all(body["team_plan"][k] == v for k, v in self.data["plan"].items() if k != "tasks"),
                "lost shared contract")
        ids = []
        for part in task.get("parts", [task]):
            key = part["id"]
            ids.append(key)
            row = self.rows[key]
            require(all(part.get(k, task.get(k)) == v for k, v in row.items() if k != "keep_separate"),
                    "lost original contract")
            for parent in row["depends_on"]:
                require(body["neighbors" if review else "upstream"][parent] == self.latest[parent], "stale parent")
            (self.reviews if review else self.authors)[key] += 1
        require(ids == self.groups[owner] or (not review and set(ids) < set(self.groups[owner])), "assignment drift")
        edits = [dict(path=path, before="", after=digest(encode(self.rows[key])))
                 for key in ids for path in self.rows[key]["files"]]
        proposal = dict(outcome="edit" if edits else "satisfied", edits=edits,
                        summary="\n".join(f"[{k}] {self.note(k)}" for k in ids))
        if not review:
            self.latest[owner] = proposal
            return proposal, ids
        actual = body["proposal"]
        require(actual["summary"] == proposal["summary"] and sorted(actual["edits"], key=lambda e:e["path"]) ==
                sorted(edits, key=lambda e:e["path"]), "stale edits or evidence")
        failed = {k for k in ids if k in self.denied and self.reviews[k] == 1}
        lines = []
        for key in ids:
            state = "FAIL" if key in failed else "KEEP" if failed else "PASS"
            lines.append(f"[{key}] {state} verify {key} round {self.reviews[key]}")
        return dict(approved=not failed, reason="\n".join(lines)), ids

    def run_turns(self, prompts, timeout, schema):
        review = schema is dev.REVIEW
        replies = {}
        loads = []
        for root, prompt in prompts.items():
            self.stats["turns"] += 1
            self.dispatch_event(root, "sending", None)
            self.dispatch_event(root, "started", f"ack-{self.stats['turns']}")
            body = json.loads(prompt[prompt.index('{"team_plan":'):])
            answer, ids = self.answer(root, body, review)
            reply = encode(answer)
            self.stats["wire_bytes"] += len(prompt.encode()) + len(encode(schema).encode()) + len(reply.encode())
            self.stats["prompt_bytes"] += len(prompt.encode())
            self.dispatch_event(root, "verified", reply)
            replies[root] = reply
            loads.append(sum(self.data["costs"][k] for k in ids))
            if not review and self.data["reject"] in ids and self.authors[self.data["reject"]] == 2:
                self.stats["restarts"] += 1
                self.stats["author_path"] += max(loads)
                raise Pause
        self.stats["review_path" if review else "author_path"] += max(loads)
        return replies


def exercise(case, mode, memory=False):
    data = fixture(case)
    rpc = Offline(data, case)
    plan = json.loads(encode(data["plan"]))
    for row in plan["tasks"]:
        if row["id"] in data["protected"]:
            row["keep_separate"] = True
        if mode == "planned":
            row["work_units"] = data["costs"][row["id"]]
            if row["id"] in data["protected"]:
                row["risk"] = "high"
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
        base = Path(tmp).resolve()
        root, folder = base / "project", base / "wave"
        root.mkdir()
        folder.mkdir()
        (root / "rules").write_bytes(RULE)
        args = SimpleNamespace(plan=base / "plan.json", resume=False, codex="unused", timeout=90,
                               auto_plan=mode in ("v1.6.34", "planned"))
        dev.write_json(args.plan, plan)
        controls(stack, mode)
        starts = []

        def boundary(*args, **kwargs):
            starts.append(time.perf_counter_ns())
            return nullcontext(rpc)

        stack.enter_context(patch.object(dev, "PeerRPC", boundary))
        result = dict(run_dir=str(folder))
        if memory:
            tracemalloc.start()
        resume = None
        start = time.perf_counter_ns()
        try:
            try:
                dev.run(args, root, folder, result)
            except Pause:
                resume = time.perf_counter_ns()
                result = dict(run_dir=str(folder))
                args.resume, args.auto_plan = True, False
                dev.run(args, root, folder, result)
            end = time.perf_counter_ns()
            peak = tracemalloc.get_traced_memory()[1] if memory else None
        finally:
            if memory:
                tracemalloc.stop()
        require(result["status"] == "applied", "publication failed")
        outputs = {name: digest(encode(row)).encode() for row in rpc.rows.values() for name in row["files"]}
        require({p.name:p.read_bytes() for p in root.iterdir()} == dict(outputs, rules=RULE), "output drift")
        for worker in result["workers"]:
            key = worker["task"]
            evidence = result["evidence"][key]
            require(evidence["approved"] and worker["thread_id"] != worker["reviewer_thread_id"], "review lost")
            for part in rpc.groups[key]:
                require(f"[{part}] {rpc.note(part)}" in evidence["summary"] and f"[{part}] PASS" in evidence["review"],
                        "missing part receipt")
            rpc.stats["retained"] += int("retained" in evidence)
        require(rpc.reviews.keys() == rpc.authors.keys() == rpc.rows.keys(), "missing work")
        require(rpc.stats["restarts"] == int(bool(rpc.denied)), "replayed a verified repair")
        return dict(rpc.stats, roots=len(rpc.groups), authored=sum(rpc.authors.values()),
                    rework=sum(rpc.authors.values()) - len(rpc.rows), reviewed=sum(rpc.reviews.values()),
                    groups=[v for v in rpc.groups.values() if len(v)>1], tokens=None, peak=peak,
                    prepare=(starts[0]-start)/1e6, total=(end-start)/1e6, recovery=(end-resume)/1e6 if resume else 0)


def runner(previous, case, mode, peak):
    # Each sample gets a fresh interpreter. Load the verified former runtime first.
    script = """
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
import develop
sys.path.insert(0, sys.argv[2])
from measure_rework import exercise, encode, require, dev
require(dev is develop and Path(dev.__file__).resolve().parent == Path(sys.argv[1]), "wrong runtime")
print(encode(exercise(sys.argv[3], sys.argv[4], sys.argv[5] == 'peak')))
"""
    scripts = previous if mode == "v1.6.34" else HERE.parent / "scripts"
    return json.loads(subprocess.check_output([sys.executable, "-B", "-I", "-c", script, str(scripts),
                                               str(HERE), case, mode, "peak" if peak else "time"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", type=int, default=5)
    parser.add_argument("--case", choices=CASES, action="append")
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("positive repeat required")
    old = HERE.parent / "dist/v1.6.34/codex-team.zip"
    require(hashlib.sha256(old.read_bytes()).hexdigest() ==
            "1ee162e829ccff94b9251b1f8da2c4b04bdfb9cbc6625dba9e9448f3b772af47", "old package mismatch")
    with tempfile.TemporaryDirectory() as tmp:
        with ZipFile(old) as package:
            package.extractall(tmp)
        previous = Path(tmp).resolve() / "codex-team/scripts"
        for case in args.case or CASES:
            samples = {k: [] for k in MODES}
            for i in range(args.repeat + 1):
                start = i % len(MODES)
                for mode in MODES[start:] + MODES[:start]:
                    samples[mode].append(runner(previous, case, mode, i == args.repeat))
            for mode, rows in samples.items():
                peak = rows[-1]["peak"]
                timings = {}
                for key in ("prepare", "total", "recovery"):
                    values = [r.pop(key) for r in rows]
                    timings[key + "_ms"] = round(statistics.median(values[:-1]), 3)
                for row in rows:
                    row.pop("peak")
                require(all(row == rows[0] for row in rows), "unstable output")
                print(encode(dict(case=case, mode=mode, peak_bytes=peak, **timings, **rows[0])), flush=True)


if __name__ == "__main__":
    main()
