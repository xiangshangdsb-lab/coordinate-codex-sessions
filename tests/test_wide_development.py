"""Protocol/serialization tests only. No model calls or host performance claims."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import develop


def assignments(n):
    return dict(goal="One shared goal", acceptance=["Global invariant"],
                tasks=[dict(id=f"t{i}", goal=f"Rule {i} " + "边界" * 150,
                            acceptance=[f"Keep exact value {i}"], files=[f"part{i}.txt"]) for i in range(n)])


class WideDevelopment(unittest.TestCase):
    def test_scoped_wire_budget_on_the_fixed_inputs(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
        import measure_ten_tasks
        old, _ = measure_ten_tasks.measure(10, 5)
        new, _ = measure_ten_tasks.measure(10, 6)
        self.assertEqual(new["author_bytes"], old["author_bytes"])
        self.assertEqual(new["indexed_neighbors"], 90)
        self.assertLess(new["review_bytes"], old["review_bytes"] * .70)
        self.assertLess(new["initial_prompt_bytes"], old["initial_prompt_bytes"] * .80)

    def test_large_waves_and_underflow_and_overlap_are_checked_before_dispatch(self):
        for n in (2, 8, 9, 10, 11, 128):
            self.assertEqual(len(develop.parse_plan(assignments(n))["tasks"]), n)
        for n in (0, 1):
            with self.assertRaises(ValueError):
                develop.parse_plan(assignments(n))
        plan = assignments(10)
        plan["tasks"][-1]["files"] = ["PART0.txt"]
        with self.assertRaisesRegex(ValueError, "Overlapping"):
            develop.parse_plan(plan)

    @patch.object(develop, "wave_version", return_value=6)
    def test_legacy_ten_task_wave_reviews_all_without_self_review_or_unrelated_full_text(self, version):
        plan = develop.parse_plan(assignments(10))
        tasks = {t["id"]: t for t in plan["tasks"]}
        before = {t["files"][0]: b"old" for t in tasks.values()}
        ids = iter(tasks)
        transport = SimpleNamespace(start_root=lambda **kw: next(ids))
        calls = []
        proposals = {label: dict(outcome="edit", summary="updated", edits=[
            dict(path=t["files"][0], before="old", after=label)]) for label, t in tasks.items()}

        def turns(prompts, timeout, schema):
            calls.append(set(prompts))
            reviewing = schema is develop.REVIEW
            answers = {}
            for root, prompt in prompts.items():
                payload = json.loads(prompt[prompt.index('{"team_plan":'):])
                self.assertEqual(payload["team_plan"]["acceptance"], plan["acceptance"])
                if not reviewing:
                    self.assertEqual(payload["your_assignment"], tasks[root])
                    answers[root] = json.dumps(proposals[root])
                    continue
                self.assertTrue(transport.require_root_evidence)
                task = payload["review_assignment"]
                label = task["id"]
                self.assertNotEqual(label, root)
                self.assertEqual(task, tasks[label])
                self.assertEqual(payload["proposal"], proposals[label])
                self.assertEqual(set(payload["neighbors"]), tasks.keys() - {label})
                for key, info in payload["neighbors"].items():
                    self.assertNotIn(tasks[key]["goal"], prompt)
                    digest = payload["index_sha256"]
                    page = json.loads(transport.review_batch.read({"sha256": digest, "offset": info["offset"]}))
                    self.assertIsNone(page["next_offset"])
                    raw = page["text"]
                    self.assertEqual(hashlib.sha256(raw.encode()).hexdigest(), page["item_sha256"])
                    self.assertEqual(json.loads(raw), dict(assignment=tasks[key], proposal=proposals[key]))
                answers[root] = json.dumps(dict(approved=True, reason="fixture"))
            return answers

        transport.run_turns = turns
        result = {}
        with tempfile.TemporaryDirectory() as tmp:
            changed = develop.collaborate(transport, plan, before, Path(tmp), time.monotonic()+30, result,
                                          project="fixture", context={"plan": plan})
            self.assertEqual(set(changed), set(before))
            self.assertEqual(calls, [set(tasks), set(tasks)])
            self.assertEqual(set(result["evidence"]), set(tasks))
            self.assertIsNone(transport.review_batch)
            checkpoint = develop.load(Path(tmp) / "dispatch.json")["data"]
            self.assertEqual(len(checkpoint["batches"]), 2)
            self.assertEqual(checkpoint["context"]["prompt_version"], 6)

    def test_large_dependency_and_check_remain_visible_and_legacy_v5_replays_in_full(self):
        plan = assignments(8)
        tasks = plan["tasks"]
        tasks[0]["read_files"] = ["shared", "part2.txt"]
        tasks[1]["read_files"] = ["SHARED"]
        tasks[3].update(files=[], role="check")
        tasks[4]["goal"] += "long" * 6000
        tasks[5]["read_files"] = ["part0.txt"]
        tasks[6]["goal"] = "tiny"
        proposals = {t["id"]: dict(outcome="satisfied", summary="verified", edits=[]) for t in tasks}
        snap = develop.snapshot_fingerprints({}, {})

        def make(version, index=0):
            batch = develop.review_batch(proposals, tasks, version)
            task = tasks[index]
            prompt = develop.review_for(batch, plan, task, snap, "/draft", version)
            return batch, prompt, json.loads(prompt.split("\n", 1)[1])

        old, text, prior = make(5)
        self.assertEqual(text, develop.review_prompt(plan, tasks[0], proposals["t0"],
                         old.neighbors("t0", tasks[0]["read_files"]), snap, "/draft", version=5))
        self.assertEqual(prior["team_plan"]["tasks"], tasks[1:])
        batch, text, data = make(6)
        rows = {t["id"]: t for t in data["team_plan"]["tasks"]}
        for i in (1, 2, 3, 5, 6):
            self.assertEqual(rows[f"t{i}"], tasks[i])
            self.assertEqual(data["neighbors"][f"t{i}"], proposals[f"t{i}"])
        self.assertEqual(data["snapshot"], snap)
        self.assertIn("review_read", text)
        self.assertNotIn(tasks[4]["goal"], text)
        digest = data["index_sha256"]
        pieces, offset = [], data["neighbors"]["t4"]["offset"]
        for bad in (False, offset + 1, -1):
            with self.assertRaises(ValueError):
                batch.read({"sha256": digest, "offset": bad})
        while offset is not None:
            page = json.loads(batch.read({"sha256": digest, "offset": offset}))
            pieces.append(page["text"])
            offset = page["next_offset"]
        self.assertGreater(len(pieces), 1)
        self.assertEqual(json.loads("".join(pieces))["assignment"], tasks[4])
        self.assertEqual(make(6, 3)[1], make(5, 3)[1])
        with self.assertRaises(ValueError):
            old.read({"sha256": digest, "offset": 0})
