"""Only host notifications for a locally acknowledged turn can enter the ledger."""
from io import StringIO
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from peer_rpc import PeerRPC, PeerRPCError
from peer_usage import usage_summary

THREAD = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
COUNTS = dict(inputTokens=21, cachedInputTokens=6, outputTokens=13, reasoningOutputTokens=5, totalTokens=34)


def raw(rid="rid", turn="turn", thread=THREAD, usage=COUNTS):
    return {"method": "rawResponse/completed",
            "params": {"threadId": thread, "turnId": turn, "responseId": rid, "usage": usage,
                       "usageMetadata": {"amount": "private-amount", "metadata": "private-key"}}}


def start(turn="turn"):
    return {"id": 1, "result": {"turn": {"id": turn}}}


def done(turn="turn"):
    return {"method": "turn/completed", "params": {"threadId": THREAD, "turn": {
        "id": turn, "status": "completed", "items": [{"type": "agentMessage", "text": "private-output"}]}}}


class TransportUsage(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name).resolve()

    def transport(self, *events, enabled="1"):
        with patch.dict(os.environ, COORDINATE_HOST_USAGE=enabled):
            rpc = PeerRPC(self.path, codex=sys.executable, run_directory=self.path)
            self.assertNotIn("COORDINATE_HOST_USAGE", rpc._child_environment())
        rpc.roots.add(THREAD)
        def deliver(request, **options):
            if request["id"] == 1:
                self.feed(rpc, events)
        rpc._send = Mock(side_effect=deliver)
        self.addCleanup(rpc.close)
        return rpc

    def feed(self, rpc, events):
        wire = StringIO("".join(json.dumps(e) + "\n" for e in events))
        rpc._read_stdout(SimpleNamespace(stdout=wire), rpc.messages)
        samples = [m for m in rpc.messages.queue if isinstance(m, dict) and m.get("method") == "rawResponse/completed"]
        self.assertNotIn("private-key", repr(samples))
        self.assertNotIn("private-amount", repr(samples))

    def run_one(self, rpc):
        self.assertEqual(rpc.run_turns({THREAD: "private-prompt"}, timeout=3), {THREAD: "private-output"})
        rpc.close()

    def test_disabled_ignores_raw_events_without_local_files(self):
        for switch in ("", "true", "0", "1 "):
            with self.subTest(switch=switch):
                rpc = self.transport(start(), raw(), done(), enabled=switch)
                self.assertIsNone(rpc.usage)
                self.run_one(rpc)
                self.assertEqual(list(self.path.iterdir()), [])

    def test_early_duplicate_late_and_foreign_usage_across_restart(self):
        self.run_one(self.transport(raw(), raw("other", thread=OTHER), raw("stale", "stale"),
                                    start(), raw(), done(), raw("late")))
        self.run_one(self.transport(raw(), start(), raw("late"), done()))
        report = usage_summary(self.path)
        self.assertEqual((report["bound_turns"], report["responses"], report["coverage"]), (1, 2, "partial"))
        self.assertEqual(report["tokens"], dict(input=42, cached_input=12, cache_write_input=None,
                                                output=26, reasoning_output=10, total=68))
        data = b"".join(p.read_bytes() for p in self.path.iterdir())
        for secret in ("private-", THREAD, OTHER, "stale"):
            self.assertNotIn(secret.encode(), data)

    def test_thread_snapshots_and_item_imitation_are_not_accounted(self):
        fake = raw()["params"]
        snapshots = {"method": "thread/tokenUsage/updated", "params": {**fake, "tokenUsage": {"last": COUNTS}}}
        item = {"method": "item/completed", "params": {**fake, "item": raw()}}
        self.run_one(self.transport(start(), snapshots, item, raw("unknown", usage=None), done()))
        totals = usage_summary(self.path)
        self.assertEqual((totals["responses"], totals["unknown_responses"]), (0, 1))
        self.assertTrue(all(x is None for x in totals["tokens"].values()))

    def test_failure_drain_preserves_start_binding_and_pending_usage(self):
        events = []
        rpc = self.transport({"method": "item/completed", "params": {"threadId": THREAD}},
                             raw(), start(), raw())
        rpc.dispatch_event = lambda *args: events.append(args)
        with self.assertRaisesRegex(PeerRPCError, "invalid item"):
            rpc.run_turns({THREAD: "private-prompt"}, timeout=3)
        self.assertIn((THREAD, "started", "turn"), events)
        self.assertEqual(usage_summary(self.path)["tokens"]["total"], 34)

    def test_disconnect_without_ack_cannot_poison_next_turn(self):
        rpc = self.transport(raw())
        with self.assertRaises(PeerRPCError):
            rpc.run_turns({THREAD: "private-prompt"}, timeout=3)
        self.run_one(self.transport(start(), done()))
        self.assertEqual(usage_summary(self.path)["coverage"], "unknown")

    def test_invalid_ack_does_not_bind_usage(self):
        for ack in (dict(start(), id=True), dict(start(), id=1.0), dict(start(), method=None),
                    dict(start(), method=""),
                    {"id": 1, "result": {"turn": {"id": "turn"}, "threadId": OTHER}}):
            with self.subTest(ack=ack):
                rpc = self.transport(ack, raw(), done())
                with self.assertRaises(PeerRPCError):
                    rpc.run_turns({THREAD: "private-prompt"}, timeout=3)
                self.assertEqual(usage_summary(self.path)["bound_turns"], 0)

    def test_corrupt_accounting_store_never_retries_host_work(self):
        store = self.path / "usage.sqlite3"
        store.write_bytes(b"user file")
        rpc = self.transport(start(), raw(), done())
        self.run_one(rpc)
        self.assertEqual(rpc._send.call_count, 1)
        self.assertEqual(store.read_bytes(), b"user file")
        self.assertEqual(usage_summary(self.path)["coverage"], "unavailable")

    def test_unsolicited_future_ack_cannot_bind_the_next_turn(self):
        rpc = self.transport(dict(start("stale"), id=2), start(), done(), raw("future", "stale"), done("stale"))
        rpc.run_turns({THREAD: "first"}, timeout=3)
        with self.assertRaises(PeerRPCError):
            rpc.run_turns({THREAD: "second"}, timeout=3)
        self.assertEqual(usage_summary(self.path)["coverage"], "unknown")

    def test_late_queue_consumption_does_not_legitimize_a_future_ack(self):
        rpc = self.transport(start(), done(), dict(start("stale"), id=2), raw("future", "stale"), done("stale"))
        rpc.run_turns({THREAD: "first"}, timeout=3)
        with self.assertRaises(PeerRPCError):
            rpc.run_turns({THREAD: "second"}, timeout=3)
        self.assertEqual(usage_summary(self.path)["coverage"], "unknown")

    def test_rejected_ack_cannot_be_replaced_in_failure_drain(self):
        for bad in ({"id": 1, "error": {"code": -32601}}, {"id": 1, "result": {}},
                    {"id": 1, "result": {"threadId": OTHER, "turn": {"id": "wrong"}}}):
            with self.subTest(bad=bad):
                rpc = self.transport(bad, start(), raw(), done())
                with self.assertRaises(PeerRPCError) as exc:
                    rpc.run_turns({THREAD: "first"}, timeout=3)
                self.assertFalse(exc.exception.completed_replies)
                self.assertEqual(usage_summary(self.path)["responses"], 0)

    def test_foreign_completion_cannot_answer_a_subsequent_call_on_the_same_thread(self):
        stale = done("second")
        stale["params"]["turn"]["items"][0].update(text="stale", phase="final_answer")
        item = {"method": "item/completed", "params": {"threadId": THREAD, "turnId": "second",
                "item": stale["params"]["turn"]["items"][0]}}
        rpc = self.transport()
        def deliver(request, **options):
            for event in ((start(), item, stale, done()) if request["id"] == 1 else
                          (dict(start("second"), id=2), done("second"))):
                rpc.messages.put(event)
        rpc._send.side_effect = deliver
        rpc.run_turns({THREAD: "first"}, timeout=3)
        self.assertEqual(rpc.run_turns({THREAD: "second"}, timeout=3), {THREAD: "private-output"})

    def test_inconsistent_streamed_item_identity_cannot_supply_an_answer(self):
        for wrong in (dict(threadId=OTHER), dict(turnId="foreign")):
            item = dict(type="agentMessage", phase="final_answer", text="foreign", **wrong)
            event = dict(method="item/completed", params=dict(threadId=THREAD, turnId="turn", item=item))
            self.run_one(self.transport(start(), event, done()))

    def test_start_cannot_reuse_an_earlier_turn_on_the_same_connection(self):
        rpc = self.transport()

        def deliver(request, **options):
            for event in (dict(start(), id=request["id"]), done()):
                rpc.messages.put(event)

        rpc._send.side_effect = deliver
        rpc.run_turns({THREAD: "first"}, timeout=3)
        with self.assertRaisesRegex(PeerRPCError, "reused"):
            rpc.run_turns({THREAD: "second"}, timeout=3)

    def test_conflicting_completion_cannot_replace_a_terminal_snapshot(self):
        failed, changed, foreign = done(), done(), done()
        failed["params"]["turn"]["status"] = "failed"
        changed["params"]["turn"]["items"][0]["text"] = "different"
        foreign["params"]["turn"]["threadId"] = OTHER
        error = {"method": "item/completed", "params": {"threadId": THREAD}}
        for conflict in (failed, changed, foreign):
            for drain in (False, True):
                with self.subTest(conflict=conflict, drain=drain):
                    prefix = (error,) if drain else ()
                    rpc = self.transport(*prefix, conflict, done(), done(), raw(), start())
                    with self.assertRaises(PeerRPCError) as raised:
                        rpc.run_turns({THREAD: "first"}, timeout=3)
                    self.assertFalse(raised.exception.completed_replies)
        self.run_one(self.transport(done(), done(), start()))

    @staticmethod
    def historical(status="completed", output=True):
        items = [{"type": "userMessage", "content": [{"type": "text", "text": "request-1\nbody"}]}]
        if output:
            items.append({"type": "agentMessage", "text": "answer"})
        return {"id": "one", "status": status, "items": items}

    def test_noncanonical_completion_never_releases_unverified_output(self):
        rpc = self.transport()
        rpc.host_permissions = Mock()
        for status in ("COMPLETED", "co_mpleted", None, "queued"):
            with self.subTest(status=status), patch.object(rpc, "_request", return_value={
                    "data": [self.historical(status)]}):
                receipt = rpc.find_turn(THREAD, "request-1")
                self.assertEqual(receipt, {"turn_id": "one", "status": "unknown"})

    def test_empty_completed_turn_still_needs_permission_evidence(self):
        rpc = self.transport()
        rpc.host_permissions = Mock()
        with patch.object(rpc, "_request", return_value={"data": [self.historical(output=False)]}), \
                patch.object(rpc, "_verify_turn_permissions", side_effect=PeerRPCError("denied")):
            with self.assertRaises(PeerRPCError) as raised:
                rpc.find_turn(THREAD, "request-1")
            self.assertIn(THREAD, raised.exception.failed_turns)

    def test_historical_user_message_must_belong_to_the_matching_turn(self):
        rpc = self.transport()
        rpc.team_members = True
        for wrong in (dict(threadId=OTHER), dict(turnId="foreign")):
            turn = self.historical()
            turn["items"][0].update(wrong)
            with patch.object(rpc, "_request", return_value={"data": [turn]}):
                with self.assertRaises(PeerRPCError):
                    rpc.find_turn(THREAD, "request-1")

    def test_quoted_or_steered_marker_cannot_prove_a_second_dispatch(self):
        rpc = self.transport()
        rpc.team_members = True
        for steer in (True, False):
            turn = self.historical()
            extra = {"type": "text", "text": "request-2\nsteer"}
            if steer:
                turn["items"].insert(1, {"type": "userMessage", "content": [extra]})
            else:
                turn["items"][0]["content"].append(extra)
            with patch.object(rpc, "_request", return_value={"data": [turn]}):
                self.assertIsNone(rpc.find_turn(THREAD, "request-2"))
                self.assertEqual(rpc.find_turn(THREAD, "request-1")["turn_id"], "one")

    def test_page_loss_retains_id_without_returning_unchecked_output(self):
        rpc = self.transport()
        rpc.team_members = True
        for fault in (PeerRPCError("disconnect"), {"threadId": OTHER, "data": []},
                      {"data": [], "nextCursor": "second"}, {"data": [{}]}):
            pages = [{"data": [self.historical()], "nextCursor": "second"}, fault]
            with self.subTest(fault=fault), patch.object(rpc, "_request", side_effect=pages):
                self.assertEqual(rpc.find_turn(THREAD, "request-1"), {"turn_id": "one", "status": "unknown"})

    def test_ambiguous_marker_across_pages_cannot_prove_delivery(self):
        rpc = self.transport()
        rpc.team_members = True
        a = self.historical()
        b = dict(a, id="two")
        for pages in ([{"data": [a, b]}], [{"data": [a], "nextCursor": "second"}, {"data": [b]}],
                      [{"data": [a, dict(a, status="failed")]}]):
            with self.subTest(pages=pages), patch.object(rpc, "_request", side_effect=pages):
                with self.assertRaisesRegex(PeerRPCError, "Ambiguous") as raised:
                    rpc.find_turn(THREAD, "request-1")
                self.assertIn(THREAD, raised.exception.failed_turns)
        with patch.object(rpc, "_request", return_value={"data": [a, a]}):
            self.assertEqual(rpc.find_turn(THREAD, "request-1")["turn_id"], "one")

    def test_broken_flush_after_host_ack_keeps_queued_evidence(self):
        rpc = self.transport()
        def broken_flush(*args, **options):
            self.feed(rpc, [start(), raw(), done()])
            raise PeerRPCError("write failed")
        rpc._send.side_effect = broken_flush
        rpc.dispatch_event = Mock()
        with self.assertRaisesRegex(PeerRPCError, "write failed") as raised:
            rpc.run_turns({THREAD: "first"}, timeout=3)
        rpc.dispatch_event.assert_any_call(THREAD, "started", "turn")
        self.assertEqual(usage_summary(self.path)["responses"], 1)
        self.assertEqual(raised.exception.completed_replies, {THREAD: "private-output"})
        rpc._send.assert_called_once()

    def test_drain_quarantines_conflicting_start_ids(self):
        failure = {"method": "item/completed", "params": {"threadId": THREAD}}
        rpc = self.transport(failure, start("a"), start("b"), raw("resp-b", "b"), done("b"))
        with self.assertRaisesRegex(PeerRPCError, "invalid item") as error:
            rpc.run_turns({THREAD: "first"}, timeout=3)
        self.assertFalse(error.exception.completed_replies)
        self.assertEqual(usage_summary(self.path)["bound_turns"], 0)

    def test_drain_observer_failure_keeps_original_error_and_good_sibling(self):
        failure = {"method": "item/completed", "params": {"threadId": THREAD}}
        rpc = self.transport(failure, start(), start(), raw(), done())

        def callback(root, event, value):
            if event == "started":
                raise RuntimeError("observer failed")

        rpc.dispatch_event = callback
        with self.assertRaisesRegex(PeerRPCError, "invalid item") as error:
            rpc.run_turns({THREAD: "first"}, timeout=3)
        self.assertEqual(error.exception.completed_replies, {THREAD: "private-output"})
        self.assertEqual(usage_summary(self.path)["responses"], 1)

    def test_shutdown_accepts_a_final_usage_line_already_in_the_pipe(self):
        rpc = self.transport(start(), done())
        rpc.run_turns({THREAD: "first"}, timeout=3)
        rpc.process = Mock()
        rpc.process.poll.return_value = 0
        rpc.reader = Mock()

        def finish(timeout):
            if 0 < timeout <= 0.25:
                rpc.messages.put(raw("last"))

        rpc.reader.join.side_effect = finish
        rpc.close()
        self.assertEqual(usage_summary(self.path)["tokens"]["total"], 34)

    def test_expired_time_budget_is_reported_as_a_timeout(self):
        rpc = self.transport()
        with self.assertRaisesRegex(PeerRPCError, "timed out"):
            rpc._receive(0, "turn/completed")

    def test_history_rejects_explicit_wrong_thread_and_keeps_identity_after_liveness_error(self):
        rpc = self.transport()
        rpc.team_members = True
        turn = {"id": "observed", "status": "inProgress", "items": [
            {"type": "userMessage", "content": [{"type": "text", "text": "request-1\nfixture"}]}]}
        for page in ({"threadId": OTHER, "data": [turn]}, {"data": [dict(turn, threadId=OTHER)]}):
            with self.subTest(page=page), patch.object(rpc, "_request", return_value=page):
                with self.assertRaisesRegex(PeerRPCError, "thread"):
                    rpc.find_turn(THREAD, "request-1")
        with patch.object(rpc, "_request", side_effect=[{"data": [turn]}, PeerRPCError("closed")]):
            observed = rpc.find_turn(THREAD, "request-1")
            self.assertEqual((observed["turn_id"], observed["status"]), ("observed", "unknown"))
        del turn["status"]
        with patch.object(rpc, "_request", return_value={"data": [turn]}):
            self.assertEqual(rpc.find_turn(THREAD, "request-1")["turn_id"], "observed")


if __name__ == "__main__":
    unittest.main()
