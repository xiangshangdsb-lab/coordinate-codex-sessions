"""Compare complete and scoped reviews using the same v9 checks and synthetic transport."""
import argparse
from contextlib import nullcontext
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

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from measure_rework import Offline, RULE, Pause, dev, encode, digest, require

CASES = ("pair", "joint", "uncertain", "holdout")
MODES = ("full", "selective")


def scenario(case):
    if case == "holdout":
        blob = (HERE / "review_holdout.json").read_bytes()
        require(dev.sha(blob) == "de061a2e6f7922ac435349c03b2270134f48e0daba7cbb7ae22ba26c8b1cc219",
                "unexpected holdout")
        return json.loads(blob)
    rows = []
    for key, goal, parents in [
            ("catalog", "Build public product index", []), ("list", "Export public listing", ["catalog"]),
            ("map", "Count visible locations", []), ("labels", "Label finding aids", ["list"]),
            ("audit", "Independently derive boundary cases", []), ("east", "Format handout", []),
            ("west", "Format handout", []), ("prices", "Compute rates", []),
            ("tax", "Compute tax table", ["prices"]), ("invoice", "Render invoice", ["tax","prices"])]:
        if key in ("east", "west", "prices", "catalog"):
            goal += "\r\n" + " Preserve zero, blank and Unicode. 保留原单位。 " * 55
        row = dict(id=key, files=[key], goal=goal, read_files=["rules", *parents],
                   acceptance=["Verify " + key, "Compare totals for " + key], depends_on=parents)
        if key == "audit":
            row.update(role="check", files=[])
        rows.append(row)
    reject = "map" if case == "joint" else "east"
    expected = (["catalog", "list", "map", "labels", "audit"] if case == "joint"
                else ["east", "west", "audit"] if case == "pair" else [r["id"] for r in rows])
    return dict(plan=dict(goal="Public directory", tasks=rows),
                costs=dict(zip([r["id"] for r in rows], [7, 8, 5, 4, 3, 1, 2, 15, 9, 6])),
                joints=[dict(id="visibility", members=["list","map"], acceptance="Listings match visible markers")],
                reject=reject, protected=["audit"], expected=expected)


class Transport(Offline):
    def __init__(self, data, case):
        super().__init__(data, case)
        self.witnesses = {}
        self.joint_calls = []
        self.revisited = set()
        self.stats["wire_bytes"] = 0

    def value(self, key):
        return digest(encode(self.rows[key]) + (" revised" if self.authors[key] > 1 else ""))

    def respond(self, root, body, review):
        # Reuse the original contract / dependency oracle with the current output bytes.
        if not review:
            proposal, keys = self.answer(root, body, False)
            for key, edit in zip(keys, proposal["edits"]):
                edit["after"] = self.value(key)
            return proposal, keys
        task = body["review_assignment"]
        key = task["id"]
        keys = self.groups[key]
        require(root != key, "self review")
        require(body["team_plan"]["review_scope"]["joints"] == self.data["joints"], "joint omitted")
        contract = body["review_contract"]
        assignments = {part["id"]: part for part in task.get("parts", [task])}
        names = []
        for item in keys:
            row = self.rows[item]
            require(all(assignments[item].get(k, task.get(k)) == v for k, v in row.items()), "acceptance drift")
            for parent in row["depends_on"]:
                require(body["neighbors"][parent] == self.latest[parent], "stale review input")
            names.extend(f"{item}/{i+1}" for i in range(len(row["acceptance"])))
            self.reviews[item] += 1
            if self.reviews[item] > 1:
                self.revisited.add(item)
        require(body["proposal"]["summary"] == "\n".join(f"[{k}] {self.note(k)}" for k in keys), "stale proof")
        require({x["path"]:x["after"] for x in body["proposal"]["edits"]} ==
                {p:self.value(k) for k in keys for p in self.rows[k]["files"]}, "unexpected candidate")
        for joint in self.data["joints"]:
            name = "+" + joint["id"]
            if name in contract["checks"]:
                require(key in joint["members"] and root not in joint["members"], "not independent")
                for member in joint["members"]:
                    if member != key:
                        require(body["neighbors"][member] == self.latest[member], "partial joint")
                self.joint_calls.append(name)
                self.witnesses[name] = root
                names.append(name)
        require(contract["checks"] == names, "criterion missing")
        reject = self.data["reject"]
        fails = reject in keys and self.reviews[reject] == 1
        checks = []
        for name in names:
            state = ("FAIL" if fails and name == reject + "/1" else
                     "KEEP" if fails and len(keys)>1 and not name.startswith(reject+"/") else "PASS")
            targets = (next(j["members"] for j in self.data["joints"] if name == "+" + j["id"])
                       if name.startswith("+") else [name.split("/")[0]])
            proof = digest(encode([self.value(k) for k in targets]))
            checks.append(dict(id=name, status=state, evidence="checked " + name + " " + proof))
        return dict(approved=not fails, reason="verified", checks=checks,
                    bounded=not (self.case == "uncertain" and reject in keys)), keys

    def run_turns(self, prompts, timeout, schema):
        review = schema is dev.SCOPED_REVIEW
        replies, loads = {}, []
        field = "review_path" if review else "author_path"
        for root, prompt in prompts.items():
            self.stats["turns"] += 1
            self.dispatch_event(root, "sending", None)
            self.dispatch_event(root, "started", "ack-" + str(self.stats["turns"]))
            body = json.loads(prompt[prompt.index('{"team_plan":'):])
            reply, keys = self.respond(root, body, review)
            replies[root] = encode(reply)
            self.stats["wire_bytes"] += len(prompt.encode()) + len(encode(schema).encode()) + len(replies[root].encode())
            loads.append(sum(self.data["costs"][k] for k in keys))
            self.dispatch_event(root, "verified", replies[root])
            if not review and any(self.authors[k] == 2 for k in keys):
                self.stats["restarts"] += 1
                self.stats[field] += max(loads)
                raise Pause
        self.stats[field] += max(loads)
        return replies


def exercise(case, mode, memory=False):
    data = scenario(case)
    rpc = Transport(data, case)
    plan = json.loads(encode(data["plan"]))
    plan["review_scope"] = dict(complete=True, reuse=mode=="selective", joints=data["joints"])
    for row in plan["tasks"]:
        row["work_units"] = data["costs"][row["id"]]
        row["keep_separate"] = row["id"] in data["protected"]
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp).resolve()
        root, folder = home / "project", home / "run"
        root.mkdir()
        folder.mkdir()
        (root / "rules").write_bytes(RULE)
        args = SimpleNamespace(plan=home / "draft.json", resume=False, codex="unused", timeout=90, auto_plan=True)
        dev.write_json(args.plan, plan)
        starts = []

        def boundary(*args, **kwargs):
            starts.append(time.perf_counter_ns())
            return nullcontext(rpc)

        with patch.object(dev, "PeerRPC", boundary):
            if memory:
                tracemalloc.start()
            start = time.perf_counter_ns()
            try:
                try:
                    dev.run(args, root, folder, dict(run_dir=str(folder)))
                except Pause:
                    recovery = time.perf_counter_ns()
                    result = dict(run_dir=str(folder))
                    args.resume, args.auto_plan = True, False
                    dev.run(args, root, folder, result)
                end = time.perf_counter_ns()
                peak = tracemalloc.get_traced_memory()[1] if memory else None
            finally:
                if memory:
                    tracemalloc.stop()
        require(result["status"] == "applied" and rpc.stats["restarts"] == 1, "recovery failed")
        outputs = {name: rpc.value(key).encode() for key,row in rpc.rows.items() for name in row["files"]}
        require({p.name:p.read_bytes() for p in root.iterdir()} == dict(outputs, rules=RULE), "output mismatch")
        outcomes, carried = {}, set()
        for worker in result["workers"]:
            key = worker["task"]
            receipt = result["evidence"][key]
            require(receipt["approved"] and receipt["reviewer_thread_id"] == worker["reviewer_thread_id"]
                    and receipt["reviewer_thread_id"] != worker["thread_id"], "bad witness")
            rpc.stats["retained"] += int("retained" in receipt)
            if "origin" in receipt:
                carried.update(rpc.groups[key])
            for check in receipt["checks"]:
                require(check["id"] not in outcomes and check["status"] == "PASS", "wrong outcome")
                outcomes[check["id"]] = [check["evidence"], receipt["reviewer_thread_id"]]
        expected = set(data["expected"])
        require(set(rpc.rows) == rpc.revisited | carried and not rpc.revisited & carried, "missing evidence")
        require(len(outcomes) == sum(len(row["acceptance"]) for row in rpc.rows.values()) + len(data["joints"]),
                "missing check")
        require(sum(rpc.authors.values()) == (12 if case == "uncertain" else 11) and sum(rpc.reviews.values()) == 10 + len(rpc.revisited),
                "unexpected rework")
        require(set(rpc.witnesses) == {"+" + j["id"] for j in data["joints"]}, "missing joint")
        return dict(rpc.stats, roots=len(rpc.groups), reviewed=sum(rpc.reviews.values()), carried=len(carried),
                    joint_calls=len(rpc.joint_calls), checks=len(outcomes), false_keep=len(carried & expected),
                    extra=len(rpc.revisited - expected), proof=digest(encode(outcomes)), tokens=None, peak=peak,
                    prepare=(starts[0]-start)/1e6, total=(end-start)/1e6, recovery=(end-recovery)/1e6)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", type=int, default=5)
    parser.add_argument("--case", choices=CASES, action="append")
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("positive repeat required")
    for case in args.case or CASES:
        samples = {k: [] for k in MODES}
        for i in range(args.repeat + 1):
            for mode in MODES[::(-1 if i%2 else 1)]:
                code = ("import sys;sys.path.insert(0,sys.argv[1]);from measure_review import exercise,encode;"
                        "print(encode(exercise(sys.argv[2],sys.argv[3],sys.argv[4]=='peak')))")
                raw = subprocess.check_output([sys.executable,"-I","-B","-c",code,str(HERE),case,mode,
                                               "peak" if i == args.repeat else "time"])
                samples[mode].append(json.loads(raw))
        require(samples["full"][0]["proof"] == samples["selective"][0]["proof"], "evidence mismatch")
        for mode, rows in samples.items():
            stats = dict(peak_bytes=rows[-1]["peak"])
            for key in ("prepare", "total", "recovery"):
                stats[key + "_ms"] = round(statistics.median([r.pop(key) for r in rows][:-1]), 3)
            for row in rows:
                row.pop("peak")
            require(all(r == rows[0] for r in rows) and not rows[0]["false_keep"], "unstable or stale receipts")
            print(encode(dict(case=case, mode=mode, **rows[0], **stats)), flush=True)


if __name__ == "__main__":
    main()
