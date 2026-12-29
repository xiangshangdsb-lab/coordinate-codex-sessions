"""Alternate offline V1 workloads against a verified release archive."""
import argparse
from collections import Counter
from contextlib import ExitStack, nullcontext
import hashlib
import json
import math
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
OLD = "d0966494d37b2628185387cdbe8cd3e89fb29bc794362dfa6dfcd1d17b3639c6"
BASELINES = {"v1.6.36": OLD, "v1.6.37": "b4a9383077c1b8fcb4ac84f50ba1f8f2ff9100f0168e47944385711be57701e0"}
CASES = ("mixed", "holdout", "long", "uncertain", "low", "upgrade")
MODES = ("full", "selective")
CLOCK = time.perf_counter_ns


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def instrument(stack, dev, folder, metrics):
    """Independent diagnostic samples. Nested timer values are not additive."""
    import auto
    import develop_checkpoint as cp
    import develop_review as scoped

    def timer(fn, label):
        def timed(*args, **kwargs):
            start = CLOCK()
            try:
                return fn(*args, **kwargs)
            finally:
                metrics[label] += (CLOCK() - start) / 1e6
        return timed

    def wrap(obj, name, field):
        stack.enter_context(patch.object(obj, name, timer(getattr(obj, name), field)))

    original = dev.settle_reviewed

    def settlement(*args, **kwargs):
        kwargs["check_approvals"] = timer(kwargs["check_approvals"], "approvals_ms")
        return original(*args, **kwargs)

    opened, write = Path.open, auto.write_text

    def observe(path, *args, **kwargs):
        stream = opened(path, *args, **kwargs)
        if path.parent == folder and stream.mode.startswith("r") and path.suffix == ".json":
            import os
            metrics["read_bytes"] += os.fstat(stream.fileno()).st_size
            metrics["reads"] += 1
        return stream

    def persist(path, text):
        write(path, text)
        if path.parent == folder:
            size = path.stat().st_size
            metrics["write_bytes"] += size
            metrics["writes"] += 1
            if path.name == "dispatch.json":
                metrics["dispatch_bytes"] += size

    stack.enter_context(patch.object(dev, "settle_reviewed", settlement))
    stack.enter_context(patch.object(Path, "open", observe))
    stack.enter_context(patch.object(auto, "write_text", persist))
    for obj, name, label in [
        (dev, "write_json", "record_ms"), (auto, "write_text", "persist_ms"),
        (cp.Checkpoint, "_save", "checkpoint_ms"), (cp, "_read", "load_checkpoint_ms"),
        (cp, "_signature", "prompt_hash_ms"), (dev, "review_digest", "review_hash_ms"),
        (scoped.ReviewMap, "__init__", "graph_ms"), (scoped.ReviewMap, "signatures", "signatures_ms"),
        (scoped, "digest", "scope_hash_ms"), (dev, "settle", "settle_ms")]:
        wrap(obj, name, label)


def fixture(lab, case):
    data = lab.scenario({"mixed": "pair", "low": "pair", "uncertain": "uncertain"}.get(case, "holdout"))
    if case == "long":
        data["plan"]["tasks"][0]["goal"] += "".join(
            f"目录资料 {i:05d} abcdefgh ijklmnop\r\n" for i in range(4800))
    if case == "low":
        data["plan"]["tasks"] = data["plan"]["tasks"][:2]
        data.update(joints=[], reject=None)
    if case == "mixed":
        data["reject"] = None
    return data


def long_reviews(lab, data):
    """Stop midway through ten long review replies, then after the revised draft."""
    data["protected"] = [row["id"] for row in data["plan"]["tasks"]]
    text = "".join(f'Row {i:04d} Δ4 / 0 | 复核票据 🟢 "ok"\r\n' for i in range(150))

    class InterruptedReview(lab.Transport):
        paused = False

        def respond(self, root, body, review):
            reply, keys = super().respond(root, body, review)
            if review:
                for item in reply["checks"]:
                    item["evidence"] += text
            return reply, keys

        def run_turns(self, prompts, timeout, schema):
            if schema is lab.dev.SCOPED_REVIEW and not self.paused:
                require(len(prompts) == 10, "expected ten independent reviewers")
                super().run_turns(dict(list(prompts.items())[:5]), timeout, schema)
                self.paused = True
                self.stats["restarts"] += 1
                raise lab.Pause
            return super().run_turns(prompts, timeout, schema)

    return InterruptedReview(data, "holdout")


def exercise(lab, folder, case, mode, sample, seed=None):
    dev = lab.dev
    data = fixture(lab, case)
    rpc = long_reviews(lab, data) if case == "answers" else lab.Transport(data, case)
    root = folder.parent / "project"
    draft = folder.parent / "draft.json"
    resume = seed is not None
    if resume:
        for name, value in seed.items():
            attr = getattr(rpc, name)
            if isinstance(attr, list):
                attr.extend(value)
            else:
                attr.update(value)
    else:
        root.mkdir()
        folder.mkdir()
        (root / "rules").write_bytes(lab.RULE)
        plan = json.loads(lab.encode(data["plan"]))
        plan["review_scope"] = dict(complete=True, reuse=mode == "selective", joints=data["joints"])
        for row in plan["tasks"]:
            row.update(work_units=data["costs"][row["id"]], keep_separate=row["id"] in data["protected"])
        draft.write_text(lab.encode(plan), encoding="utf-8")
    args = SimpleNamespace(plan=draft, resume=resume, codex="unused", timeout=90, auto_plan=not resume)
    result = dict(run_dir=str(folder))
    metrics = Counter()
    with ExitStack() as stack:
        stack.enter_context(patch.object(dev, "PeerRPC", lambda *a, **kw: nullcontext(rpc)))
        if sample == "detail":
            instrument(stack, dev, folder, metrics)
        if sample == "peak":
            tracemalloc.start()
            stack.callback(tracemalloc.stop)
        start = CLOCK()
        restart = start if resume else None
        stops = 2 if case == "answers" else int(bool(data["reject"]))
        for attempt in range(stops + 1):
            try:
                dev.run(args, root, folder, result)
                break
            except lab.Pause:
                if sample == "seed":
                    # Only synthetic transport state travels between interpreters.
                    return {k: getattr(rpc, k) for k in ("authors", "reviews", "stats", "latest", "witnesses",
                                                         "joint_calls", "revisited")}
                require(not resume and attempt < stops, "old verified answer was resent")
                restart = restart or CLOCK()
                result = dict(run_dir=str(folder))
                args.resume, args.auto_plan = True, False
        end = CLOCK()
        if sample == "peak":
            metrics["peak_bytes"] = tracemalloc.get_traced_memory()[1]
        elif sample == "time":
            metrics["total_ms"] = (end - start) / 1e6
            if restart:
                metrics["resume_ms"] = (end - restart) / 1e6
    require(result["status"] == "applied" and rpc.stats["restarts"] == stops, "bad recovery")
    expected = {name: rpc.value(k).encode() for k, row in rpc.rows.items() for name in row["files"]}
    require({p.name:p.read_bytes() for p in root.iterdir()} == dict(expected, rules=lab.RULE), "file drift")
    evidence = result["evidence"]
    proofs = {}
    for worker in result["workers"]:
        row = evidence[worker["task"]]
        require(row["approved"] and row["reviewer_thread_id"] == worker["reviewer_thread_id"]
                and worker["thread_id"] != worker["reviewer_thread_id"], "independent approval missing")
        for check in row["checks"]:
            require(check["id"] not in proofs and check["status"] == "PASS", "invalid criterion")
            proofs[check["id"]] = (row["reviewer_thread_id"], check["evidence"])
    require(len(proofs) == sum(len(t["acceptance"]) for t in rpc.rows.values()) + len(data["joints"]),
            "missing check")
    if case == "answers":
        expected = set(data["expected"]) if mode == "selective" else set(rpc.rows)
        carried = {k for k, row in evidence.items() if "origin" in row}
        require(rpc.revisited == expected and carried == set(rpc.rows) - expected and
                all(evidence[k]["origin"]["round"] == 1 for k in carried), "review provenance drift")
        require(sum(rpc.authors.values()) == 11 and sum(rpc.reviews.values()) == 10 + len(expected)
                and len(proofs) == 22 and rpc.stats["turns"] == 21 + len(expected), "repeated or missing work")
    counts = dict(turns=rpc.stats["turns"], wire=rpc.stats["wire_bytes"], reviewed=sum(rpc.reviews.values()),
                  proofs=len(proofs), proof_hash=lab.digest(lab.encode(proofs)),
                  review_hash=result["review_sha256"], tokens=None)
    return dict(counts=counts, metrics=metrics)


def worker(runtime):
    sys.path.insert(0, runtime)
    import develop
    sys.path.insert(0, str(HERE))
    import measure_review as lab
    require(lab.dev is develop and Path(develop.__file__).resolve().parent == Path(runtime), "wrong runtime")
    for line in sys.stdin:
        value = json.loads(line)
        value["folder"] = Path(value["folder"])
        print(json.dumps(exercise(lab, **value), default=sorted), flush=True)


def execute(proc, arguments):
    print(json.dumps(arguments), file=proc.stdin, flush=True)
    line = proc.stdout.readline()
    require(line, "measurement worker exited")
    return json.loads(line)


def run(args, old, new):
    for case in args.case or CASES:
        for mode in MODES:
            variants = ((args.baseline, old), ("current", new))
            records = {name: [] for name, _ in variants}
            counts, volumes = None, None
            sequence = ["warmup"] + ["time"] * args.repeat + ["detail"] * 3 + ["peak"]
            for i, sample in enumerate(sequence):
                for name, proc in variants[::(-1 if i % 2 else 1)]:
                    with tempfile.TemporaryDirectory() as tmp:
                        request = dict(case=case, folder=str(Path(tmp).resolve() / "run"), mode=mode)
                        if case == "upgrade":
                            request["seed"] = execute(old, dict(request, sample="seed"))
                        row = execute(proc, dict(request, sample=sample))
                    if counts is None:
                        counts = row["counts"]
                    require(row["counts"] == counts, "approval, wire or evidence drift")
                    if sample == "warmup":
                        continue
                    if sample == "detail":
                        calls = [row["metrics"][k] for k in ("reads", "writes")]
                        if args.baseline == "v1.6.37":
                            calls.extend(row["metrics"][k] for k in ("read_bytes", "write_bytes", "dispatch_bytes"))
                        if volumes is None:
                            volumes = calls
                        require(volumes == calls, "changed durability or read boundaries")
                    records[name].append(row["metrics"])
            if mode == "full":
                expected_proof = counts["proof_hash"]
            require(counts["proof_hash"] == expected_proof, "full and selective evidence differ")
            for name, rows in records.items():
                output = dict(case=case, mode=mode, runtime=name, **counts)
                for key in sorted(set().union(*rows)):
                    values = sorted(r[key] for r in rows if key in r)
                    output[key] = round(statistics.median(values), 3)
                    if key in ("total_ms", "resume_ms"):
                        output["p95_" + key] = round(values[math.ceil(.95*len(values))-1], 3)
                print(json.dumps(output, separators=(",", ":")), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", type=int, default=21)
    parser.add_argument("--case", choices=CASES + ("answers",), action="append")
    parser.add_argument("--baseline", choices=BASELINES, default="v1.6.36")
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("positive repeat required")
    archive = HERE.parent / "dist" / args.baseline / "codex-team.zip"
    require(hashlib.sha256(archive.read_bytes()).hexdigest() == BASELINES[args.baseline], "baseline package changed")
    with tempfile.TemporaryDirectory() as temp, ExitStack() as stack:
        with ZipFile(archive) as source:
            source.extractall(temp)

        def launch(path):
            proc = stack.enter_context(subprocess.Popen(
                [sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--worker", str(path)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="ascii"))
            stack.callback(proc.stdin.close)
            return proc

        run(args, launch(Path(temp).resolve() / "codex-team/scripts"), launch(HERE.parent / "scripts"))


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker"]:
        worker(sys.argv[2])
    else:
        main()
