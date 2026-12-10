"""Fault injection for standalone development waves."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import develop as work
from peer_rpc import MissingPeerAnswers, PeerRPCError


class UnattendedWave(unittest.TestCase):
    owner_root = "root-owner"
    peer_root = "root-peer"
    before = b"original owned contents\n"
    after = b"reviewed owned contents\n"
    unchanged = b"original baseline contents\n"
    external = b"external editor contents\n"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / "source"
        self.root.mkdir()
        self.owned = self.root / "owned.txt"
        self.baseline = self.root / "baseline.txt"
        self.owned.write_bytes(self.before)
        self.baseline.write_bytes(self.unchanged)
        self.plan = self.base / "plan.json"
        self.plan.write_text(json.dumps({
            "goal": "Update owned contents while preserving the validated baseline",
            "tasks": [
                {"id": "owner", "goal": "Edit owned contents", "files": [self.owned.name]},
                {"id": "peer", "goal": "Validate baseline contents", "files": [self.baseline.name]},
            ],
        }), encoding="utf-8")
        self.proposals = {
            self.owner_root: json.dumps({
                "outcome": "edit",
                "summary": "Update owned contents",
                "edits": [{
                    "path": self.owned.name,
                    "before": self.before.decode("utf-8"),
                    "after": self.after.decode("utf-8"),
                }],
            }),
            self.peer_root: json.dumps({
                "outcome": "satisfied",
                "summary": "Baseline contents already satisfy the assignment",
                "edits": [],
            }),
        }
        self.approvals = {
            root: json.dumps({"approved": True, "reason": f"Approved by {root}"})
            for root in self.proposals
        }

    def cli_args(self, directory, *action):
        return ["--workspace", str(self.root), "--run-dir", str(directory), *action]

    def run_wave(self, directory, review_batches=None):
        if review_batches is None:
            review_batches = [self.approvals]
        answers = iter(review_batches)

        def answer(prompts, timeout, schema):
            if schema == work.REVIEW:
                batch = next(answers, None)
                self.assertIsNotNone(batch, "Unexpected additional review dispatch")
                if isinstance(batch, PeerRPCError):
                    raise batch
                return batch
            self.assertEqual(schema, work.PROPOSAL)
            return {root: self.proposals[root] for root in prompts}

        with patch.object(work, "PeerRPC") as transport, redirect_stdout(io.StringIO()) as output, \
                redirect_stderr(io.StringIO()):
            rpc = transport.return_value.__enter__.return_value
            rpc.start_root.side_effect = [self.owner_root, self.peer_root]
            rpc.profiles = {}
            rpc.run_turns.side_effect = answer
            code = work.main(self.cli_args(directory, "--plan", str(self.plan)))

        receipt = json.loads(output.getvalue())
        self.assertEqual(receipt, work.load(directory / "result.json"))
        return code, receipt, rpc

    def assert_review_retry(self, rpc, retried_root):
        roots = {self.owner_root, self.peer_root}
        self.assertEqual(rpc.start_root.call_count, 2)
        turns = rpc.run_turns.call_args_list
        self.assertEqual(
            [(turn.args[2], set(turn.args[0])) for turn in turns],
            [(work.PROPOSAL, roots), (work.REVIEW, roots), (work.REVIEW, {retried_root})],
        )

        def payload(turn):
            prompt = turn.args[0][retried_root]
            start = prompt.index('{"team_plan":')
            return json.JSONDecoder().raw_decode(prompt, start)[0]

        self.assertEqual(payload(turns[1]), payload(turns[2]))

    def assert_workspace(self, owned, baseline):
        self.assertEqual(self.owned.read_bytes(), owned)
        self.assertEqual(self.baseline.read_bytes(), baseline)
        self.assertCountEqual(self.root.iterdir(), [self.owned, self.baseline])

    def assert_applied(self, code, receipt):
        self.assertEqual(code, 0, receipt)
        self.assertEqual(receipt["status"], "applied")
        workers = receipt["workers"]
        self.assertEqual(
            [(row["thread_id"], row["reviewer_thread_id"]) for row in workers],
            [(self.owner_root, self.peer_root), (self.peer_root, self.owner_root)],
        )
        for row in workers:
            verdict = receipt["evidence"][row["task"]]
            self.assertIs(verdict["approved"], True)
            self.assertEqual(verdict["review"], f"Approved by {row['reviewer_thread_id']}")
        self.assert_workspace(self.after, self.unchanged)

    def test_author_retry_does_not_consume_another_authors_revision(self):
        directory = self.base / "revision"
        initially_missing = {self.owner_root: self.proposals[self.owner_root]}
        correction = {self.peer_root: self.proposals[self.peer_root]}
        rejected = {**self.approvals, self.peer_root: '{"approved":false,"reason":"Use a more specific edit"}'}
        revised = json.loads(self.proposals[self.owner_root])
        revised["edits"][0].update(before="original", after="reviewed")
        revised["summary"] = "Only replace the first word"
        with patch.object(work, "PeerRPC") as transport, redirect_stdout(io.StringIO()) as out, \
                redirect_stderr(io.StringIO()):
            rpc = transport.return_value.__enter__.return_value
            rpc.start_root.side_effect = [self.owner_root, self.peer_root]
            rpc.profiles = {}
            rpc.run_turns.side_effect = [initially_missing, correction, rejected,
                                        {self.owner_root: json.dumps(revised)}, self.approvals]
            code = work.main(self.cli_args(directory, "--plan", str(self.plan)))
        self.assert_applied(code, json.loads(out.getvalue()))
        self.assertEqual([set(call.args[0]) for call in rpc.run_turns.call_args_list],
                         [set(self.proposals), {self.peer_root}, set(self.approvals),
                          {self.owner_root}, set(self.approvals)])
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(work.main(self.cli_args(directory, "--resume")), 0)

    def test_exhausted_author_does_not_get_a_third_attempt(self):
        directory = self.base / "exhausted"
        refusal = {**self.approvals, self.peer_root: '{"approved":false,"reason":"Changes still missing"}'}
        with patch.object(work, "PeerRPC") as transport, redirect_stdout(io.StringIO()) as out, \
                redirect_stderr(io.StringIO()):
            rpc = transport.return_value.__enter__.return_value
            rpc.start_root.side_effect = [self.owner_root, self.peer_root]
            rpc.profiles = {}
            rpc.run_turns.side_effect = [{self.peer_root: self.proposals[self.peer_root]},
                                        {self.owner_root: self.proposals[self.owner_root]}, refusal]
            code = work.main(self.cli_args(directory, "--plan", str(self.plan)))
        self.assertEqual(code, 1)
        self.assertIn("Changes still missing", json.loads(out.getvalue())["error"])
        self.assertEqual(rpc.run_turns.call_count, 3)
        self.assert_workspace(self.before, self.unchanged)

    def test_malformed_review_retries_only_its_independent_root(self):
        for case, reviewer, raw in [
            ("array", self.peer_root, "[]"),
            ("missing", self.owner_root, None),
            ("invalid-json", self.peer_root, "{"),
            ("non-boolean", self.owner_root, '{"approved": 1, "reason": "Accepted"}'),
            ("blank-reason", self.peer_root, '{"approved": true, "reason": "  "}'),
        ]:
            with self.subTest(case=case):
                self.owned.write_bytes(self.before)
                first_batch = dict(self.approvals)
                if raw is None:
                    del first_batch[reviewer]
                else:
                    first_batch[reviewer] = raw
                retry_batch = {reviewer: self.approvals[reviewer]}

                code, receipt, rpc = self.run_wave(self.base / case, [first_batch, retry_batch])

                self.assert_review_retry(rpc, reviewer)
                self.assert_applied(code, receipt)

    def test_missing_peer_answers_retains_completed_review(self):
        # The review path consumes the exception type and replies.
        missing = MissingPeerAnswers.__new__(MissingPeerAnswers)
        PeerRPCError.__init__(missing, "A reviewer completed without a final answer")
        missing.replies = {self.owner_root: self.approvals[self.owner_root]}
        retry = {self.peer_root: self.approvals[self.peer_root]}

        code, receipt, rpc = self.run_wave(self.base / "empty-final", [missing, retry])

        self.assert_review_retry(rpc, self.peer_root)
        self.assert_applied(code, receipt)
        self.assertEqual(set(receipt["evidence"]), {"owner", "peer"})
        self.assertEqual({row["round"] for row in receipt["evidence"].values()}, {1})

    def test_review_rejection_survives_disconnect_when_retrying_another_reviewer(self):
        directory = self.base / "review-disconnect"
        reason = "Approved API would break the invoice contract"
        refusal = json.dumps({"approved": False, "reason": reason})
        first = MissingPeerAnswers("one missing", {self.peer_root: refusal})
        code, receipt, rpc = self.run_wave(directory, [first, PeerRPCError("protocol stream closed")])
        self.assertEqual(code, 1)
        self.assertEqual(receipt["error"], "protocol stream closed")
        self.assert_review_retry(rpc, self.owner_root)
        self.assert_workspace(self.before, self.unchanged)
        self.assertFalse((directory / "transaction.json").exists())
        self.assertEqual(set(receipt["evidence"]), {"owner"})
        self.assertEqual(receipt["evidence"]["owner"]["review"], reason)
        self.assertFalse(receipt["evidence"]["owner"]["approved"])
        self.assertEqual(work.load(directory / "reviews-1.json"), receipt["evidence"])
        self.assertEqual(work.load(directory / "partial-reviews-1.json"), {self.peer_root: refusal})

    def test_transport_failure_does_not_retry_or_apply(self):
        directory = self.base / "interrupted"
        error = PeerRPCError(
            f"Peer turns failed: {self.owner_root} interrupted, "
            f"{self.peer_root} produced no final answer"
        )
        with patch.object(work, "install_one", wraps=work.install_one) as install:
            code, receipt, rpc = self.run_wave(directory, [error])

        self.assertEqual(code, 1, receipt)
        self.assertEqual(receipt["status"], "failed")
        self.assertEqual(receipt["error"], str(error))
        self.assertEqual(
            [turn.args[2] for turn in rpc.run_turns.call_args_list],
            [work.PROPOSAL, work.REVIEW],
        )
        install.assert_not_called()
        self.assertFalse((directory / "transaction.json").exists())
        self.assert_workspace(self.before, self.unchanged)

    def test_persistent_malformed_review_fails_cli_without_writing_source(self):
        directory = self.base / "unresolved"
        first_batch = {**self.approvals, self.peer_root: "[]"}
        retry_batch = {self.peer_root: "[]"}
        with patch.object(work, "install_one", wraps=work.install_one) as install:
            code, receipt, rpc = self.run_wave(directory, [first_batch, retry_batch])

        self.assertEqual(code, 1, receipt)
        self.assertEqual(receipt["status"], "failed")
        self.assertRegex(receipt["error"], r"(?i)review")
        self.assertRegex(receipt["error"], r"(?i)malformed|invalid|object")
        self.assert_review_retry(rpc, self.peer_root)
        install.assert_not_called()
        self.assertFalse((directory / "transaction.json").exists())
        self.assert_workspace(self.before, self.unchanged)

    def test_baseline_only_drift_during_install_rolls_back_owned_change(self):
        directory = self.base / "raced-install"
        journal_path = directory / "transaction.json"
        phases = []
        real_install = work.install_one
        real_write_json = work.write_json

        def record_journal(path, data):
            if path == journal_path:
                phases.append(data["phase"])
            real_write_json(path, data)

        def install_with_drift(*args, **kwargs):
            real_install(*args, **kwargs)
            self.assertEqual(self.owned.read_bytes(), self.after)
            self.baseline.write_bytes(self.external)

        with patch.object(work, "install_one", side_effect=install_with_drift) as install, \
                patch.object(work, "write_json", side_effect=record_journal):
            code, receipt, _ = self.run_wave(directory)

        install.assert_called_once()
        self.assertEqual(code, 1, receipt)
        self.assertEqual(receipt["status"], "failed")
        self.assertIn(self.baseline.name, receipt["error"])
        self.assertNotIn("committed", phases)
        self.assertEqual(phases[-1:], ["rolled_back"])
        journal = work.load(journal_path)
        self.assertEqual(journal["phase"], "rolled_back")
        self.assertIn(self.baseline.name, journal["baseline"])
        self.assertEqual([change["path"] for change in journal["changes"]], [self.owned.name])
        self.assert_workspace(self.before, self.external)

    def test_cold_committed_resume_detects_later_baseline_only_drift(self):
        directory = self.base / "committed"
        code, receipt, _ = self.run_wave(directory)
        self.assertEqual(code, 0, receipt)
        self.assertEqual(receipt["status"], "applied")
        journal_path = directory / "transaction.json"
        self.assertEqual(work.load(journal_path)["phase"], "committed")
        self.baseline.write_bytes(self.external)

        resumed = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(SCRIPTS / "develop.py"),
             *self.cli_args(directory, "--resume")],
            capture_output=True, encoding="utf-8", timeout=30,
        )

        self.assertEqual(resumed.returncode, 1, resumed.stdout + resumed.stderr)
        receipt = json.loads(resumed.stdout)
        self.assertEqual(receipt, work.load(directory / "result.json"))
        self.assertEqual(receipt["status"], "failed")
        self.assertIn(self.baseline.name, receipt["error"])
        self.assertEqual(work.load(journal_path)["phase"], "committed")
        self.assert_workspace(self.after, self.external)


if __name__ == "__main__":
    unittest.main(verbosity=2)
