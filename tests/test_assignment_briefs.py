"""Exercise V1 assignment scope at the transport boundary."""
import json
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import develop


def payload(prompt):
    for index, char in enumerate(prompt):
        if char == "{":
            try:
                return json.loads(prompt[index:])
            except ValueError:
                pass
    raise AssertionError("Missing request JSON")


class AssignmentBriefs(unittest.TestCase):
    def test_author_and_review_scope(self):
        common = dict(goal="Team goal", deliverables=["Team output"], acceptance=["Team test"])
        tasks = {k: dict(id=k, title="Task " + k, goal="Goal " + k,
                         files=[k + ".txt"], deliverables=["Output " + k],
                         acceptance=["Test " + k]) for k in ("api", "ui", "docs", "audit")}
        tasks["api"]["read_files"] = ["Rules.md"]
        tasks["ui"]["read_files"] = ["api.txt"]
        tasks["audit"].update(role="check", files=[], read_files=["ui.txt", "rules.md"])
        related = {"api": {"ui", "audit"}, "ui": {"api", "audit"}, "docs": set(), "audit": {"ui", "api"}}
        plan = dict(common, tasks=list(tasks.values()), profile={})
        before = {p: b"old" for task in tasks.values() for p in (*task["files"], *task.get("read_files", ()))}
        proposals = {k: dict(outcome="satisfied", summary="Verified " + k, edits=[])
                     for k in tasks}
        proposals["api"] = dict(outcome="edit", summary="Changed API",
                                edits=[dict(path="api.txt", before="old", after="new")])
        roots = iter(tasks)
        authors, reviews = {}, {}

        def turns(prompts, timeout, schema):
            reviewing = schema == develop.REVIEW
            self.assertEqual(schema, develop.REVIEW if reviewing else develop.PROPOSAL)
            fields = {"approved", "reason"} if reviewing else {"outcome", "summary", "edits"}
            self.assertEqual(set(schema["properties"]), fields)
            self.assertEqual(set(schema["required"]), fields)
            answers = {}
            for root, prompt in prompts.items():
                body = payload(prompt)
                if reviewing:
                    key = body["review_assignment"]["id"]
                    self.assertNotEqual(key, root)
                    reviews[key] = body
                    answer = dict(approved=True, reason="Checked candidate")
                else:
                    authors[root] = body
                    answer = proposals[root]
                answers[root] = json.dumps(answer)
            return answers

        rpc = SimpleNamespace(start_root=lambda **kwargs: next(roots), run_turns=turns)
        with tempfile.TemporaryDirectory() as tmp:
            develop.collaborate(rpc, plan, before, Path(tmp), time.monotonic() + 10,
                                {}, project="sample")

        for batch, reviewing in ((authors, False), (reviews, True)):
            self.assertEqual(batch.keys(), tasks.keys())
            for key, body in batch.items():
                with self.subTest(task=key, review=reviewing):
                    field = "assignment" if key == "audit" else "your_assignment"
                    own = body["review_assignment" if reviewing else field]
                    for name, value in tasks[key].items():
                        self.assertEqual(own[name], value)
                    team = body["team_plan"]
                    for name, value in common.items():
                        self.assertEqual(team[name], value)
                    rows = team["tasks"]
                    others = tasks.keys() - {key}
                    with self.subTest(scope="neighbors"):
                        self.assertCountEqual([row["id"] for row in rows], others)
                    if reviewing:
                        self.assertEqual(body["proposal"], proposals[key])
                        self.assertEqual(body["neighbors"], {k: proposals[k] for k in others})
                    encoded = json.dumps(body)
                    for marker in (own["goal"], *own["deliverables"], *own["acceptance"]):
                        with self.subTest(unique=marker):
                            self.assertEqual(encoded.count(json.dumps(marker)), 1)
                    for row in rows:
                        label = row["id"]
                        if label == key:
                            continue
                        task = tasks[label]
                        self.assertEqual(row["files"], task["files"])
                        self.assertEqual(row.get("read_files", []), task.get("read_files", []))
                        if reviewing or label in related[key]:
                            self.assertEqual(row["goal"], task["goal"])
                            self.assertEqual(row["deliverables"], task["deliverables"])
                            self.assertEqual(row["acceptance"], task["acceptance"])
                        else:
                            for marker in (task["goal"], *task["deliverables"], *task["acceptance"]):
                                self.assertNotIn(marker, encoded)


if __name__ == "__main__":
    unittest.main()
