"""Dependency contracts must hold before any host connection or project writes."""
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import develop as dev


def plan():
    tasks = [dict(id=k, files=[k], goal="  " + (k + "原文🙂\n") * 800,
                  read_files=["rules"], acceptance=[k + "  "]) for k in "abcde"]
    tasks[0].update(read_files=["rules", "b"], depends_on=["b", "e"])
    return dict(goal="  合并  ", deliverables=["\n汇总\n"], acceptance=[" retain  "], tasks=tasks)


class GraphTests(unittest.TestCase):
    def test_edges_and_exact_constraints_survive_round_trip(self):
        raw = plan()
        parsed = dev.parse_plan(raw)
        self.assertEqual(dev.wave_version(parsed), 7)
        self.assertEqual(parsed, dict(raw, profile={}))
        self.assertEqual(dev.parse_plan(json.loads(json.dumps(parsed, sort_keys=True))), parsed)
        self.assertEqual(dev.prompt_version({"prompt_version": 6}), 6)
        del raw["tasks"][0]["depends_on"]
        old = dev.parse_plan(raw)
        self.assertEqual(dev.wave_version(old), 6)
        self.assertEqual(old["goal"], "合并")

    def test_unknown_ambiguous_conflicting_or_cyclic_inputs(self):
        for bad in (None, "b", 1, ["a"], [True], ["B"], ["missing"], ["b", "b"], ["e"]):
            raw = plan()
            raw["tasks"][0]["depends_on"] = bad
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                dev.parse_plan(raw)
        for row in (dict(depends_on=["a"]), dict(files=["A"]), dict(files=["a/x"]),
                    dict(read_files=["a/x"]), dict(read_files=["A"]), dict(read_files=["Rules"])):
            raw = plan()
            raw["tasks"][1].update(row)
            with self.subTest(row=row), self.assertRaises(ValueError):
                dev.parse_plan(raw)

    def test_exact_bidirectional_edges_even_without_file_overlap(self):
        graph = dev.parse_plan(plan())
        tasks = graph["tasks"]
        before = {name: None for name in [*'abcde', 'rules']}
        answers = {k: dict(outcome="satisfied", summary=k * 18000, edits=[]) for k in "abcde"}
        batch = dev.review_batch(answers, tasks, 7)
        snap = dev.snapshot_fingerprints(before, {})
        for task, linked in zip(tasks, ["be", "a", "", "", "a"]):
            key = task["id"]
            parents = {k: answers[k] for k in task.get("depends_on", [])}
            author = dev.author_prompt(graph, task, before, "", "scratch", version=7, upstream=parents)
            review = dev.review_for(batch, graph, task, snap, "scratch", 7)
            for text in [author, review]:
                body = json.loads(text.split("\n", 1)[1])
                self.assertEqual(body["team_plan"]["acceptance"], graph["acceptance"])
                others = {t["id"]: t for t in body["team_plan"]["tasks"]}
                for row in tasks:
                    peer = row["id"]
                    if peer == key:
                        continue
                    if peer in linked:
                        self.assertEqual(others[peer], row)
                        if text == review:
                            self.assertEqual(body["neighbors"][peer], answers[peer])
                    else:
                        self.assertNotIn("goal", others[peer])
                        self.assertEqual(others[peer].get("depends_on"), row.get("depends_on"))
                        if text == review:
                            self.assertIn("offset", body["neighbors"][peer])
                if text == author:
                    self.assertEqual(body.get("upstream", {}), parents)

    def test_read_only_verifier_receives_candidate_and_frozen_inputs(self):
        raw = plan()
        raw["tasks"][0].update(role="check", files=[])
        graph = dev.parse_plan(raw)
        checker = graph["tasks"][0]
        parents = {k: dict(outcome="satisfied", summary=k, edits=[]) for k in ("b", "e")}
        with self.assertRaises(ValueError):
            dev.author_prompt(graph, checker, {}, "", ".", version=7, upstream={})
        text = dev.author_prompt(graph, checker, {"rules": b"1", "b": None}, "", ".",
                                 version=7, upstream=parents)
        body = json.loads(text.split("\n", 1)[1])
        self.assertEqual(body["upstream"], parents)
        self.assertEqual(body["baseline_sha256"], {"rules": dev.sha(b"1"), "b": None})
