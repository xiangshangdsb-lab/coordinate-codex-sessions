"""Only literal, attributable host completions may contribute to observed usage."""
from contextlib import closing
from itertools import permutations
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
from peer_usage import UsageLedger, select_usage, usage_summary


def raw(response="r1", thread="thread", turn="turn", **changes):
    fields = dict(totalTokens=15, inputTokens=10, cachedInputTokens=4,
                  cacheWriteInputTokens=2, outputTokens=5, reasoningOutputTokens=3)
    return dict(threadId=thread, turnId=turn, responseId=response, usage={**fields, **changes})


class UsageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name).resolve()
        self.ledger = UsageLedger(self.directory)

    def test_no_host_record_is_unknown_offline_read_creates_nothing(self):
        proc = subprocess.run([sys.executable, "-I", "-B", SCRIPTS / "peer_usage.py", self.directory],
                              capture_output=True, timeout=15, check=True)
        report = json.loads(proc.stdout)
        self.assertEqual(report["coverage"], "unknown")
        self.assertEqual(report, self.ledger.summary())
        self.assertFalse(any(self.directory.iterdir()))
        self.ledger.bind("thread", "turn")
        self.assertEqual(self.ledger.summary()["bound_turns"], 1)
        self.assertTrue(all(n is None for n in self.ledger.summary()["tokens"].values()))

    def test_raw_responses_once_even_after_restart_and_matching_ids_in_other_turn(self):
        self.ledger.bind("thread", "turn")
        self.ledger.observe(raw())
        self.ledger.observe(raw())
        ledger = UsageLedger(self.directory)
        ledger.bind("thread", "turn")
        ledger.observe(raw())
        ledger.observe(raw("r2"))
        ledger.bind("other", "turn")
        ledger.observe(raw("r3", thread="other"))
        ledger.observe(raw("r4", turn="other"))
        report = usage_summary(self.directory)
        self.assertEqual((report["bound_turns"], report["turns_with_usage"], report["responses"]), (2, 2, 3))
        self.assertEqual(report["coverage"], "partial")
        self.assertEqual(report["tokens"], dict(total=45, input=30, cached_input=12, cache_write_input=6,
                                                output=15, reasoning_output=9))

    def test_unsolicited_old_notification_cancelled_submission_and_wrong_turn_are_ignored(self):
        self.ledger.observe(raw("too-early"))
        self.ledger.expect("thread")
        self.ledger.observe(raw("cancelled"))
        self.ledger.cancel("thread")
        self.ledger.expect("thread")
        self.ledger.observe(raw(thread="other"))
        self.ledger.observe(raw(turn="previous"))
        self.ledger.observe(raw("expected"))
        self.ledger.observe(raw("expected"))
        self.assertFalse(any(self.directory.iterdir()))
        self.ledger.bind("thread", "turn")
        self.ledger.bind("other", "turn")
        self.ledger.bind("thread", "previous")
        self.assertEqual(self.ledger.summary()["responses"], 1)
        self.assertEqual(self.ledger.summary()["conflicts"], 0)
        self.assertEqual(self.ledger.summary()["tokens"]["total"], 15)

    def test_invalid_or_aggregate_usage_is_not_a_zero_or_an_additional_charge(self):
        self.ledger.bind("thread", "turn")
        data = raw()["usage"]
        bad = [None, "bad", {}, {"total": data, "last": data}, {"usage": data}]
        for field in data:
            for value in (None, -1, False, 0.5, [], "1", 2**63):
                bad.append({**data, field: value})
            if field != "cacheWriteInputTokens":
                bad.append({k: v for k, v in data.items() if k != field})
        for field, value in [("cachedInputTokens", 11), ("cacheWriteInputTokens", 11),
                             ("reasoningOutputTokens", 6), ("totalTokens", 14)]:
            bad.append({**data, field: value})
        for i, item in enumerate(bad):
            self.ledger.observe({**raw(str(i)), "usage": item})
            self.ledger.observe({**raw(str(i)), "usage": item})
        report = self.ledger.summary()
        self.assertEqual(report["coverage"], "unknown")
        self.assertEqual(report["unknown_responses"], len(bad))
        self.assertTrue(all(n is None for n in report["tokens"].values()))

    def test_optional_cache_write_unknown_and_authentic_zero_remain_distinct(self):
        self.ledger.bind("thread", "turn")
        fields = {k: 0 for k in raw()["usage"] if k != "cacheWriteInputTokens"}
        self.ledger.observe({**raw(), "usage": fields})
        self.assertEqual(self.ledger.summary()["tokens"]["total"], 0)
        self.ledger.observe(raw("r2"))
        self.assertIsNone(self.ledger.summary()["tokens"]["cache_write_input"])
        self.assertEqual(self.ledger.summary()["tokens"]["input"], 10)

    def test_conflicting_duplicate_is_quarantined_even_before_bind_or_after_restart(self):
        for i, other in enumerate((raw(cachedInputTokens=2), raw(turn="sibling"), raw(thread="other"))):
            for j, items in enumerate(permutations([raw(), other, raw()])):
                with self.subTest(conflict=i, order=j):
                    path = self.directory / f"{i}-{j}"
                    path.mkdir()
                    ledger = UsageLedger(path)
                    ledger.expect("thread")
                    # Keep differently bound peers separate, even with the same turn ID.
                    ledger.bind("other", "turn")
                    ledger.observe(items[0])
                    if items[0]["turnId"] == "sibling":
                        ledger.bind("thread", "sibling")
                    else:
                        ledger.bind("thread", "turn")
                    ledger.bind("thread", "sibling")
                    ledger.bind("thread", "turn")
                    ledger.observe(items[1])
                    UsageLedger(path).observe(items[2])
                    report = ledger.summary()
                    self.assertEqual(report["conflicts"], 1)
                    self.assertEqual(report["responses"], 0)
                    self.assertIsNone(report["tokens"]["total"])

    def test_metadata_and_raw_identifiers_never_reach_disk_or_status(self):
        thread, turn, response = ("private-" + s for s in ("thread", "turn", "response"))
        event = dict(raw(response, thread, turn, prompt="private-input"), content="private-content",
                     usageMetadata={"amount": "private-amount", "key": "private-access"})
        self.assertEqual(select_usage(event), raw(response, thread, turn))
        self.ledger.bind(thread, turn)
        self.ledger.observe(event)
        self.assertEqual(self.ledger.summary()["tokens"]["total"], 15)
        for file in self.directory.iterdir():
            self.assertNotIn(b"private-", file.read_bytes())
        self.assertNotIn("private-", json.dumps(self.ledger.summary()))

    def test_malformed_ids_and_unsupported_messages_never_enter_the_ledger(self):
        for key in ("threadId", "turnId", "responseId"):
            for malformed in (None, [], 1, False, "", " ", "x" * 4097, "id\n", "\ud800"):
                item = {**raw(), key: malformed}
                self.assertIsNone(select_usage(item))
                self.ledger.observe(item)
        for item in (None, [], {}, dict(threadId="thread", turnId="turn", tokenUsage={"total": raw()["usage"]})):
            self.assertIsNone(select_usage(item))
            self.ledger.observe(item)
        self.ledger.bind("thread", "turn")
        self.assertEqual(self.ledger.summary()["coverage"], "unknown")

    def test_preexisting_unrelated_file_is_not_reinitialized_or_reported_as_zero(self):
        marker = self.directory / "usage.sqlite3"
        marker.write_bytes(b"preserve-this-unrelated-file")
        self.ledger.bind("thread", "turn")
        self.ledger.observe(raw())
        self.assertEqual(self.ledger.summary()["coverage"], "unavailable")
        self.assertEqual(usage_summary(self.directory)["coverage"], "unavailable")
        self.assertEqual(marker.read_bytes(), b"preserve-this-unrelated-file")

    def test_stalled_usage_storage_cannot_repeatedly_consume_the_rpc_deadline(self):
        with patch("peer_usage.sqlite3.connect", side_effect=sqlite3.OperationalError("busy")) as open_db:
            self.ledger.bind("thread", "turn")
            for i in range(10):
                self.ledger.observe(raw(str(i)))
                self.ledger.bind("thread", "other")
            self.assertEqual(self.ledger.summary()["coverage"], "unavailable")
            self.assertEqual(open_db.call_count, 1)

    def test_replayed_and_foreign_events_do_not_need_a_writer_lock(self):
        self.ledger.bind("thread", "turn")
        self.ledger.observe(raw())
        self.ledger.observe(dict(raw("unknown"), usage=None))
        self.ledger.observe(raw("conflict"))
        self.ledger.observe(raw("conflict", cachedInputTokens=1))
        # Another process owns the reserved writer slot. Reads remain possible.
        with closing(sqlite3.connect(self.directory / "usage.sqlite3")) as other:
            other.execute("BEGIN IMMEDIATE")
            ledger = UsageLedger(self.directory)
            ledger.bind("thread", "turn")
            ledger.observe(raw())
            ledger.observe(dict(raw(), usage=None))
            ledger.observe(dict(raw("unknown"), usage=None))
            ledger.observe(raw("conflict"))
            ledger.observe(raw(turn="foreign"))
            ledger.expect("thread")
            ledger.observe(raw(turn="foreign"))
            ledger.bind("thread", "turn")
            ledger.expect("thread")
            ledger.observe(raw("early", turn="new"))
            self.assertEqual(ledger.summary()["coverage"], "partial")
        ledger.bind("thread", "new")
        ledger.observe(raw("late"))
        report = ledger.summary()
        self.assertEqual((report["responses"], report["tokens"]["total"], report["conflicts"]), (3, 45, 1))

    def test_reuse_does_not_defer_commit_or_leave_an_open_connection(self):
        opened = []
        connect = sqlite3.connect

        def track(*args, **kwargs):
            opened.append(connect(*args, **kwargs))
            return opened[-1]

        with self.assertRaisesRegex(RuntimeError, "disconnect"):
            with self.ledger.session(), patch("peer_usage.sqlite3.connect", side_effect=track):
                self.ledger.bind("thread", "turn")
                path = self.directory / "usage.sqlite3"
                with closing(connect(path)) as reader:
                    self.assertEqual(reader.execute("SELECT count(*) FROM turns").fetchone()[0], 1)
                    self.ledger.observe(raw())
                    self.assertEqual(reader.execute("SELECT count(*) FROM responses").fetchone()[0], 1)
                    self.ledger.observe(raw(cachedInputTokens=2))
                    self.assertEqual(reader.execute("SELECT conflict FROM responses").fetchone()[0], 1)
                    self.assertEqual(len(opened), 1)
                    for option in ("journal_mode", "synchronous"):
                        self.assertEqual(opened[0].execute("PRAGMA " + option).fetchone(),
                                         reader.execute("PRAGMA " + option).fetchone())
                raise RuntimeError("disconnect")
        with self.assertRaises(sqlite3.ProgrammingError):
            opened[0].execute("SELECT 1")
        self.ledger.observe(raw("late"))
        self.assertEqual(self.ledger.summary()["responses"], 1)

    def test_only_new_files_use_compact_pages(self):
        self.ledger.bind("thread", "turn")
        path = self.directory / "usage.sqlite3"
        with closing(sqlite3.connect(path)) as db:
            self.assertLessEqual(db.execute("PRAGMA page_size").fetchone()[0], 2048)
            db.execute("PRAGMA page_size=4096")
            db.execute("VACUUM")  # Recreate the original archive layout before resuming.
        ledger = UsageLedger(self.directory)
        ledger.observe(raw())
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("PRAGMA page_size").fetchone()[0], 4096)
        self.assertEqual(ledger.summary()["tokens"]["total"], 15)

    def test_writer_lock_failure_is_bounded_and_committed_receipts_survive(self):
        self.ledger.bind("thread", "turn")
        self.ledger.observe(raw())
        with closing(sqlite3.connect(self.directory / "usage.sqlite3")) as writer:
            writer.execute("BEGIN IMMEDIATE")
            with self.ledger.session():
                self.ledger.observe(raw("blocked"))
                self.assertEqual(self.ledger.summary()["coverage"], "unavailable")
        restarted = UsageLedger(self.directory)
        self.assertEqual(restarted.summary()["responses"], 1)
        restarted.observe(raw("blocked"))
        self.assertEqual(restarted.summary()["tokens"]["total"], 30)

    def test_observe_rechecks_owner_inside_write_without_another_standalone_lookup(self):
        self.ledger.bind("thread", "turn")
        path = self.directory / "usage.sqlite3"
        connect = sqlite3.connect
        reads = []

        class InterruptedWriter(sqlite3.Connection):
            def execute(self, sql, *args):
                if sql.strip().startswith("SELECT"):
                    reads.append(sql)
                if sql == "BEGIN IMMEDIATE":
                    # Simulate a second process changing the binding after the precheck.
                    with closing(connect(path)) as other, other:
                        other.execute("DELETE FROM turns")
                return super().execute(sql, *args)

        with patch("peer_usage.sqlite3.connect", side_effect=lambda *a, **kw: connect(
                *a, factory=InterruptedWriter, **kw)):
            self.ledger.observe(raw())
        self.assertEqual(usage_summary(self.directory)["coverage"], "unknown")
        with closing(connect(path)) as check:
            self.assertEqual(check.execute("SELECT count(*) FROM responses").fetchone()[0], 0)
        self.assertEqual(len(reads), 1)

    def test_abrupt_exit_and_uncommitted_response_do_not_erase_previous_receipts(self):
        child = """
import json, os, sqlite3, sys
sys.path.insert(0, sys.argv[1])
from peer_usage import UsageLedger
class ExitBeforeCommit(sqlite3.Connection):
    def execute(self, sql, *args):
        result = super().execute(sql, *args)
        if sql.strip().startswith("INSERT INTO responses"):
            os._exit(41)
        return result
if sys.argv[3] == "before":
    connect = sqlite3.connect
    sqlite3.connect = lambda *a, **kw: connect(*a, **kw, factory=ExitBeforeCommit)
ledger = UsageLedger(sys.argv[2])
with ledger.session():
    ledger.bind("thread", "turn")
    ledger.observe(json.loads(sys.argv[4]))
    os._exit(42)
"""
        for mode, response, expected in (("after", "first", 42), ("before", "lost", 41)):
            p = subprocess.run([sys.executable, "-I", "-B", "-c", child, SCRIPTS, self.directory, mode,
                                json.dumps(raw(response))], capture_output=True, timeout=15)
            self.assertEqual(p.returncode, expected, p.stderr)
            self.assertEqual(usage_summary(self.directory)["tokens"]["total"], 15)
        self.ledger.observe(raw("first"))
        self.ledger.observe(raw("lost"))
        self.assertEqual(self.ledger.summary()["tokens"]["total"], 30)

    def test_corrupt_on_restart_is_unavailable_and_keeps_bytes(self):
        self.ledger.bind("thread", "turn")
        self.ledger.observe(raw())
        path = self.directory / "usage.sqlite3"
        damaged = path.read_bytes()[:16]
        path.write_bytes(damaged)
        ledger = UsageLedger(self.directory)
        with ledger.session():
            ledger.bind("thread", "new")
            ledger.observe(raw("other"))
        self.assertEqual(ledger.summary()["coverage"], "unavailable")
        self.assertEqual(usage_summary(self.directory)["coverage"], "unavailable")
        self.assertEqual(path.read_bytes(), damaged)

    def test_replacement_in_batch_does_not_target_a_new_run(self):
        self.ledger.bind("thread", "turn")
        path = self.directory / "usage.sqlite3"
        replacement = self.directory / "replacement"
        replacement.mkdir()
        UsageLedger(replacement).bind("thread", "turn")
        with self.ledger.session():
            self.ledger.observe(raw())
            try:
                (replacement / path.name).replace(path)
            except PermissionError:
                # On Windows the open database itself can disallow replacement.
                self.assertEqual(self.ledger.summary()["responses"], 1)
            else:
                self.ledger.observe(raw("must-not-reach-replacement"))
                self.assertEqual(self.ledger.summary()["coverage"], "unavailable")
                self.assertEqual(usage_summary(self.directory)["responses"], 0)
        path.unlink()

    def test_write_failure_rolls_back_binding_and_early_samples_together(self):
        self.ledger.bind("thread", "prior")
        self.ledger.expect("thread")
        self.ledger.observe(raw("early"))
        connect = sqlite3.connect

        def deny_insert(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_authorizer(lambda op, table, *_: sqlite3.SQLITE_DENY
                              if op == sqlite3.SQLITE_INSERT and table == "responses" else sqlite3.SQLITE_OK)
            return db

        with self.ledger.session(), patch("peer_usage.sqlite3.connect", side_effect=deny_insert):
            self.ledger.bind("thread", "turn")
        self.assertEqual(self.ledger.summary()["coverage"], "unavailable")
        report = usage_summary(self.directory)
        self.assertEqual((report["bound_turns"], report["responses"]), (1, 0))
        restarted = UsageLedger(self.directory)
        restarted.observe(raw("early"))
        self.assertEqual(restarted.summary()["responses"], 0)

    def test_batch_setup_failure_cannot_abort_host_work(self):
        with patch("peer_usage.Path.absolute", side_effect=OSError("unavailable")):
            with self.ledger.session():
                self.ledger.bind("thread", "turn")
        self.assertEqual(self.ledger.summary()["coverage"], "unavailable")

    def test_early_flood_does_not_hide_a_conflicting_duplicate(self):
        self.ledger.expect("thread")
        self.ledger.observe(raw())
        for i in range(300):
            self.ledger.observe(raw(str(i), turn="other"))
        self.ledger.observe(raw(cachedInputTokens=2))
        self.ledger.bind("thread", "turn")
        report = self.ledger.summary()
        self.assertEqual(report["conflicts"], 1)
        self.assertIsNone(report["tokens"]["input"])

    def test_partial_missing_data_can_be_updated_once_even_after_process_exit(self):
        self.ledger.bind("thread", "turn")
        self.ledger.observe(dict(raw(), usage=None))
        self.assertEqual(self.ledger.summary()["unknown_responses"], 1)
        script = ("import sys,json; sys.path.insert(0,sys.argv[1]); from peer_usage import UsageLedger; "
                  "UsageLedger(sys.argv[2]).observe(json.loads(sys.argv[3]))")
        subprocess.run([sys.executable, "-I", "-B", "-c", script, SCRIPTS, self.directory, json.dumps(raw())],
                       capture_output=True, timeout=15, check=True)
        self.ledger.observe(raw())
        self.ledger.observe(dict(raw(), usage=None))
        report = self.ledger.summary()
        self.assertEqual((report["responses"], report["unknown_responses"], report["tokens"]["total"]), (1, 0, 15))

    def test_malformed_or_unbound_persisted_rows_cannot_be_counted(self):
        for i, sql in enumerate(("DELETE FROM turns", "UPDATE responses SET counts=42",
                                 "UPDATE responses SET owner=zeroblob(32)")):
            with self.subTest(sql=sql):
                folder = self.directory / str(i)
                folder.mkdir()
                ledger = UsageLedger(folder)
                ledger.bind("thread", "turn")
                ledger.observe(raw())
                db = sqlite3.connect(folder / "usage.sqlite3")
                try:
                    with db:
                        db.execute(sql)
                finally:
                    db.close()
                self.assertEqual(ledger.summary()["coverage"], "unavailable")
                self.assertIsNone(ledger.summary()["tokens"]["total"])


    @staticmethod
    def rollout(response="r1", thread="thread", turn="turn", **changes):
        usage = dict(input_tokens=10, cached_input_tokens=4, cache_write_input_tokens=2,
                     output_tokens=5, reasoning_output_tokens=3, total_tokens=15)
        return dict(type="token_usage_record", payload=dict(
            thread_id=thread, turn_id=turn, response_id=response, usage={**usage, **changes}))

    def test_rollout_and_raw_share_response_identity_across_restarts(self):
        self.ledger.bind("thread", "turn")
        self.ledger.observe(raw())
        events = [self.rollout(), self.rollout("r2"), self.rollout("r2")]
        self.ledger.record_rollout("thread", "turn", iter(events))
        report = usage_summary(self.directory)
        self.assertEqual(report["coverage"], "partial")
        self.assertEqual((report["bound_turns"], report["turns_with_usage"],
                          report["responses"], report["conflicts"]), (1, 1, 2, 0))
        self.assertEqual(report["tokens"], dict(input=20, cached_input=8, cache_write_input=4,
                                                output=10, reasoning_output=6, total=30))
        restarted = UsageLedger(self.directory)
        restarted.observe(raw("r2"))
        restarted.record_rollout("thread", "turn", events)
        self.assertEqual(usage_summary(self.directory), report)

    def test_rollout_conflicts_stay_quarantined_without_losing_other_responses(self):
        self.ledger.bind("thread", "turn")
        self.ledger.observe(raw())
        self.ledger.record_rollout("thread", "turn", [
            self.rollout(cached_input_tokens=1), self.rollout("r2"), self.rollout("good")])
        self.ledger.observe(raw("r2", reasoningOutputTokens=1))
        restarted = UsageLedger(self.directory)
        restarted.record_rollout("thread", "turn", [self.rollout(), self.rollout("r2")])
        restarted.observe(raw())
        report = usage_summary(self.directory)
        self.assertEqual((report["conflicts"], report["responses"]), (2, 1))
        self.assertEqual(report["tokens"]["total"], 15)

    def test_rollout_requires_existing_binding_and_exact_event_owner(self):
        self.ledger.record_rollout("thread", "turn", [self.rollout("early")])
        self.assertEqual(usage_summary(self.directory)["bound_turns"], 0)
        for pair in (("thread", "turn"), ("other", "turn"), ("thread", "other")):
            self.ledger.bind(*pair)
        message = self.rollout("message")
        message["type"] = "response_item"
        message["payload"]["text"] = json.dumps(self.rollout("quoted"))
        aggregate = self.rollout("aggregate")
        payload = aggregate["payload"]
        payload["total_token_usage"] = payload.pop("usage")
        events = [self.rollout("foreign", thread="other"), self.rollout("stale", turn="other"),
                  message, aggregate, dict(type="event_msg", payload=dict(
                      type="token_count", info=dict(last_token_usage=self.rollout()["payload"]["usage"])))]
        events.extend(self.rollout(value) for value in (None, False, 1, [], "", " ", "id\n", "x" * 513))
        self.ledger.record_rollout("thread", "turn", events)
        report = usage_summary(self.directory)
        self.assertEqual((report["coverage"], report["responses"], report["conflicts"]), ("unknown", 0, 0))
        self.assertTrue(all(value is None for value in report["tokens"].values()))

    def test_rollout_does_not_mislabel_sources_or_depend_on_arrival_order(self):
        self.ledger.bind("thread", "turn")
        self.ledger.record_rollout("thread", "turn", [self.rollout()])
        self.assertEqual(self.ledger.summary()["source"], "token_usage_record")
        self.ledger.observe(raw())
        self.ledger.observe(raw("r2"))
        report = self.ledger.summary()
        self.assertEqual(set(report["source"].split(" + ")), {"token_usage_record", "rawResponse/completed"})
        self.assertEqual(report["tokens"]["total"], 30)
        with closing(sqlite3.connect(self.directory / "usage.sqlite3")) as db:
            db.execute("BEGIN IMMEDIATE")
            self.ledger.record_rollout("thread", "turn", [self.rollout("r2"), self.rollout()])
            self.assertEqual(self.ledger.summary(), report)

    def test_rollout_validates_counters_and_preserves_missing_cache_write(self):
        self.ledger.bind("thread", "turn")
        events = []
        for field in self.rollout()["payload"]["usage"]:
            for value in (None, False, -1, 1.5, "1", 2**63):
                events.append(self.rollout(str(len(events)), **{field: value}))
            if field != "cache_write_input_tokens":
                event = self.rollout(str(len(events)))
                del event["payload"]["usage"][field]
                events.append(event)
        events.extend([self.rollout("sum", total_tokens=14), self.rollout("cache", cached_input_tokens=9),
                       self.rollout("reason", reasoning_output_tokens=6)])
        self.ledger.record_rollout("thread", "turn", events)
        self.assertEqual(usage_summary(self.directory)["coverage"], "unknown")
        valid = self.rollout("valid")
        del valid["payload"]["usage"]["cache_write_input_tokens"]
        self.ledger.record_rollout("thread", "turn", [valid])
        report = usage_summary(self.directory)
        self.assertEqual(report["responses"], 1)
        self.assertEqual(report["tokens"], dict(input=10, cached_input=4, cache_write_input=None,
                                                output=5, reasoning_output=3, total=15))

    def test_rollout_private_identifiers_and_metadata_are_not_persisted(self):
        thread, turn = "private-thread", "private-turn"
        self.ledger.bind(thread, turn)
        event = self.rollout("private-response", thread, turn, prompt="private-prompt")
        event["payload"]["metadata"] = {"key": "private-key"}
        event["content"] = "private-content"
        self.ledger.record_rollout(thread, turn, [event])
        report = usage_summary(self.directory)
        self.assertEqual(report["tokens"]["total"], 15)
        self.assertNotIn("private-", json.dumps(report))
        for file in self.directory.rglob("*"):
            if file.is_file():
                self.assertNotIn(b"private-", file.read_bytes())


if __name__ == "__main__":
    unittest.main()
