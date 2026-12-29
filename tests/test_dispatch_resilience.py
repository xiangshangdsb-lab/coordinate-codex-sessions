"""Offline interrupted V1 batches. All send and history events are synthetic."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from develop_checkpoint import Checkpoint, _digest, dispatch_status
from peer_rpc import PeerRPCError


class DispatchResilience(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.path = self.folder / "dispatch.json"
        self.rpc = Mock(team_members=True, supports_dispatch_events=True, dispatch_event=None)
        self.authors = {"a": "draft A", "b": "draft B"}
        self.reviews = {"a": "review B", "b": "review A"}

    def deliver(self, actor, turn, text):
        self.rpc.dispatch_event(actor, "sending", None)
        self.rpc.dispatch_event(actor, "started", turn)
        self.rpc.dispatch_event(actor, "verified", text)

    def authors_done(self):
        def send(*args):
            # A turn ID is scoped to its own root.
            for actor in self.authors:
                self.deliver(actor, "first", actor)
            return {"a": "a", "b": "b"}

        self.rpc.run_turns.side_effect = send
        cp = Checkpoint(self.folder, {})
        cp.run(self.rpc, self.authors, 30, {}, stage="author")
        return cp

    def resume_review(self):
        cp = Checkpoint(self.folder, {}, resume=True)
        self.assertEqual(cp.run(self.rpc, self.authors, 30, {}, stage="author"), {"a": "a", "b": "b"})
        return cp.run(self.rpc, self.reviews, 30, {}, stage="review")

    def test_lost_ack_cannot_bind_an_earlier_batch_even_after_a_second_restart(self):
        cp = self.authors_done()

        def interrupted(*args):
            self.deliver("b", "second", "kept")
            self.rpc.dispatch_event("a", "sending", None)
            raise KeyboardInterrupt

        self.rpc.run_turns.side_effect = interrupted
        with self.assertRaises(KeyboardInterrupt):
            cp.run(self.rpc, self.reviews, 30, {}, stage="review")
        self.rpc.run_turns = Mock(side_effect=AssertionError("unexpected resend"))
        for turn_id in ("first", "second"):
            self.rpc.find_turn.return_value = dict(status="completed", turn_id=turn_id, output="stale")
            with self.assertRaises(PeerRPCError) as error:
                self.resume_review()
            self.assertEqual(error.exception.completed_replies, {"b": "kept"})
        self.rpc.find_turn.assert_called_once()
        self.rpc.run_turns.assert_not_called()

    def test_restart_rejects_a_reused_live_ack_even_in_a_disconnect_drain(self):
        self.authors_done()

        def send(*args):
            self.deliver("b", "second", "kept")
            self.rpc.dispatch_event("a", "sending", None)
            try:
                self.rpc.dispatch_event("a", "started", "first")
            except PeerRPCError:
                # The transport preserves its original fault during a drain.
                pass
            self.rpc.dispatch_event("a", "verified", "stale")
            raise PeerRPCError("disconnected", completed_replies={"a": "stale", "b": "kept"})

        self.rpc.run_turns.side_effect = send
        for _ in range(2):
            with self.assertRaises(PeerRPCError) as error:
                self.resume_review()
            self.assertEqual(error.exception.completed_replies, {"b": "kept"})
        self.assertEqual(self.rpc.run_turns.call_count, 2)
        self.rpc.find_turn.assert_not_called()
        self.assertNotIn("stale", self.path.read_text(encoding="utf-8"))

    def test_already_saved_duplicate_identity_cannot_credit_a_second_verdict(self):
        cp = self.authors_done()

        def send(*args):
            for actor in self.reviews:
                self.deliver(actor, "second", "ok")
            return dict.fromkeys(self.reviews, "ok")

        self.rpc.run_turns.side_effect = send
        cp.run(self.rpc, self.reviews, 30, {}, stage="review")
        self.assertEqual(self.resume_review(), dict.fromkeys(self.reviews, "ok"))
        old = json.loads(self.path.read_bytes())
        old["data"]["batches"][1]["sent"]["a"] = "first"
        old["sha256"] = _digest(old["data"])
        self.path.write_text(json.dumps(old), encoding="utf-8")
        with self.assertRaises((PeerRPCError, ValueError)):
            self.resume_review()
        self.assertEqual(self.rpc.run_turns.call_count, 2)
        self.rpc.find_turn.assert_not_called()

    def test_compact_status_counts_failed_once_without_erasing_earlier_evidence(self):
        prompts = {str(i): f"review {i}" for i in range(10)}
        workers = [dict(task="task-" + actor, reviewer_thread_id=actor) for actor in prompts]
        context = dict(workspace="fixture", workers=workers)
        for with_empty in (False, True):
            with self.subTest(with_empty=with_empty):
                folder = self.folder / str(with_empty)
                folder.mkdir()
                raw = {actor: "private-" + actor for actor in prompts}
                if with_empty:
                    raw.update({"0": None, "1": None})

                def send(*args):
                    for actor, text in raw.items():
                        if text is not None:
                            self.deliver(actor, "initial", text)
                    # A later conflicting terminal frame invalidated one reply.
                    raise PeerRPCError("conflict", completed_replies=dict(raw), failed_turns={"0": "conflict"})

                self.rpc.run_turns.side_effect = send
                with self.assertRaises(PeerRPCError):
                    Checkpoint(folder, context).run(self.rpc, prompts, 30, {}, stage="review")
                path = folder / "dispatch.json"
                before = path.read_bytes()
                self.assertEqual(json.loads(before)["data"]["batches"][0]["answers"], raw)
                expected = dict(total=10, received=9, failed=1, waiting_for=[], stage="review")
                if with_empty:
                    expected.update(received=8, empty=1)
                self.assertEqual(dispatch_status(folder, "fixture", workers), expected)
                self.assertEqual(path.read_bytes(), before)

    def test_ten_tasks_restart_preserves_constraints_and_only_sends_untouched_peers(self):
        prompts = {str(i): f"共用验收 🧪\r\nTask {i}: retain these spaces  " for i in range(10)}
        delivered = {}

        def send(batch, *args):
            for actor, text in batch.items():
                self.assertNotIn(actor, delivered)
                self.assertEqual(text.split("\n", 1)[1], prompts[actor])
                delivered[actor] = text
                if actor == "5":
                    self.rpc.dispatch_event(actor, "sending", None)
                    raise KeyboardInterrupt
                self.deliver(actor, "initial", actor)
            return {actor: actor for actor in batch}

        self.rpc.run_turns.side_effect = send
        with self.assertRaises(KeyboardInterrupt):
            Checkpoint(self.folder, {}).run(self.rpc, prompts, 30, {}, stage="author")

        def resume(tasks):
            cp = Checkpoint(self.folder, {}, resume=True)
            return cp.run(self.rpc, tasks, 30, {}, stage="author")

        with self.assertRaises(ValueError):
            resume({**prompts, "9": prompts["9"].rstrip()})
        self.rpc.find_turn.assert_not_called()
        for receipt in (None, dict(turn_id="original", status="inProgress", live=True),
                        dict(turn_id="other", status="completed", output="wrong")):
            self.rpc.find_turn.return_value = receipt
            with self.assertRaises(PeerRPCError):
                resume(prompts)
            self.assertEqual(len(delivered), 6)
        self.rpc.find_turn.return_value = dict(turn_id="original", status="completed", output="5")
        for _ in range(2):
            self.assertEqual(resume(prompts), {key: key for key in prompts})
        self.assertEqual(set(delivered), set(prompts))
        self.assertEqual(self.rpc.run_turns.call_count, 2)
