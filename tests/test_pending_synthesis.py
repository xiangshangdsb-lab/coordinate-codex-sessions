"""A pending stage may outlive both the transport and optional peer metadata."""
import json
import unittest

import test_research_resume as resume
from test_research_resume import auto


class PendingSynthesis(unittest.TestCase):
    def finished_board(self):
        # Reuse a real reviewed SQLite board, with no live host or model calls.
        case = resume.SynthesisRecovery()
        self.addCleanup(case.doCleanups)
        case.setUp()
        request = case.directory / "request.json"
        auto.write_json(request, dict(auto.load(request), team_members=True))
        (case.directory / "summary-turn.json").unlink(missing_ok=True)
        case.host.turns.clear()
        case.host.answer = case.valid_summary
        return case

    def test_missing_peer_metadata_does_not_make_pending_synthesis_fresh(self):
        for retry in (False, True):
            for empty in (False, True):
                with self.subTest(retry=retry, empty=empty):
                    case = self.finished_board()
                    path = case.directory / "result.json"
                    pending = dict(auto.load(path), status="synthesis_pending", synthesis_retry=retry)
                    lead = pending.pop("peers")[0]["thread_id"]
                    if empty:
                        pending["peers"] = []
                    auto.write_json(path, pending)
                    before = case.counts.copy()
                    code, summary = auto.main(case.resume)
                    self.assertEqual(case.counts, before)
                    self.assertEqual((code, summary["status"]), (1, "error"))
                    self.assertEqual(auto.load(path)["status"], "synthesis_pending")
                    # A later history page can still settle the original request.
                    suffix = "-retry" if retry else ""
                    marker = f"coordination-summary-{case.directory.name}{suffix}-1"
                    answer = {"conclusion": "Supported", "limits": [],
                              "basis": [{"route": "first", "finding": "Checked"}]}
                    case.host.turns[lead, marker] = {"status": "completed", "turn_id": "original",
                                                     "output": json.dumps(answer)}
                    self.assertEqual(auto.main(case.resume)[1]["status"], "completed")
                    self.assertEqual(auto.load(path)["synthesis"], answer)
                    self.assertEqual(case.counts, before)

    def test_explicit_retry_after_failed_synthesis_opens_one_new_stage(self):
        case = self.finished_board()
        code, summary = auto.main(case.retry)
        self.assertEqual((code, summary["status"]), (0, "completed"), summary)
        self.assertTrue(auto.main(case.resume)[1]["historical"])
        self.assertEqual(auto.main(case.retry)[0], 1)
        self.assertEqual(case.counts, {"work": 1, "review": 1, "summary": 3})
        self.assertEqual([marker for _, marker in case.host.turns],
                         [f"coordination-summary-{case.directory.name}-retry-1"])


if __name__ == "__main__":
    unittest.main()
