"""Read retry metadata and latest revision evidence from a real task board."""

import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from test_research_reliability import Host, review, route, work
import auto
import auto_run


class ResearchHistory(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)
        self.plan = auto.normalize({"goal": "Compare", "acceptance": "Check evidence",
                                    "routes": [route("target"), route("other")]}, self.path)
        self.runner = auto_run.Run(self.plan, self.path, Host(None), 60, 2, 1)
        self.runner.setup()
        self.runner.ensure_peers()
        self.runner.seed_tasks()
        self.task = {"id": "target", "attempt": 2}

    @staticmethod
    def add(conn, stage, *, attempt=2, state="applied", task_id="target", inputs=None,
            output="{}", error=None):
        return conn.execute(
            "INSERT INTO dispatches(task_id, attempt, stage, actor, state, prompt, inputs, output, error) "
            "VALUES (?, ?, ?, 'a', ?, ?, ?, ?, ?)",
            (task_id, attempt, stage, state, "Archived prompt " * 1000,
             auto_run.encode(inputs or {}), output, error),
        ).lastrowid

    def test_retry_history_omits_bodies_but_keeps_counts_versions_and_last_error(self):
        with auto_run.transaction(self.runner.db) as conn:
            self.add(conn, "review", attempt=1, state="rejected", error="Old attempt")
            old = self.add(conn, "review", state="rejected", inputs={"other": 17}, error="Old candidate")
            candidate = self.add(conn, "work")
            changed = self.add(conn, "review", state="rejected", inputs={"other": 16}, error="Old inputs")
            first = self.add(conn, "review", state="rejected", inputs={"other": 17}, error="First error")
            applied = self.add(conn, "review", inputs={"other": 17})
            last = self.add(conn, "review", state="rejected", inputs={"other": 17}, error="Latest error")
            self.add(conn, "recheck", state="rejected", error="Different stage")
            self.add(conn, "review", task_id="other", state="rejected", error="Other task")
        before = self.runner.db.read_bytes()

        def metadata_only(action, table, column, *_):
            if action == sqlite3.SQLITE_READ and table == "dispatches" and column in ("prompt", "output"):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        with auto_run.transaction(self.runner.db, write=False) as conn:
            conn.set_authorizer(metadata_only)
            history = self.runner.dispatch_history(conn, self.task, "review")
            self.assertEqual([row["id"] for row in history], [old, changed, first, applied, last])
            self.assertEqual(len(history), 5)
            self.assertEqual(history[-1]["error"], "Latest error")
            failures = self.runner.review_failures(history, {"id": candidate}, [
                {"from_route": "other", "source_dispatch_id": 17}])
            self.assertEqual([row["id"] for row in failures], [first, last])
            self.assertEqual(failures[-1]["error"], "Latest error")
            self.assertEqual(self.runner.dispatch_history(conn, {**self.task, "attempt": 3}, "review"), [])
        self.assertEqual(self.runner.db.read_bytes(), before)

    def test_revision_context_fetches_only_latest_applied_evidence_per_stage(self):
        context = {"cross_route_context": []}
        latest_work = work(context, findings="Latest work with complete evidence")
        del latest_work["disposition"]  # Legacy submissions still receive the unknown fallback.
        expected = {
            "recheck": review(context, verdict="revise", note="Latest late evidence"),
            "review": review(context, verdict="revise", note="Latest independent review"),
            "audit": {"observation": "Retain unknown historical stages"},
            "work": {**latest_work, "disposition": "unknown"},
        }
        with auto_run.transaction(self.runner.db) as conn:
            for attempt in range(1, 7):
                self.add(conn, "work", attempt=attempt, output=auto_run.encode(work(context, findings=f"Old {attempt}")))
                self.add(conn, "review", attempt=attempt, output=auto_run.encode(review(context, note=f"Old {attempt}")))
                self.add(conn, "recheck", attempt=attempt, output=auto_run.encode(review(context, note=f"Old late {attempt}")))
                self.add(conn, "audit", attempt=attempt, output=auto_run.encode({"old": attempt}))
            self.add(conn, "work", attempt=7, output=auto_run.encode(latest_work))
            self.add(conn, "audit", attempt=2, output=auto_run.encode(expected["audit"]))
            self.add(conn, "review", attempt=2, output=auto_run.encode(expected["review"]))
            self.add(conn, "recheck", attempt=1, output=auto_run.encode(expected["recheck"]))
            for stage in expected:
                self.add(conn, stage, attempt=8, state="rejected", output="Invalid newer reply")
                self.add(conn, stage, task_id="other", output="Other route reply")
        returned = []

        def count_evidence(cursor, values):
            row = sqlite3.Row(cursor, values)
            returned.append((row["stage"], len(row["output"])))
            return row

        with auto_run.transaction(self.runner.db, write=False) as conn:
            conn.row_factory = count_evidence
            actual = self.runner.revision_context(conn, self.task)
        self.assertEqual(actual, expected)
        self.assertEqual(list(actual), list(expected))
        self.assertEqual([stage for stage, _ in returned], list(expected))
        self.assertEqual(sum(size for _, size in returned), sum(
            len(auto_run.encode(value)) for value in (expected["recheck"], expected["review"], expected["audit"], latest_work)))

    def test_retry_history_matches_current_candidate_and_exact_input_versions(self):
        context = [{"from_route": "other", "source_dispatch_id": 17}]
        with auto_run.transaction(self.runner.db) as conn:
            for stage in ("review", "recheck"):
                with self.subTest(stage=stage):
                    for generation in range(3):
                        candidate = self.add(conn, "work")
                        wrong_version = self.add(conn, stage, state="rejected", inputs={"other": 16})
                        current = self.add(conn, stage, state="rejected", inputs={"other": 17},
                                           error=f"Generation {generation}")
                        history = self.runner.dispatch_history(conn, self.task, stage)
                        failures = self.runner.review_failures(history, {"id": candidate}, context)
                        self.assertEqual([row["id"] for row in failures], [current])
                        self.assertEqual(failures[-1]["error"], f"Generation {generation}")
                        self.assertIn(wrong_version, [row["id"] for row in history])
                    self.assertEqual(len(history), 6)
                    self.assertEqual(self.runner.review_failures(history, None, context), [])

    def test_revision_context_keeps_empty_and_malformed_history_behavior(self):
        with auto_run.transaction(self.runner.db) as conn:
            self.assertEqual(self.runner.revision_context(conn, self.task), {})
            for stage in ("work", "review", "recheck", "audit"):
                with self.subTest(stage=stage):
                    conn.execute("DELETE FROM dispatches")
                    self.add(conn, stage, output="Malformed latest applied evidence")
                    with self.assertRaises(json.JSONDecodeError):
                        self.runner.revision_context(conn, self.task)
                    value = work({"cross_route_context": []}) if stage == "work" else {"note": "Complete evidence"}
                    self.add(conn, stage, output=auto_run.encode(value))
                    self.assertEqual(self.runner.revision_context(conn, self.task),
                                     {stage: value} if stage in ("review", "recheck") else {})

    def test_pending_dispatches_keep_their_full_payload_and_order(self):
        expected = []
        with auto_run.transaction(self.runner.db) as conn:
            for state in ("ready", "sent", "buffered"):
                output = auto_run.encode({"full": f"Saved {state} reply"})
                key = self.add(conn, "review", state=state, inputs={"other": 17},
                               output=output, error="Saved error")
                expected.append({"id": key, "task_id": "target", "attempt": 2, "stage": "review",
                                 "actor": "a", "state": state, "prompt": "Archived prompt " * 1000,
                                 "inputs": '{"other":17}', "sends": 0, "output": output, "error": "Saved error"})
            self.add(conn, "review", state="applied")
        with auto_run.transaction(self.runner.db, write=False) as conn:
            self.assertEqual(self.runner.pending(conn), expected)

    def test_resume_keeps_latest_full_revision_and_completed_work(self):
        path = self.path / "resume"
        plan = auto.normalize({"goal": "Compare", "acceptance": "Check evidence",
                               "routes": [route("target")]}, self.path)
        works, reviews, previous = [], [], []

        def answer(item):
            context = item["context"]
            if "submission" in context:
                self.assertEqual(context["submission"], works[-1])
                value = review(context, verdict="revise" if len(reviews) < 2 else "accept",
                               note=f"Independent review {len(reviews) + 1}")
                value["checks"][0]["evidence"] = "Full independent evidence. " * 30
                reviews.append(value)
                return value
            previous.append(context["previous_version"])
            value = work(context, findings=f"Candidate {len(works) + 1}")
            value["evidence"][0]["observation"] = "Full work evidence. " * 30
            works.append(value)
            return value

        class StopAfterRevisedWork(Host):
            def run_turns(self, prompts, **options):
                result = super().run_turns(prompts, **options)
                if len(works) == 2:
                    raise KeyboardInterrupt
                return result

        first = StopAfterRevisedWork(answer)
        with self.assertRaises(KeyboardInterrupt):
            auto_run.run(plan, path, first, timeout_seconds=30, max_rounds=3)
        db = path / "board.sqlite3"
        with auto_run.transaction(db, write=False) as conn:
            pending = self.runner.pending(conn)
        self.assertEqual(len(pending), 1)
        self.assertEqual((pending[0]["stage"], pending[0]["state"]), ("work", "sent"))
        self.assertIn("Full independent evidence.", pending[0]["prompt"])
        resumed = Host(answer)
        resumed.turns.update(first.turns)
        result = auto_run.run(plan, path, resumed, timeout_seconds=30, max_rounds=3)
        self.assertEqual(result["status"], "completed", result["message"])
        self.assertEqual(len(works), 3, "A host-confirmed completed candidate must not be repeated")
        self.assertEqual(len(reviews), 3)
        self.assertEqual(previous, [{}, {"review": reviews[0], "work": works[0]},
                                    {"review": reviews[1], "work": works[1]}])
        self.assertEqual(result["routes"][0]["submission"], works[-1])
        self.assertEqual(result["routes"][0]["review"], reviews[-1])
        with auto_run.transaction(db, write=False) as conn:
            rows = conn.execute("SELECT * FROM dispatches ORDER BY id").fetchall()
            self.assertEqual(self.runner.pending(conn), [])
        self.assertEqual(len(rows), 6)
        self.assertTrue(all(row["state"] == "applied" for row in rows))
        self.assertEqual(rows[2]["prompt"], pending[0]["prompt"])
        for index in range(0, len(rows), 2):
            self.assertNotEqual(rows[index]["actor"], rows[index + 1]["actor"])


if __name__ == "__main__":
    unittest.main()
