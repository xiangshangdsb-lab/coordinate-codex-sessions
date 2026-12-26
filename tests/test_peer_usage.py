"""Only literal, attributable host completions may contribute to observed usage."""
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


if __name__ == "__main__":
    unittest.main()
