"""Protected boards must fail closed even if a rolled-back runner is already open."""
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from test_delivery_recovery import Team
from test_research_reliability import route, work
from peer_rpc import PeerRPCError
import auto
import auto_run
import board


def sample(folder):
    return auto.normalize(dict(goal="Check", acceptance="Review", routes=[route("one"), route("two")],
                               peers=[dict(alias="a"), dict(alias="b")]), folder)


class LostBinding(Team):
    """Simulate the transport's failed ACK callback with a preserved reply."""
    count = 1

    def run_turns(self, prompts, **options):
        failed = {}
        for thread, prompt in list(prompts.items())[:self.count]:
            self.dispatch_event(thread, "sending", None)
            self.sent.append((thread, prompt.splitlines()[0]))
            failed[thread] = dict(binding_failed=True, turn_id="expected-" + thread,
                                  text=auto.encode(work({"cross_route_context": []})))
        raise PeerRPCError("Could not bind ACK", unverified_replies=failed)


def history(folder, wrong=False):
    peer = Team()
    with auto_run.transaction(folder / "board.sqlite3", write=False) as db:
        for root, prompt in db.execute(
                "SELECT thread_id,prompt FROM dispatches JOIN dispatch_delivery ON dispatch_id=id "
                "WHERE state='sent'"):
            peer.turns[root, prompt.splitlines()[0]] = dict(
                status="completed", turn_id="foreign" if wrong else "expected-" + root,
                output=auto.encode(work({"cross_route_context": []})))
    return peer


class DowngradeGuards(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name).resolve()
        self.db = self.directory / "board.sqlite3"
        self.plan = sample(self.directory)

    def ready(self):
        runner = auto_run.Run(self.plan, self.directory, Team(), 20, 2, 0)
        runner.setup()
        runner.ensure_peers()
        runner.seed_tasks()
        runner.schedule()

    def test_rolled_back_send_cannot_cross_a_lead_pause(self):
        self.ready()
        with auto_run.transaction(self.db) as db:
            board.stop(db, SimpleNamespace(actor="a"))
        with self.assertRaisesRegex(sqlite3.IntegrityError, "authorization"):
            with auto_run.transaction(self.db) as db:
                db.execute("UPDATE dispatches SET state='sent', sends=1, proof='T' "
                           "WHERE id=1 AND state='ready' AND sends=0")
        with auto_run.transaction(self.db) as db:
            board.resume(db, SimpleNamespace(actor="a"))
        peer = Team()
        self.assertEqual(auto_run.run(self.plan, self.directory, peer)["status"], "completed")
        self.assertEqual(len(peer.sent), 4)

    def test_old_receipt_writes_and_pending_senders_freeze_until_verified(self):
        peer = LostBinding()
        result = auto_run.run(self.plan, self.directory, peer, timeout_seconds=10, poll_interval=0)
        self.assertEqual(result["status"], "transport_error")
        self.assertEqual(len(peer.sent), 1)
        for sql in ("UPDATE dispatch_delivery SET turn_id='foreign' WHERE dispatch_id=1",
                    "UPDATE dispatches SET state='buffered', error=NULL WHERE id=1",
                    "UPDATE dispatches SET state='sent', sends=1, proof='T' WHERE id=2"):
            with self.subTest(sql=sql), self.assertRaisesRegex(sqlite3.IntegrityError, "binding"):
                with auto_run.transaction(self.db) as db:
                    db.execute(sql)
        for wrong in (True, False):
            peer = history(self.directory, wrong)
            recovered = auto_run.run(self.plan, self.directory, peer)
            self.assertEqual(recovered["status"], "transport_error" if wrong else "completed")
            self.assertEqual(len(peer.sent), 0 if wrong else 3)

    def test_second_binding_loss_in_same_recovery_does_not_repin_resolved_sibling(self):
        self.assertEqual(auto_run.run(self.plan, self.directory, LostBinding())["status"], "transport_error")
        second = LostBinding()
        second.turns.update(history(self.directory).turns)
        self.assertEqual(auto_run.run(self.plan, self.directory, second)["status"], "transport_error")
        self.assertEqual(len(second.sent), 1)
        retry = history(self.directory)
        self.assertEqual(auto_run.run(self.plan, self.directory, retry)["status"], "completed")
        self.assertEqual(len(retry.sent), 2)

    def test_same_owner_new_token_revokes_a_stale_send_without_copying_the_token(self):
        self.ready()
        with auto_run.transaction(self.db) as db:
            db.execute("UPDATE tasks SET token='rotated-secret' WHERE id='one'")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "authorization"):
            with auto_run.transaction(self.db) as db:
                db.execute("UPDATE dispatches SET state='sent', sends=1, proof='T' WHERE id=1")
        with auto_run.transaction(self.db, write=False) as db:
            self.assertNotIn("rotated-secret", str(tuple(db.execute(
                "SELECT error,prompt FROM dispatches WHERE id=1").fetchone())))
        self.assertEqual(auto_run.run(self.plan, self.directory, Team())["status"], "completed")

    def test_lost_plan_marker_still_freezes_old_receipt_and_reply_writes(self):
        for phase, effect in (("BEFORE", "SELECT RAISE(IGNORE)"),
                              ("AFTER", "UPDATE automation SET fingerprint=OLD.fingerprint")):
            with self.subTest(phase=phase), TemporaryDirectory() as tmp:
                folder = Path(tmp).resolve()
                plan = sample(folder)
                peer = LostBinding()
                auto_run.Run(plan, folder, peer, 20, 2, 0).setup()
                database = folder / "board.sqlite3"
                with auto_run.transaction(database) as db:
                    db.execute(f"CREATE TRIGGER fault {phase} UPDATE ON automation BEGIN {effect}; END")
                result = auto_run.run(plan, folder, peer)
                self.assertEqual(result["status"], "transport_error")
                with auto_run.transaction(database) as db:
                    db.execute("DROP TRIGGER fault")
                    self.assertTrue(db.execute("SELECT error FROM dispatches WHERE id=1").fetchone()[0])
                    for sql in ("UPDATE dispatch_delivery SET turn_id='wrong' WHERE dispatch_id=1",
                                "UPDATE dispatches SET state='buffered',error=NULL WHERE id=1"):
                        with self.assertRaisesRegex(sqlite3.IntegrityError, "binding"):
                            db.execute(sql)
                self.assertEqual(auto_run.run(plan, folder, history(folder))["status"], "completed")

    def test_aborted_marker_update_preserves_archive_and_conflict_guard(self):
        peer = LostBinding()
        self.ready()
        with auto_run.transaction(self.db) as db:
            db.execute("CREATE TRIGGER fault BEFORE UPDATE ON automation "
                       "BEGIN SELECT RAISE(ABORT, 'hold marker denied'); END")
        self.assertEqual(auto_run.run(self.plan, self.directory, peer)["status"], "transport_error")
        with auto_run.transaction(self.db) as db:
            db.execute("DROP TRIGGER fault")
            self.assertTrue(db.execute("SELECT error FROM dispatches WHERE id=1").fetchone()[0])
            self.assertEqual(db.execute("SELECT count(*) FROM events "
                                        "WHERE kind='unverified_peer_reply'").fetchone()[0], 1)
            with self.assertRaisesRegex(sqlite3.IntegrityError, "binding"):
                db.execute("UPDATE dispatch_delivery SET turn_id='wrong' WHERE dispatch_id=1")
        self.assertEqual(auto_run.run(self.plan, self.directory, history(self.directory))["status"], "completed")

    def test_drain_failure_cannot_clear_an_unbound_ack_or_resurrect_a_denied_answer(self):
        import json
        import sys
        from unittest.mock import Mock
        from uuid import UUID
        from peer_rpc import PeerRPC

        for mode in ("failed", "interrupted", "denied", "denied-empty"):
            with self.subTest(mode=mode), TemporaryDirectory() as tmp:
                folder = Path(tmp).resolve()
                plan = sample(folder)
                database = folder / "board.sqlite3"
                roots = [str(UUID(int=n)) for n in (100, 101)]
                rpc = PeerRPC(folder, codex=sys.executable, inherit_permissions=True)
                rpc.roots.update(roots)
                rpc.start_root = Mock(side_effect=roots)
                rpc.find_turn = Mock(return_value=None)
                rpc.host_permissions = Mock()
                rpc.host_permissions.parameters.return_value = {}
                rpc.rollout_paths[roots[0]] = str(folder / "synthetic")
                rpc._check_rollout_permissions = Mock(return_value=False)
                sent = []
                output = "" if mode == "denied-empty" else auto.encode(work({"cross_route_context": []}))

                def send(message, **options):
                    if message.get("method") != "turn/start":
                        return
                    root = message["params"]["threadId"]
                    sent.append(root)
                    turn_id = "expected-" + root
                    rpc.messages.put(dict(id=message["id"], result=dict(turn=dict(id=turn_id, threadId=root))))
                    status = "completed" if mode.startswith("denied") else mode
                    turn = dict(id=turn_id, status=status, error=dict(message="synthetic"),
                                items=[dict(type="agentMessage", text=output)])
                    rpc.messages.put(dict(method="turn/completed", params=dict(threadId=root, turn=turn)))
                    with auto_run.transaction(database) as db:
                        board.stop(db, SimpleNamespace(actor="a"))
                        db.execute("CREATE TRIGGER bad_ack BEFORE UPDATE OF turn_id ON dispatch_delivery "
                                   "BEGIN SELECT RAISE(ABORT, 'fault'); END")

                rpc._send = send
                try:
                    result = auto_run.run(plan, folder, rpc, timeout_seconds=10, poll_interval=0)
                finally:
                    rpc.close()
                self.assertEqual(sent, [roots[0]])
                self.assertEqual(result["status"], "transport_error")
                with auto_run.transaction(database) as db:
                    db.execute("DROP TRIGGER bad_ack")
                    board.resume(db, SimpleNamespace(actor="a"))
                    row = db.execute("SELECT state,error FROM dispatches WHERE id=1").fetchone()
                    self.assertEqual(row["state"], "sent")
                    self.assertTrue(row["error"].startswith("guarded:"))
                    evidence = json.loads(db.execute("SELECT detail FROM events "
                                                     "WHERE kind='unverified_peer_reply'").fetchone()[0])
                    self.assertEqual(evidence["text"], output)
                    self.assertTrue(evidence["binding_failed"])
                    self.assertIn("permissions" if mode.startswith("denied") else mode, evidence["failure"])
                wrong = history(folder, wrong=True)
                self.assertEqual(auto_run.run(plan, folder, wrong)["status"], "transport_error")
                self.assertEqual(wrong.sent, [])
                peer = history(folder)
                recovered = auto_run.run(plan, folder, peer)
                self.assertEqual(recovered["status"], "peer_failed")
                self.assertIn(evidence["failure"], recovered["message"])
                self.assertEqual(peer.sent, [])
                self.assertIsNone(recovered["routes"][0]["result"])

    def test_evidence_corruption_inside_the_recovery_commit_cannot_release_a_hold(self):
        for clause in ("AFTER UPDATE OF turn_id ON dispatch_delivery",
                       "AFTER UPDATE OF state ON dispatches WHEN NEW.state='buffered'"):
            with self.subTest(clause=clause), TemporaryDirectory() as tmp:
                folder = Path(tmp).resolve()
                plan = sample(folder)
                database = folder / "board.sqlite3"
                self.assertEqual(auto_run.run(plan, folder, LostBinding())["status"], "transport_error")
                with auto_run.transaction(database) as db:
                    db.execute(f"CREATE TRIGGER mutate {clause} BEGIN UPDATE events SET detail='{{}}' "
                               "WHERE kind='unverified_peer_reply'; END")
                peer = history(folder)
                self.assertEqual(auto_run.run(plan, folder, peer)["status"], "transport_error")
                self.assertFalse(peer.sent)
                with auto_run.transaction(database) as db:
                    db.execute("DROP TRIGGER mutate")
                    self.assertNotEqual(db.execute("SELECT detail FROM events "
                                                   "WHERE kind='unverified_peer_reply'").fetchone()[0], "{}")
                self.assertEqual(auto_run.run(plan, folder, history(folder))["status"], "completed")

    def test_disputed_receipt_survives_a_sibling_buffer_failure_in_either_order(self):
        # The sibling has its own verified digest and can be recovered later.
        # A failed buffer write must not strand the other ACK without a hold.
        for index in (0, 1):
            with self.subTest(index=index), TemporaryDirectory() as tmp:
                folder = Path(tmp).resolve()
                db = folder / "board.sqlite3"
                plan = sample(folder)
                output = auto.encode(work({"cross_route_context": []}))

                class Mixed(Team):
                    def run_turns(self, prompts, **options):
                        completed, disputed = {}, {}
                        for i, root in enumerate(prompts):
                            self.dispatch_event(root, "sending", None)
                            self.sent.append(root)
                            turn = "expected-" + root
                            if i == index:
                                disputed[root] = dict(binding_failed=True, turn_id=turn, text=output)
                            else:
                                self.dispatch_event(root, "started", turn)
                                self.dispatch_event(root, "verified", output)
                                completed[root] = output
                        with auto_run.transaction(db) as conn:
                            conn.execute("CREATE TRIGGER fail_buffer BEFORE UPDATE OF state ON dispatches "
                                         "WHEN NEW.state='buffered' BEGIN SELECT RAISE(ABORT, 'disk fault'); END")
                        raise PeerRPCError("Lost ACK", completed_replies=completed, unverified_replies=disputed)

                sender = Mixed()
                with self.assertRaisesRegex(sqlite3.IntegrityError, "disk fault"):
                    auto_run.run(plan, folder, sender, timeout_seconds=10, poll_interval=0)
                self.assertEqual(len(sender.sent), 2)
                with auto_run.transaction(db) as conn:
                    self.assertTrue(conn.execute("SELECT fingerprint FROM automation").fetchone()[0].startswith("unbound:"))
                    self.assertTrue(conn.execute("SELECT error FROM dispatches WHERE id=?", (index+1,)).fetchone()[0]
                                    .startswith("guarded:"))
                    conn.execute("DROP TRIGGER fail_buffer")
                wrong = history(folder, wrong=True)
                self.assertEqual(auto_run.run(plan, folder, wrong)["status"], "transport_error")
                self.assertFalse(wrong.sent)
                peer = history(folder)
                self.assertEqual(auto_run.run(plan, folder, peer)["status"], "completed")
                self.assertEqual(len(peer.sent), 2)


    def test_recovered_answer_is_verified_before_release_of_the_hold(self):
        self.assertEqual(auto_run.run(self.plan, self.directory, LostBinding())["status"], "transport_error")
        with auto_run.transaction(self.db) as conn:
            conn.execute("CREATE TRIGGER damage AFTER UPDATE OF state ON dispatches WHEN NEW.state='buffered' "
                         "BEGIN UPDATE dispatches SET output=replace(output, 'Versioned finding', 'changed') "
                         "WHERE id=NEW.id; END")
        peer = history(self.directory)
        self.assertEqual(auto_run.run(self.plan, self.directory, peer)["status"], "transport_error")
        self.assertFalse(peer.sent)
        with auto_run.transaction(self.db) as conn:
            conn.execute("DROP TRIGGER damage")
            self.assertTrue(conn.execute("SELECT fingerprint FROM automation").fetchone()[0].startswith("unbound:"))
            self.assertEqual(tuple(conn.execute("SELECT state,output,confirmed,length(answer_sha256) "
                                                "FROM dispatches JOIN dispatch_delivery ON dispatch_id=id "
                                                "WHERE id=1").fetchone()), ("sent", None, "verified", 32))
        peer = history(self.directory)
        self.assertEqual(auto_run.run(self.plan, self.directory, peer)["status"], "completed")
        self.assertEqual(len(peer.sent), 3)
