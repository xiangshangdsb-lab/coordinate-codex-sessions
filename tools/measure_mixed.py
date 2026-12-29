"""Offline V1 coordinator fixture. No model, host, user data or inferred tokens.

Run python -I -B tools/measure_mixed.py --repeat 5 in the source checkout.
Each mode uses the same proposals, independent review oracle and file transaction.
Serial limits each checkpoint batch to one participant. Full keeps the dependency
scheduler but inlines every assignment. Batch uses the normal graph projection.
"""
import argparse
from collections import Counter
from contextlib import ExitStack, nullcontext
import gc
import hashlib
import json
from pathlib import Path
import statistics
import sys
import tempfile
import time
import tracemalloc
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import develop as dev

PARENTS = ((), (), (), (), (0,), (1,), (2, 3), (4, 5), (6,), (7, 8))
CASES = ("low", "mixed", "long", "extend", "extend_resume", "tail", "recover", "scan")
MODES = ("serial", "full", "batch")
RULE = "Keep the order, zero and Unicode.  \r\n".encode()
GLOBAL = dict(goal="Build a catalog from ordered branch receipts", deliverables=["One file per branch"],
              acceptance=["UTF-8, exact evidence", "Never edit rules", "Use only declared parents"])


def require(ok, message):
    if not ok:
        raise AssertionError(message)


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def parents(key):
    return ["t" + str(i) for i in PARENTS[int(key[1:])]]


def assignment(key, wave, case):
    count = 1 if case == "low" else 40 if case == "mixed" else 1800
    source = ("\t分支/" + key + " 🐈0\r\n") * count
    return dict(id=key, goal="  " + source + " END " + key + "  ", files=[key],
                read_files=["rules", *parents(key)], depends_on=[k for k in parents(key) if k in wave],
                acceptance=["Keep the tail " + key, "Retain embedded CRLF and spaces  "])


def value(task, inputs):
    return digest(task["goal"] + "|" + "|".join(inputs))


class Pause(Exception):
    pass


class Fixture:
    supports_dispatch_events = True
    dispatch_event = None

    def __init__(self, plan, root, case, totals):
        self.rows = {t["id"]: t for t in plan["tasks"]}
        self.slots = iter(self.rows)
        self.root, self.case, self.counts = root, case, totals
        self.latest = {}
        self.authored = Counter()
        self.reviewed = Counter()

    def start_root(self, **kwargs):
        return next(self.slots)

    def resume_root(self, root, **kwargs):
        return root

    def prepare_wave(self, tasks):
        require(tasks == list(self.rows.values()), "plan fidelity")

    def fetch(self, index, offset):
        pieces = []
        while offset is not None:
            request = dict(sha256=index, offset=offset)
            reply = self.review_batch.read(request)
            self.counts["fetch_bytes"] += len(encode(request).encode()) + len(reply.encode())
            self.counts["pages"] += 1
            part = json.loads(reply)
            require(part["offset"] == offset and part["sha256"] == index, "wrong page")
            pieces.append(part["text"])
            offset = part["next_offset"]
        raw = "".join(pieces)
        require(digest(raw) == part["item_sha256"], "item digest")
        return json.loads(raw)

    def check_neighbor(self, index, k, item):
        require(self.fetch(index, item["offset"]) == dict(assignment=self.rows[k], proposal=self.latest[k]),
                "page fidelity")
        self.counts["neighbors_read"] += 1

    def answer(self, slot, data, reviewing):
        task = data["review_assignment" if reviewing else "your_assignment"]
        key = task["id"]
        team = data["team_plan"]
        require(all(team[k] == v for k, v in GLOBAL.items()) and task == self.rows[key], "lost constraint")
        require((key != slot) == reviewing, "invalid assignment")
        related = set(task["depends_on"]) | {k for k, row in self.rows.items() if key in row["depends_on"]}
        rows = {row["id"]: row for row in team["tasks"]}
        catalog = team.get("catalog_sha256")
        if catalog:
            require(team["task_count"] == len(self.rows) and rows.keys() == related, "incomplete local roster")
        else:
            require(rows.keys() == self.rows.keys() - {key}, "incomplete roster")
        for k in related:
            require(rows[k] == self.rows[k], "missing contract")
        if reviewing:
            self.reviewed[key] += 1
            require(data["proposal"] == self.latest[key], "stale review")
            for k in related:
                require(data["neighbors"][k] == self.latest[k], "missing evidence")
            if self.case == "scan":
                if catalog:
                    directory = self.fetch(catalog, 0)
                    require([item["id"] for item in directory] == list(self.rows), "incomplete directory")
                    for item in directory:
                        k = item["id"]
                        if k != key and k not in related:
                            self.check_neighbor(catalog, k, item)
                else:
                    for k, item in data["neighbors"].items():
                        if "offset" in item:
                            self.check_neighbor(data["index_sha256"], k, item)
            inputs = [data["neighbors"][k]["edits"][0]["after"] if k in self.rows
                      else (self.root / k).read_bytes().decode() for k in parents(key)]
            expected = digest(task["goal"] + "|" + "|".join(inputs))
            approved = data["proposal"] == dict(
                outcome="edit", summary="Evidence " + key + " " + digest(task["goal"]),
                edits=[dict(path=key, before="", after=expected)])
            return dict(approved=approved, reason="Checked " + key if approved else "Recompute source digest")

        self.authored[key] += 1
        require(data.get("upstream", {}) == {k: self.latest[k] for k in task["depends_on"]}, "wrong parent")
        inputs = []
        for k in parents(key):
            if k in self.rows:
                inputs.append(data["upstream"][k]["edits"][0]["after"])
            else:
                # A later wave must consume the committed file, not an archived prompt.
                inputs.append((self.root / k).read_bytes().decode())
        require(data["baseline_sha256"]["rules"] == dev.sha(RULE), "wrong shared input")
        after = value(task, inputs)
        if self.case == "recover" and key == "t0" and self.authored[key] == 1:
            after = "stale"
        return dict(outcome="edit", summary="Evidence " + key + " " + digest(task["goal"]),
                    edits=[dict(path=key, before="", after=after)])

    def run_turns(self, prompts, timeout, schema):
        reviewing = schema is dev.REVIEW
        total = self.counts
        total["batches"] += 1
        replies = {}
        for slot, prompt in prompts.items():
            if not reviewing:
                require(not set(parents(slot)).intersection(prompts), "concurrent dependency")
            total["review_bytes" if reviewing else "author_bytes"] += len(prompt.encode())
            total["schema_bytes"] += len(encode(schema).encode())
            self.dispatch_event(slot, "sending", None)
            total["acks"] += 1
            turn = f"turn-{total['acks']}"
            self.dispatch_event(slot, "started", turn)
            if self.case == "recover":
                self.dispatch_event(slot, "started", turn)
                total["duplicate_acks"] += 1
            data = json.loads(prompt[prompt.index('{"team_plan":'):])
            result = self.answer(slot, data, reviewing)
            if not reviewing:
                self.latest[slot] = result
            replies[slot] = encode(result)
            total["reply_bytes"] += len(replies[slot].encode())
            self.dispatch_event(slot, "verified", replies[slot])
            total["verified"] += 1
            if ((self.case == "recover" and total["verified"] == 22)
                    or (self.case == "extend_resume" and total["verified"] == 19)):
                raise Pause
        return replies


def controls(stack, mode):
    run, brief, batch = dev.Checkpoint.run, dev.brief, dev.review_batch

    def serial(cp, rpc, prompts, timeout, schema, **kwargs):
        replies = {}
        for key, prompt in prompts.items():
            replies.update(run(cp, rpc, {key: prompt}, timeout, schema, **kwargs))
        return replies

    def full(*args, **kwargs):
        kwargs["review"] = True
        return brief(*args, **kwargs)

    def inline(*args):
        bundle = batch(*args)
        if isinstance(bundle, dev.IndexedReview):
            bundle.bundles.clear()
        return bundle

    if mode == "serial":
        stack.enter_context(patch.object(dev.Checkpoint, "run", serial))
    if mode == "full":
        stack.enter_context(patch.object(dev.TeamCatalog, "project", lambda self, plan, *args: plan))
        stack.enter_context(patch.object(dev, "brief", full))
        stack.enter_context(patch.object(dev, "review_batch", inline))


def exercise(case, mode):
    require(case in CASES and mode in MODES, "unknown fixture")
    totals = Counter(fetch_bytes=0, pages=0, neighbors_read=0, restarts=0)
    keys = [f"t{i}" for i in range(2 if case == "low" else 10)]
    waves = [keys[:8], keys[8:]] if case in ("extend", "extend_resume") else [keys]
    expected = {"rules": RULE}
    wave_ms, wave_turns = [], []
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
        controls(stack, mode)
        base = Path(tmp).resolve()
        root = base / "project"
        root.mkdir()
        (root / "rules").write_bytes(RULE)
        if case == "tail":
            # Seed the same accepted first wave outside the timed interval.
            # None of its dispatch records or original prompts go to the second wave.
            for k in keys[:8]:
                expected[k] = value(assignment(k, keys[:8], case),
                                    [expected[p].decode() for p in parents(k)]).encode()
                (root / k).write_bytes(expected[k])
            waves = [keys[8:]]
        for index, wave in enumerate(waves):
            folder = base / f"run{index}"
            folder.mkdir()
            plan = dict(GLOBAL, tasks=[assignment(k, wave, case) for k in reversed(wave)])
            args = SimpleNamespace(plan=base / "input.json", resume=False, codex="unused", timeout=120)
            dev.write_json(args.plan, plan)
            fixture = Fixture(plan, root, case, totals)
            with patch.object(dev, "PeerRPC", lambda *a, **kw: nullcontext(fixture)):
                before = totals["verified"]
                start = time.perf_counter_ns()
                result = dict(run_dir=str(folder))
                try:
                    dev.run(args, root, folder, result)
                except Pause:
                    totals["restarts"] += 1
                    args.resume = True
                    result = dict(run_dir=str(folder))
                    dev.run(args, root, folder, result)
                wave_ms.append((time.perf_counter_ns() - start) / 1e6)
                wave_turns.append(totals["verified"] - before)
            require(result["status"] == "applied" and result["evidence"].keys() == set(wave), "receipt")
            for k in wave:
                again = case == "recover" and k in ("t0", "t4", "t7", "t9")
                require(fixture.authored[k] == 1 + again and
                        fixture.reviewed[k] == 1 + (case == "recover"), "redundant or missing dispatch")
                task = assignment(k, wave, case)
                expected[k] = value(task, [expected[p].decode() for p in parents(k)]).encode()
                totals["edges"] += len(parents(k))
            require({p.name: p.read_bytes() for p in root.iterdir()} == expected, "incorrect committed output")
    size = sum(v for k, v in totals.items() if k.endswith("_bytes"))
    return dict(totals, outputs=sum(map(len, waves)), wire_bytes=size, ms=sum(wave_ms),
                wave_ms=wave_ms, wave_turns=wave_turns,
                candidate=digest("".join(expected[k].decode() for k in keys)), tokens=None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--case", action="append", choices=CASES, help="Limit to one or more cases")
    parser.add_argument("--mode", action="append", choices=MODES, help="Limit to one or more controls")
    args = parser.parse_args()
    modes = tuple(dict.fromkeys(args.mode or MODES))
    if args.repeat < 1:
        parser.error("positive repeat required")
    for case in args.case or CASES:
        times = {mode: [] for mode in modes}
        for i in range(args.repeat):
            offset = i % len(modes)
            for mode in modes[offset:] + modes[:offset]:
                gc.collect()
                times[mode].append(exercise(case, mode)["wave_ms"])
        for mode in modes:
            gc.collect()
            tracemalloc.start()
            row = exercise(case, mode)
            peak = tracemalloc.get_traced_memory()[1]
            tracemalloc.stop()
            row.pop("ms")
            row.pop("wave_ms")
            by_wave = [round(statistics.median(values), 3) for values in zip(*times[mode])]
            total = round(statistics.median(map(sum, times[mode])), 3)
            print(encode(dict(case=case, mode=mode, median_ms=total, wave_median_ms=by_wave,
                              python_peak_bytes=peak, **row)), flush=True)


if __name__ == "__main__":
    main()
