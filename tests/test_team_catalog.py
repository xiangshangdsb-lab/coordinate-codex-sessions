"""Dispatch, page and replay synthetic V1 plans without starting a host."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import develop as dev


def plan(n, *, graph=True):
    tasks = [dict(id=f"t{i}", files=[f"unit/{i}"], goal=f"Job {i}", acceptance=[f"Rule {i}"])
             for i in range(n)]
    if graph:
        for task in tasks:
            task["depends_on"] = []
    return dict(goal="Shared goal", tasks=tasks)


def page(batch, digest, offset):
    parts = []
    while offset is not None:
        item = json.loads(batch.read(dict(sha256=digest, offset=offset)))
        parts.append(item["text"])
        offset = item["next_offset"]
    body = "".join(parts)
    if hashlib.sha256(body.encode()).hexdigest() != item["item_sha256"]:
        raise AssertionError("Invalid item digest")
    return json.loads(body)


class CatalogTest(unittest.TestCase):
    def test_large_independent_plan_and_long_chain_preflight(self):
        raw = plan(2048)
        p = dev.parse_plan(raw)
        report = dev.planning_report(p)
        self.assertEqual(report["prompt_version"], 10)
        self.assertEqual(len(report["author_batches"][0]), 2048)
        self.assertEqual(report["reviewers"]["t2047"], "t0")
        self.assertEqual(dev.restore_plan(p), p)
        for i, row in enumerate(raw["tasks"][:-1]):
            row["depends_on"] = [f"t{i+1}"]
        self.assertEqual(dev.author_batches(dev.parse_plan(raw)["tasks"]), [[f"t{i}"] for i in reversed(range(2048))])
        raw["tasks"][-1]["depends_on"] = ["t0"]
        with self.assertRaisesRegex(ValueError, "Cyclic"):
            dev.parse_plan(raw)

    def test_prefix_and_case_conflicts_still_rejected(self):
        for one, two in (("SRC", "src/sub/x"), ("src/sub/x", "Src"), ("src/foo", "SRC/FOO")):
            raw = plan(12, graph=False)
            raw["tasks"][0]["files"] = [one]
            raw["tasks"][-1]["files"] = [two]
            with self.assertRaisesRegex(ValueError, "Overlapping"):
                dev.parse_plan(raw)

    def test_legacy_signatures_and_version_mismatch(self):
        for graph, version in ((True, 7), (False, 6)):
            old = dev.parse_plan(plan(10, graph=graph))
            dev.check_graph_version(old, version)
            self.assertEqual(dev.wave_version(old), 10)
            with self.assertRaises(ValueError):
                dev.check_graph_version(dev.parse_plan(plan(11, graph=graph)), version)
        with self.assertRaises(ValueError):
            dev.check_graph_version(dev.parse_plan(plan(8)), 10)

    def test_odd_wave_dependency_joint_check_paging_and_resume(self):
        raw = plan(21)
        tasks = raw["tasks"]
        tasks[0].update(depends_on=["t20"], read_files=["unit/20"])
        tasks[2].update(role="check", files=[])
        tasks[4]["goal"] = "original evidence 😀\n" * 1800
        raw["review_scope"] = dict(complete=True, reuse=True, joints=[
            dict(id="remove", members=["t0", "t10"], acceptance="remove the last item")])
        p = dev.parse_plan(raw)
        before = {path: None for t in tasks for path in t["files"]}
        ids = [t["id"] for t in tasks]
        start = iter(ids)
        rpc = SimpleNamespace(start_root=lambda **kw: next(start), profiles={}, permissions={},
                              resume_root=lambda expected, **kw: expected, supports_dispatch_events=True,
                              dispatch_event=None)
        calls, digests, seen = [], [], set()

        def send(prompts, timeout, schema):
            review = schema is dev.SCOPED_REVIEW
            self.assertTrue(rpc.require_root_evidence)
            calls.append(len(prompts))
            answers = {}
            for root, text in prompts.items():
                data = json.loads(text.splitlines()[-1])
                task = data.get("review_assignment") or data.get("your_assignment") or data["assignment"]
                k = task["id"]
                self.assertNotIn((k, review), seen)
                seen.add((k, review))
                self.assertEqual(task, tasks[ids.index(k)])
                team = data["team_plan"]
                self.assertEqual(team["goal"], raw["goal"])
                self.assertEqual(team["review_scope"], raw["review_scope"])
                rows = {row["id"] for row in team["tasks"]}
                if k == "t0":
                    self.assertEqual(rows, {"t2", "t10", "t20"})
                    if not review:
                        self.assertEqual(set(data["upstream"]), {"t20"})
                if k == "t2":
                    self.assertEqual(rows, set(ids) - {"t2"})
                if k == "t1":
                    self.assertNotIn("original evidence", text)
                    digest = team["catalog_sha256"]
                    if digests:
                        with self.assertRaises(ValueError):
                            page(rpc.review_batch, digests[0], 0)
                    digests.append(digest)
                    entries = page(rpc.review_batch, digest, 0)
                    self.assertEqual([r["id"] for r in entries], ids)
                    record = page(rpc.review_batch, digest, entries[4]["offset"])
                    self.assertEqual(record["assignment"], tasks[4])
                    self.assertEqual("proposal" in record, review)
                    for bad in (False, -1, None, 1.5):
                        with self.assertRaises(ValueError):
                            rpc.review_batch.read(dict(sha256=digest, offset=bad))
                if review:
                    self.assertEqual(root, ids[(ids.index(k) + 1) % len(ids)])
                    contract = data["review_contract"]
                    self.assertEqual(set(data["neighbors"]), rows)
                    self.assertTrue(set(contract["sources"]) - {k} <= rows)
                    if k == "t0":
                        self.assertIn("+remove", contract["checks"])
                    answer = dict(approved=True, bounded=True, reason="checked",
                                  checks=[dict(id=name, status="PASS", evidence="proof " + k)
                                          for name in contract["checks"]])
                else:
                    answer = dict(outcome="satisfied", summary="proof " + k, edits=[])
                answers[root] = json.dumps(answer)
                for event, value in (("sending", None), ("started", f"turn-{len(seen)}"), ("verified", answers[root])):
                    rpc.dispatch_event(root, event, value)
                if len(seen) == 32:
                    raise KeyboardInterrupt
            return answers

        rpc.run_turns = send
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder).resolve()
            result = {}
            with self.assertRaises(KeyboardInterrupt):
                dev.collaborate(rpc, p, before, path, time.monotonic()+60, result, project="fixture",
                                context=dict(plan=p))
            self.assertIsNone(rpc.review_batch)
            context = dev.load_context(path)
            self.assertEqual(context["prompt_version"], 10)
            dev.collaborate(rpc, p, before, path, time.monotonic()+60, result, project="fixture",
                            context=context, resume=True)
            self.assertIsNone(rpc.review_batch)
            self.assertEqual(calls, [20, 1, 21, 10])
            self.assertEqual(len(seen), 42)
            self.assertEqual(len(set(digests)), 2)
            self.assertEqual(sum(len(r["checks"]) for r in result["evidence"].values()), 22)

    def test_shared_paths_paging_and_new_candidate_invalidates_prior_directory(self):
        raw = plan(128, graph=False)
        raw["tasks"][1]["read_files"] = ["UNIT/0"]
        p = dev.parse_plan(raw)
        proposals = {task["id"]: dict(outcome="satisfied", summary="evidence" * 20, edits=[])
                     for task in p["tasks"]}
        batch = dev.TeamCatalog(p, proposals)
        self.assertEqual(batch.project(p, "t0")["tasks"], [p["tasks"][1]])
        self.assertEqual(batch.project(p, "t1")["tasks"], [p["tasks"][0]])
        self.assertEqual(batch.digests, dev.ReviewBatch(proposals).digests)
        self.assertIn(16000, batch.pages)
        rows = page(batch, batch.index_sha256, 0)
        self.assertEqual(len(rows), 128)
        self.assertEqual(page(batch, batch.index_sha256, rows[-1]["offset"])["proposal"], proposals["t127"])
        other = dev.TeamCatalog(p, dict(proposals, t127=dict(proposals["t127"], summary="revised")))
        with self.assertRaises(ValueError):
            page(other, batch.index_sha256, rows[0]["offset"])
        with self.assertRaises(ValueError):
            page(batch, batch.index_sha256, 2)
        self.assertEqual(batch.project(p, "t3")["tasks"], [])

    def test_legacy_and_current_bytes_on_fixed_examples(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
        import measure_catalog
        import measure_ten_tasks
        self.assertEqual(measure_catalog.collect(10, current=False)[0], [list(p) for p in measure_ten_tasks.measure(10, 6)[1]])
        self.assertEqual(measure_catalog.collect(2, current=False), measure_catalog.collect(2))
        for graph in (False, True):
            for n, ratio in [(10, .85), (32, .55)]:
                def cost(current):
                    return sum(len(t.encode()) for t, _ in measure_catalog.collect(n, graph=graph, current=current)[0])
                self.assertLess(cost(True), cost(False) * ratio)

    def test_scoped_veto_rechecks_all_sources_but_carries_unrelated_receipts(self):
        raw = plan(11)
        raw["tasks"][10].update(depends_on=["t0"])
        raw["review_scope"] = dict(complete=True, reuse=True, joints=[
            dict(id="shared", members=["t0", "t7"], acceptance="both visible")])
        p = dev.parse_plan(raw)
        before = {t["files"][0]: None for t in p["tasks"]}
        ids = [t["id"] for t in p["tasks"]]
        starts = iter(ids)
        rpc = SimpleNamespace(start_root=lambda **kw: next(starts))
        sent, rounds = [], 0

        def run(prompts, timeout, schema):
            nonlocal rounds
            answers = {}
            review = schema is dev.SCOPED_REVIEW
            rounds += int(review)
            sent.append(set())
            for root, text in prompts.items():
                data = json.loads(text.splitlines()[-1])
                if not review:
                    answer = dict(outcome="satisfied", summary=f"revision {rounds}", edits=[])
                    key = root
                else:
                    key = data["review_assignment"]["id"]
                    self.assertNotEqual(root, key)
                    contract = data["review_contract"]
                    if key in {"t0", "t7", "t10"}:
                        self.assertEqual(set(contract["sources"]), {"t0", "t7", "t10"})
                        self.assertEqual(set(data["neighbors"]), set(contract["sources"]) - {key})
                        self.assertEqual(set(data["snapshot"]["baseline_sha256"]), {"unit/0", "unit/7", "unit/10"})
                    ok = key != "t0" or rounds > 1
                    answer = dict(approved=ok, bounded=True, reason="check",
                                  checks=[dict(id=k, status="PASS" if ok else "FAIL", evidence="checked")
                                          for k in contract["checks"]])
                sent[-1].add(key)
                answers[root] = json.dumps(answer)
            return answers

        rpc.run_turns = run
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder).resolve()
            workspace = directory / "workspace"
            workspace.mkdir()
            (workspace / "unit").mkdir()
            directory = directory / "run"
            directory.mkdir()
            result, bindings = {}, {}
            baseline = {}
            dev.freeze(workspace, directory, p, bindings=bindings, baseline=baseline)
            context = dict(plan=p, workspace=str(workspace), bindings=bindings, baseline=baseline)
            dev.collaborate(rpc, p, before, directory, time.monotonic()+60, result, project="fixture", context=context)
            self.assertEqual(sent, [set(ids[:-1]), {"t10"}, set(ids), {"t0"}, {"t10"}, {"t0", "t7", "t10"}])
            self.assertEqual(sum("origin" in r for r in result["evidence"].values()), 8)

    def test_long_shared_read_and_audit_keep_paging_but_actual_sources_are_inline(self):
        raw = plan(10, graph=False)
        for row in raw["tasks"]:
            row["read_files"] = ["rules"]
        raw["tasks"][0]["read_files"].append("unit/1")
        raw["tasks"][9].update(files=[], role="check")
        p = dev.parse_plan(raw)
        tasks = p["tasks"]
        proposals = {t["id"]: dict(outcome="edit", summary="Checked", edits=[
            dict(path=t["files"][0], before="", after="test()\n" * 3000)]) for t in tasks[:-1]}
        proposals["t9"] = dict(outcome="satisfied", summary="audited", edits=[])
        batch = dev.TeamCatalog(p, proposals)
        snap = dev.snapshot_fingerprints({}, {})
        for i in (0, 9):
            text = dev.review_for(batch, p, tasks[i], snap, "/draft", 6)
            # Only the review target and its direct input need full edits.
            self.assertEqual(text.count("test()"), 6000 if i == 0 else 0)
            data = json.loads(text.splitlines()[-1])
            if i == 0:
                self.assertEqual(data["neighbors"]["t1"], proposals["t1"])
            info = data["neighbors"]["t4"]
            self.assertEqual(page(batch, data["team_plan"]["catalog_sha256"], info["offset"]),
                             dict(assignment=tasks[4], proposal=proposals["t4"]))
