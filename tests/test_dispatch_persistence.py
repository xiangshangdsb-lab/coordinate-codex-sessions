"""Durability boundaries for research dispatches, using a synthetic host."""

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

# The child also runs from an extracted DSH ZIP with isolated Python.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_research_reliability import Host, review, route, work
import auto
import auto_run
import board
from peer_rpc import PeerRPCError


def run(directory, peer, pair=False):
    routes = [route("one"), route("two")] if pair else [route("one")]
    plan = auto.normalize(dict(goal="Keep original work.", acceptance="Verify.", routes=routes), directory)
    return auto_run.run(plan, directory, peer, timeout_seconds=20, poll_interval=0)


def answer(data):
    ctx = data["context"]
    return review(ctx) if "submission" in ctx else work(ctx, findings=data["route"]["id"])


class Peer(Host):
    team_members = True
    supports_dispatch_events = True
    dispatch_event = None

    def __init__(self, directory, crash=None):
        super().__init__(answer)
        self.directory = directory
        self.crash = crash

    def run_turns(self, prompts, **options):
        outputs = {}
        for root, prompt in prompts.items():
            self.dispatch_event(root, "sending", None)
            if self.crash == "sending":
                os._exit(73)
            outputs.update(super().run_turns({root: prompt}, **options))
            key = root, prompt.partition("\n")[0]
            turn = "turn-" + key[1].split("-")[-1]
            self.turns[key]["turn_id"] = turn
            self.dispatch_event(root, "started", turn)
            if self.crash == "started":
                os._exit(73)
            self.dispatch_event(root, "verified", outputs[root])
            if self.crash == "verified":
                os._exit(73)
        if self.crash == "buffered":
            with auto_run.transaction(self.directory / "board.sqlite3") as conn:
                board.stop(conn, SimpleNamespace(actor="a"))
        return outputs


def crash_case(root, stage):
    run(root, Peer(root, stage), pair=stage == "buffered")
    if stage == "buffered":
        # Resume a paused board with both receipts already committed. Stop in
        # the middle of applying the first one, before the transaction commits.
        with auto_run.transaction(root / "board.sqlite3") as conn:
            board.resume(conn, SimpleNamespace(actor="a"))
        submit = board.submit

        def stop_after_submit(conn, args):
            submit(conn, args)
            os._exit(73)

        with patch.object(board, "submit", stop_after_submit):
            run(root, Peer(root), pair=True)
    raise RuntimeError("Expected hard exit")


class DispatchPersistence(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.db = self.root / "board.sqlite3"

    def crash(self, when):
        env = {key: os.environ[key] for key in ("PATH", "LANG", "PATHEXT", "SYSTEMROOT", "WINDIR") if key in os.environ}
        env.update(HOME=str(self.root), USERPROFILE=str(self.root), TMPDIR=str(self.root), TEMP=str(self.root),
                   TMP=str(self.root), CODEX_HOME=str(self.root / "codex"), DSH_HOME=str(self.root / "dsh"))
        child = subprocess.run(
            [sys.executable, "-I", "-S", "-B", "-X", "utf8", str(Path(__file__).resolve()),
             "--crash", str(self.root), when],
            cwd=self.root, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=30,
        )
        self.assertEqual(child.returncode, 73, child.stderr)

    def first_delivery(self):
        with auto_run.transaction(self.db, write=False) as conn:
            dispatch, = conn.execute(
                "SELECT d.state,d.sends,d.prompt,r.thread_id,r.turn_id,r.answer_sha256 "
                "FROM dispatches d LEFT JOIN dispatch_delivery r ON r.dispatch_id=d.id")
            return dispatch

    def recover(self, stage):
        state, sends, prompt, root, saved_id, digest = self.first_delivery()
        self.assertEqual((state, sends), ("sent", 1))
        self.assertIsNotNone(root)
        self.assertEqual(saved_id, None if stage == "sending" else "turn-1")
        output = json.dumps(work({"cross_route_context": []}, findings="one"))
        self.assertEqual(digest, hashlib.sha256(output.encode()).digest() if stage == "verified" else None)
        key = root, prompt.partition("\n")[0]
        receipt = {"status": "completed", "turn_id": "turn-1", "output": output}
        attempts = [None, None]  # Two successive restarts with a missing history page.
        if saved_id:
            attempts.append(dict(receipt, turn_id="later"))
        if digest:
            attempts.append(dict(receipt, output=output.replace("one", "bad")))
        for wrong in attempts:
            peer = Peer(self.root)
            if wrong:
                peer.turns[key] = wrong
            result = run(self.root, peer)
            self.assertEqual(result["status"], "transport_error")
            self.assertEqual(result["pending_deliveries"][0]["request_id"], key[1])
            self.assertEqual(peer.prompts, [])
        peer = Peer(self.root)
        peer.turns[key] = receipt
        result = run(self.root, peer)
        self.assertEqual(result["status"], "completed", result["message"])
        self.assertEqual(len(peer.prompts), 1)
        self.assertIn("submission", peer.prompts[0]["context"])
        task, = result["routes"]
        self.assertEqual(task["result"], "one")
        self.assertNotEqual(task["owner"], task["reviewer"])
        restart = Peer(self.root)
        self.assertEqual(run(self.root, restart)["routes"], result["routes"])
        self.assertFalse(restart.prompts)

    def test_hard_exit_before_pipe_write_cannot_prove_non_delivery(self):
        self.crash("sending")
        self.recover("sending")

    def test_hard_exit_after_ack_pins_the_turn(self):
        self.crash("started")
        self.recover("started")

    def test_hard_exit_after_verification_pins_the_original_answer(self):
        self.crash("verified")
        self.recover("verified")

    def test_missing_receipt_after_ack_is_not_a_legacy_dispatch(self):
        self.crash("started")
        with auto_run.transaction(self.db) as conn:
            conn.execute("DELETE FROM dispatch_delivery")
        with self.assertRaises(auto_run.AutoRunError):
            run(self.root, Peer(self.root))
        with auto_run.transaction(self.db, write=False) as conn:
            self.assertFalse(conn.execute("SELECT * FROM dispatch_delivery").fetchall())

    def test_verified_dispatch_needs_its_original_turn(self):
        self.crash("verified")
        with auto_run.transaction(self.db) as conn:
            conn.execute("UPDATE dispatch_delivery SET turn_id=NULL")
        with self.assertRaises(auto_run.AutoRunError):
            run(self.root, Peer(self.root))

    def test_acknowledged_turn_cannot_be_downgraded_before_recovery(self):
        self.crash("started")
        with auto_run.transaction(self.db) as conn:
            conn.execute("UPDATE dispatch_delivery SET turn_id=NULL")
        with self.assertRaises(auto_run.AutoRunError):
            run(self.root, Peer(self.root))

    def test_lost_digest_before_buffering_cannot_be_replaced_by_history(self):
        self.crash("verified")
        with auto_run.transaction(self.db) as conn:
            conn.execute("UPDATE dispatch_delivery SET answer_sha256=NULL")
        with self.assertRaises(auto_run.AutoRunError):
            run(self.root, Peer(self.root))

    def test_missing_verified_digest_cannot_downgrade_to_legacy_buffer(self):
        self.crash("buffered")
        with auto_run.transaction(self.db) as conn:
            conn.execute("UPDATE dispatch_delivery SET answer_sha256=NULL")
        peer = Peer(self.root)
        with self.assertRaises(auto_run.AutoRunError):
            run(self.root, peer, pair=True)
        self.assertFalse(peer.prompts)

    def test_a_recorded_send_cannot_revert_to_ready(self):
        self.crash("started")
        with auto_run.transaction(self.db) as conn:
            for change in ("state='ready', sends=0", "sends=sends+1", "state='sent', sends=sends+1"):
                with self.assertRaisesRegex(sqlite3.IntegrityError, "replayed"):
                    conn.execute("UPDATE dispatches SET " + change)
            # Model the same corruption on a legacy board lacking the guard.
            conn.execute("DROP TRIGGER require_send_authority")
            conn.execute("UPDATE dispatches SET state='ready', sends=0")
        with self.assertRaises(auto_run.AutoRunError):
            run(self.root, Peer(self.root))

    def test_receipt_rechecked_under_writer_lock_after_resuming_peer(self):
        self.crash("buffered")

        class Changed(Peer):
            def resume_root(self, root, **options):
                with auto_run.transaction(self.directory / "board.sqlite3") as conn:
                    conn.execute("DELETE FROM dispatch_delivery WHERE dispatch_id=1")
                    conn.execute("UPDATE dispatches SET output=replace(output,'one','bad') WHERE id=1")
                return super().resume_root(root, **options)

        peer = Changed(self.root)
        with self.assertRaises(auto_run.AutoRunError):
            run(self.root, peer, pair=True)
        self.assertFalse(peer.prompts)

    def test_corrupt_error_flag_cannot_turn_success_into_a_new_dispatch(self):
        self.crash("buffered")
        with auto_run.transaction(self.db) as conn:
            conn.execute("UPDATE dispatches SET error='damaged' WHERE id=1")
        peer = Peer(self.root)
        with self.assertRaises(auto_run.AutoRunError):
            run(self.root, peer, pair=True)
        self.assertFalse(peer.prompts)

    def test_verified_digest_does_not_override_permission_denial(self):
        self.crash("verified")

        class Denied(Peer):
            def find_turn(self, root, marker, **options):
                raise PeerRPCError("denied", failed_turns={root: "denied"})

        for peer in (Denied(self.root), Peer(self.root)):
            result = run(self.root, peer)
            self.assertEqual(result["status"], "peer_failed")
            self.assertFalse(peer.prompts)
            self.assertIsNone(result["routes"][0]["result"])

    def test_misplaced_saved_prompt_cannot_duplicate_a_ready_dispatch(self):
        class Stop(Peer):
            def run_turns(self, prompts, **options):
                raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            run(self.root, Stop(self.root), pair=True)
        with auto_run.transaction(self.db) as conn:
            first, second = conn.execute("SELECT id, prompt FROM dispatches WHERE state='ready' ORDER BY id")
            conn.execute("UPDATE dispatches SET prompt=? WHERE id=?", (second["prompt"], first["id"]))
        peer = Peer(self.root)
        with self.assertRaises(auto_run.AutoRunError):
            run(self.root, peer, pair=True)
        self.assertFalse(peer.prompts)
        with auto_run.transaction(self.db) as conn:
            conn.execute("UPDATE dispatches SET prompt=? WHERE id=?", (first["prompt"], first["id"]))
        result = run(self.root, peer, pair=True)
        self.assertEqual(result["status"], "completed")
        self.assertCountEqual([task["result"] for task in result["routes"]], ["one", "two"])
        self.assertEqual(len({marker for _, marker in peer.turns}), 4)

    def test_write_failure_during_send_intent_rolls_back_before_the_pipe(self):
        db = self.db

        class Interrupted(Peer):
            def run_turns(self, prompts, **options):
                with auto_run.transaction(db) as conn:
                    conn.execute("CREATE TRIGGER abort_send AFTER INSERT ON dispatch_delivery "
                                 "BEGIN SELECT RAISE(ABORT, 'write failed'); END")
                return super().run_turns(prompts, **options)

        blocked = Interrupted(self.root)
        result = run(self.root, blocked)
        self.assertEqual(result["status"], "transport_error")
        self.assertIn("write failed", result["message"])
        self.assertFalse(blocked.prompts)
        state, sends, prompt, root, saved_id, digest = self.first_delivery()
        self.assertEqual((state, sends, root, saved_id, digest), ("ready", 0, None, None, None))
        with auto_run.transaction(db) as conn:
            conn.execute("DROP TRIGGER abort_send")
        peer = Peer(self.root)
        self.assertEqual(run(self.root, peer)["status"], "completed")
        self.assertEqual(len(peer.prompts), 2)
        self.assertIn(prompt.partition("\n")[0], [marker for _, marker in peer.turns])

    def test_locked_writer_after_send_cannot_turn_a_lost_ack_into_a_retry(self):
        db = self.db
        connect = sqlite3.connect

        def bounded(*args, **kwargs):
            # Fail deterministically rather than consuming the host deadline.
            conn = connect(*args, **kwargs)
            conn.execute("PRAGMA busy_timeout=50")
            return conn

        class Contended(Peer):
            def run_turns(self, prompts, **options):
                root, = prompts
                self.dispatch_event(root, "sending", None)
                Host.run_turns(self, prompts, **options)
                self.turns.clear()  # Host history is unavailable after the write.
                with closing(connect(db)) as writer:
                    writer.execute("BEGIN IMMEDIATE")
                    self.dispatch_event(root, "started", "turn-1")
                raise AssertionError("A second writer should not have acquired the lock")

        peer = Contended(self.root)
        with patch("sqlite3.connect", side_effect=bounded):
            result = run(self.root, peer)
        self.assertEqual(result["status"], "transport_error")
        self.assertIn("locked", result["message"])
        self.assertEqual(len(peer.prompts), 1)
        self.recover("sending")

    def test_damaged_verified_buffer_cannot_be_reviewed_after_a_crash(self):
        self.crash("buffered")
        with auto_run.transaction(self.db) as conn:
            self.assertFalse(conn.execute("SELECT 1 FROM events WHERE kind='submit'").fetchone())
            original, = conn.execute("SELECT output FROM dispatches WHERE task_id='one' AND state='buffered'").fetchone()
            changed = original.replace('"one"', '"bad"')
            self.assertNotEqual(original, changed)
            conn.execute("UPDATE dispatches SET output=? WHERE task_id='one'", (changed,))
        peer = Peer(self.root)
        with self.assertRaises(auto_run.AutoRunError):
            run(self.root, peer, pair=True)
        self.assertEqual(peer.prompts, [])
        with auto_run.transaction(self.db) as conn:
            conn.execute("UPDATE dispatches SET output=? WHERE task_id='one'", (original,))
        result = run(self.root, peer, pair=True)
        self.assertEqual(result["status"], "completed")
        self.assertCountEqual([task["result"] for task in result["routes"]], ["one", "two"])
        self.assertEqual(len(peer.prompts), 2)
        self.assertTrue(all("submission" in data["context"] for data in peer.prompts))


if __name__ == "__main__":
    if sys.argv[1:2] == ["--crash"]:
        crash_case(Path(sys.argv[2]), sys.argv[3])
    unittest.main()
