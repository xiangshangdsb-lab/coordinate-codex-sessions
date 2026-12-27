"""Keep rejected peer replies as diagnosis without accepting or repeating them."""

from collections import Counter
import json
from pathlib import Path
import tempfile
import unittest

from test_research_reliability import Host, review, route, work
import auto
import auto_run


_UNSET = object()


class RejectedEvidence(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)

    def invalid_once(self, stage, *, count=1, pause=None, raw_reply=_UNSET, seeds=None):
        folder = tempfile.TemporaryDirectory(dir=self.path)
        self.addCleanup(folder.cleanup)
        path = Path(folder.name)
        plan = auto.normalize({"goal": "Retain evidence", "acceptance": "Independent checks",
                               "routes": [route("target"), *([route("sibling")] if count == 2 else [])]},
                              path if seeds is None else self.path)
        if seeds is not None:
            # Freeze only the closed, pre-dispatch board. Every rejection,
            # correction and review still runs against its own on-disk DB.
            if count not in seeds:
                seed = auto_run.Run(plan, path, Host(None), 30, 2, 1)
                seed.setup()
                seed.ensure_peers()
                seed.seed_tasks()
                with auto_run.transaction(seed.db, write=False) as conn:
                    self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "delete")
                    self.assertFalse(conn.execute("SELECT 1 FROM dispatches").fetchone())
                self.assertFalse(list(path.glob("board.sqlite3-*")))
                seeds[count] = seed.db.read_bytes()
            else:
                (path / "board.sqlite3").write_bytes(seeds[count])
        calls = Counter()
        rejected = []

        def answer(item):
            context = item["context"]
            role = "review" if "submission" in context else "work"
            name = item["route"]["id"]
            calls[name, role] += 1
            value = review(context) if role == "review" else work(context)
            if name == "target" and role == stage and calls[name, role] == 1:
                value["checks" if role == "review" else "evidence"] = []
                value["note" if role == "review" else "findings"] = "Rejected diagnostic evidence: 保留完整原文"
                rejected.append(json.dumps(value))
            return value

        class Interruptible(Host):
            def __init__(self, interrupt):
                super().__init__(answer)
                self.interrupt = interrupt

            def run_turns(self, prompts, **options):
                target = None
                for root, prompt in prompts.items():
                    item = json.loads(prompt.split("Project task: ", 1)[1])
                    role = "review" if "submission" in item["context"] else "work"
                    if (item["route"]["id"], role) == ("target", stage):
                        target = root
                        break
                if target is not None and self.interrupt == "before_correction" and calls["target", stage] == 1:
                    raise KeyboardInterrupt
                outputs = super().run_turns(prompts, **options)
                if target is not None and calls["target", stage] == 1:
                    if raw_reply is not _UNSET:
                        outputs[target] = rejected[-1] = raw_reply
                        self.turns[target, prompts[target].splitlines()[0]]["output"] = raw_reply
                    if self.interrupt == "after_reply":
                        raise KeyboardInterrupt
                return outputs

        host = Interruptible(pause)
        if pause:
            with self.assertRaises(KeyboardInterrupt):
                auto_run.run(plan, path, host, timeout_seconds=30)
            resumed = Interruptible(None)
            resumed.turns.update(host.turns)
            host = resumed
        result = auto_run.run(plan, path, host, timeout_seconds=30)
        with auto_run.transaction(path / "board.sqlite3", write=False) as conn:
            history = [dict(row) for row in conn.execute("SELECT * FROM dispatches ORDER BY id")]
        self.assertEqual(result["status"], "completed", result["message"])
        self.assertEqual(calls["target", stage], 2)
        self.assertEqual(calls["target", "work" if stage == "review" else "review"], 1)
        self.assertEqual(len(history), count * 2 + 1)
        if count == 2:
            self.assertEqual(calls["sibling", "work"], 1)
            self.assertEqual(calls["sibling", "review"], 1)
        self.assertTrue(all(row["sends"] <= auto_run.MAX_SENDS for row in history))
        failed = [row for row in history if row["state"] == "rejected"]
        self.assertEqual(len(failed), 1)
        self.assertIsNone(result["routes"][0]["last_dispatch_error"])
        self.assertNotIn("Rejected diagnostic evidence", auto.report(result))
        self.assertTrue(all(row["owner"] != row["reviewer"] for row in result["routes"]))
        return failed[0], rejected[0]

    def test_single_invalid_work_and_review_keep_original_reply(self):
        for stage in ("work", "review"):
            with self.subTest(stage=stage):
                failed, raw = self.invalid_once(stage)
                self.assertEqual(failed["output"], raw)

    def test_batch_rejection_keeps_the_same_reply(self):
        for stage in ("work", "review"):
            with self.subTest(stage=stage):
                failed, raw = self.invalid_once(stage, count=2)
                self.assertEqual(failed["output"], raw)

    def test_resume_preserves_replies_before_and_after_recording_the_rejection(self):
        seeds = {}
        for stage in ("work", "review"):
            for count in (1, 2):
                for pause in ("after_reply", "before_correction"):
                    with self.subTest(stage=stage, routes=count, pause=pause):
                        failed, raw = self.invalid_once(stage, count=count, pause=pause, seeds=seeds)
                        self.assertEqual(failed["output"], raw)

    def test_rejection_keeps_existing_size_and_encoding_guards(self):
        fixtures = (("oversize", "x" * 160_010, "x" * 160_001),
                    ("unicode", "Unencodable \udcff", "Unencodable \\udcff"),
                    ("missing", None, None), ("nontext", {"not": "text"}, None))
        seeds = {}
        for name, raw, expected in fixtures:
            for stage in ("work", "review"):
                for count in (1, 2):
                    with self.subTest(fixture=name, stage=stage, routes=count):
                        failed, _ = self.invalid_once(stage, count=count, raw_reply=raw, seeds=seeds)
                        self.assertEqual(failed["output"], expected)
                        self.assertTrue(failed["error"])
                        self.assertLessEqual(len(failed["error"]), 1000)
                        if failed["output"] is not None:
                            failed["output"].encode("utf-8")
                            self.assertLessEqual(len(failed["output"]), 160_001)

    def test_invalid_answers_keep_the_same_bounded_retry_budget_after_resume(self):
        for stage in ("work", "review"):
            with self.subTest(stage=stage):
                path = self.path / stage
                plan = auto.normalize({"goal": "Bounded correction", "acceptance": "Independent checks",
                                       "routes": [route("target")]}, self.path)
                calls = Counter()
                rejected = []

                def answer(item):
                    context = item["context"]
                    role = "review" if "submission" in context else "work"
                    calls[role] += 1
                    value = review(context) if role == "review" else work(context)
                    if role == stage:
                        value["checks" if role == "review" else "evidence"] = []
                        value["note" if role == "review" else "findings"] = f"Rejected evidence {calls[role]}"
                        rejected.append(json.dumps(value))
                    return value

                host = Host(answer)
                result = auto_run.run(plan, path, host, timeout_seconds=30)
                self.assertEqual(result["status"], "blocked")
                self.assertEqual(calls[stage], auto_run.MAX_STAGE_TRIES)
                before = calls.copy()
                self.assertEqual(auto_run.run(plan, path, host, timeout_seconds=30)["status"], "blocked")
                self.assertEqual(calls, before)
                with auto_run.transaction(path / "board.sqlite3", write=False) as conn:
                    saved = list(conn.execute("SELECT output FROM dispatches WHERE state = 'rejected' ORDER BY id"))
                self.assertEqual([row["output"] for row in saved], rejected)


if __name__ == "__main__":
    unittest.main()
