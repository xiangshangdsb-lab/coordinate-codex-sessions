"""Protected legacy recovery must use one fresh scan without weakening evidence."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import auto
from peer_rpc import PeerRPC, PeerRPCError


ROOT = "00000000-0000-4000-8000-000000000001"
FIRST = "stage-1"
SECOND = "stage-2"


def turn(label=FIRST, identity="original", **kwargs):
    user = {"type": "userMessage", "content": [{"type": "text", "text": label + "\nOriginal prompt"}]}
    text = json.dumps({"conclusion": identity, "basis": [], "limits": []})
    return dict(id=identity, status="completed", items=[user, {"type": "agentMessage", "text": text}]) | kwargs


class HistoryCost(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name).resolve() / "summary-turn.json"
        self.rpc = PeerRPC(self.path.parent, codex=sys.executable, team_members=True)
        self.rpc.roots.add(ROOT)
        self.rpc.host_permissions = Mock()
        self.rpc._verify_turn_permissions = Mock()
        self.rpc.run_turns = Mock(side_effect=AssertionError("Unexpected dispatch"))
        self.rpc._request = self.page
        self.cursors = []

    def page(self, method, params, timeout):
        self.assertEqual(method, "thread/turns/list")
        self.assertEqual(params["threadId"], ROOT)
        self.assertEqual(params["itemsView"], "full")
        cursor = int(params.get("cursor", 0))
        self.cursors.append(cursor)
        page = self.pages[cursor]
        if isinstance(page, Exception):
            raise page
        return {"data": page, "nextCursor": str(cursor + 1) if cursor + 1 < len(self.pages) else None}

    def recover(self, *pages):
        self.cursors.clear()
        self.pages = pages
        answer = auto.structured_turn(self.rpc, ROOT, "stage", "Original prompt", auto.SUMMARY_SCHEMA,
                                      lambda row: row, lambda: 10, observation_path=self.path)
        return answer["conclusion"]

    def test_legacy_single_scan_checks_every_page_and_rechecks_on_resume(self):
        auto.write_json(self.path, {"thread": ROOT, "marker": FIRST, "check_correction": True})
        self.assertEqual(self.recover([turn()], [], [turn()]), "original")
        self.assertEqual(self.cursors, [0, 1, 2])
        self.rpc._verify_turn_permissions.assert_called_once()
        # A later resume must not trust a cached match.
        with self.assertRaisesRegex(PeerRPCError, "Ambiguous"):
            self.recover([turn()], [], [turn(identity="other")])
        self.assertEqual(self.cursors, [0, 1, 2])

    def test_no_evidence_stops_without_repeating_a_scan(self):
        with self.assertRaisesRegex(PeerRPCError, "Unknown delivery"):
            self.recover([], [], [])
        self.assertEqual(self.cursors, [0, 1, 2])
        self.rpc._verify_turn_permissions.assert_not_called()
        self.assertEqual(self.recover([turn(SECOND, "correction")]), "correction")

    def test_later_correction_has_priority_over_conflicting_unselected_first_turns(self):
        for first in ([turn(), turn(identity="other")], [turn(id="")], [turn(threadId="foreign")]):
            with self.subTest(first=first):
                self.path.unlink(missing_ok=True)
                self.rpc._verify_turn_permissions.reset_mock()
                self.assertEqual(self.recover(first, [turn(SECOND, "correction")], [turn()]), "correction")
                self.assertEqual(self.cursors, [0, 1, 2])
                self.rpc._verify_turn_permissions.assert_called_once()
                self.assertEqual(self.rpc._verify_turn_permissions.call_args.args[0], (ROOT, "correction"))
                self.assertEqual(auto.load(self.path)["marker"], SECOND)

    def test_ambiguous_selected_marker_never_downgrades_to_a_valid_original(self):
        with self.assertRaisesRegex(PeerRPCError, "Ambiguous"):
            self.recover([turn()], [turn(SECOND, "correction")], [turn(SECOND, "other")])
        self.assertEqual(auto.load(self.path)["state"], "failed")
        self.assertEqual(auto.load(self.path)["marker"], SECOND)
        self.rpc._verify_turn_permissions.assert_not_called()

    def test_temporary_damage_cannot_hide_a_sticky_marker_conflict(self):
        for label in (FIRST, SECOND):
            for position in range(3):
                with self.subTest(label=label, position=position):
                    self.path.unlink(missing_ok=True)
                    pages = [[turn(label, "a")], [turn(label, "b")]]
                    pages.insert(position, [turn(label, "")])
                    with self.assertRaises(PeerRPCError):
                        self.recover(*pages)
                    with self.assertRaises(PeerRPCError):
                        self.recover([turn(label, "a")])
                    self.assertEqual(auto.load(self.path)["state"], "failed")
                    self.assertEqual(auto.load(self.path)["marker"], label)
        self.rpc._verify_turn_permissions.assert_not_called()

    def test_invalid_correction_cannot_reopen_a_conflicting_original(self):
        for position in range(3):
            with self.subTest(position=position):
                self.path.unlink(missing_ok=True)
                pages = [[turn()], [turn(identity="other")]]
                pages.insert(position, [turn(SECOND, "")])
                with self.assertRaises(PeerRPCError):
                    self.recover(*pages)
                with self.assertRaises(PeerRPCError):
                    self.recover([turn()])
                self.rpc._verify_turn_permissions.assert_not_called()
                self.assertEqual(auto.load(self.path)["state"], "failed")

    def test_distinct_attempts_cannot_share_one_turn_id(self):
        for pages in (([turn()], [turn(SECOND)]), ([turn(SECOND)], [turn()]),
                      ([turn()], [turn(identity="other")], [turn(SECOND, "other")])):
            with self.subTest(pages=pages):
                self.path.unlink(missing_ok=True)
                with self.assertRaises(PeerRPCError):
                    self.recover(*pages)
                self.assertEqual(auto.load(self.path)["state"], "failed")
        self.rpc._verify_turn_permissions.assert_not_called()

    def test_recovered_original_cannot_be_relabelled_as_a_correction(self):
        with self.assertRaises(PeerRPCError):
            self.recover([turn()], PeerRPCError("lost"))
        self.assertEqual(auto.load(self.path)["turn_id"], "original")
        with self.assertRaises(PeerRPCError):
            self.recover([turn(SECOND)])
        self.assertEqual(auto.load(self.path)["state"], "failed")

    def test_legacy_poll_checks_for_newly_visible_corrections(self):
        for original, corrections in ((True, ["new"]), (False, ["new"]), (True, ["new", "conflict"])):
            with self.subTest(original=original, corrections=corrections):
                self.path.unlink(missing_ok=True)
                second = ([turn()] if original else []) + [turn(SECOND, name) for name in corrections]
                self.rpc._request = Mock(side_effect=[
                    {"data": [turn(status="inProgress")]}, {"thread": {"status": {"type": "active"}}},
                    {"data": second}])
                with patch("auto.time.sleep", lambda _: None):
                    if len(corrections) == 1:
                        self.assertEqual(self.recover(), "new")
                    else:
                        with self.assertRaises(PeerRPCError):
                            self.recover()
                self.assertEqual(auto.load(self.path)["marker"], SECOND)

    def test_malformed_liveness_preserves_correction_identity(self):
        self.rpc._request = Mock(side_effect=[
            {"data": [turn(SECOND, "second", status="inProgress")]}, {"thread": {"status": {"type": []}}}])
        with self.assertRaises(PeerRPCError):
            self.recover()
        self.assertEqual(auto.load(self.path)["turn_id"], "second")

    def test_native_receipt_failure_preserves_correction_identity(self):
        native = Mock()
        native.turn.side_effect = OSError("full")
        with patch.object(self.rpc, "_native_agents", return_value=native), self.assertRaises(PeerRPCError):
            self.recover([turn(SECOND, "correction")])
        self.assertEqual(auto.load(self.path)["turn_id"], "correction")
        with self.assertRaises(PeerRPCError):
            self.recover([turn()])
        self.assertEqual(self.recover([turn(SECOND, "correction")]), "correction")

    def test_ambiguous_original_remains_terminal_without_correction(self):
        with self.assertRaisesRegex(PeerRPCError, "Ambiguous"):
            self.recover([turn()], [turn(identity="other")])
        self.assertEqual(auto.load(self.path)["state"], "failed")
        self.rpc._verify_turn_permissions.assert_not_called()

    def test_partial_scan_cannot_launder_an_original_conflict_or_hide_a_correction(self):
        with self.assertRaises(PeerRPCError):
            self.recover([turn()], [turn(identity="other")], PeerRPCError("lost"))
        self.assertEqual(auto.load(self.path)["state"], "failed")
        with self.assertRaises(PeerRPCError):
            self.recover([turn()])
        self.rpc._verify_turn_permissions.assert_not_called()
        self.assertEqual(self.recover([turn()], [turn(SECOND, "second")]), "second")
        self.assertEqual(auto.load(self.path)["marker"], SECOND)

    def test_partial_conflict_cannot_relabel_either_original_on_restart(self):
        for identity in ("a", "b"):
            with self.subTest(identity=identity):
                self.path.unlink(missing_ok=True)
                with self.assertRaises(PeerRPCError):
                    self.recover([turn(identity="a")], [turn(identity="b")], PeerRPCError("lost"))
                with self.assertRaises(PeerRPCError):
                    self.recover([turn(SECOND, identity)])
                self.assertEqual(auto.load(self.path)["state"], "failed")

    def test_explicit_page_denial_outranks_temporary_damage(self):
        for label in (FIRST, SECOND):
            with self.subTest(label=label):
                self.path.unlink(missing_ok=True)
                denial = PeerRPCError("denied", failed_turns={ROOT: "denied"})
                with self.assertRaisesRegex(PeerRPCError, "denied"):
                    self.recover([turn(label)], [turn(label, "")], denial)
                self.assertEqual(auto.load(self.path)["state"], "failed")
                self.assertEqual(auto.load(self.path)["marker"], label)
                with self.assertRaises(PeerRPCError):
                    self.recover([turn(label)])

    def test_corrupt_or_excessive_original_id_evidence_cannot_enable_recovery(self):
        with self.assertRaises(PeerRPCError):
            self.recover([turn(identity="a"), turn(identity="b")], PeerRPCError("lost"))
        record = auto.load(self.path)
        self.assertEqual(len(record["original_id_hashes"]), 2)
        auto.write_json(self.path, dict(record, original_id_hashes=["invalid"]))
        with self.assertRaises(ValueError):
            self.recover([turn(SECOND, "correction")])
        self.assertFalse(self.cursors)
        self.path.unlink()
        with self.assertRaises(PeerRPCError):
            self.recover([turn(identity=str(i)) for i in range(100)], PeerRPCError("lost"))
        with self.assertRaises(PeerRPCError):
            self.recover([turn(SECOND, "correction")])
        self.assertFalse(self.cursors)

    def test_custom_history_verifier_is_not_bypassed(self):
        class Custom(PeerRPC):
            def find_turn(inner, root, label, timeout):
                raise PeerRPCError("denied", failed_turns={root: "denied"})

        self.rpc = Custom(self.path.parent, codex=sys.executable, team_members=True)
        self.rpc._request = self.page
        with self.assertRaisesRegex(PeerRPCError, "denied"):
            self.recover([turn()])
        self.assertEqual(self.cursors, [])

    def test_scan_interrupted_after_original_pins_identity_without_admitting_output(self):
        with self.assertRaises(PeerRPCError):
            self.recover([turn()], PeerRPCError("lost"))
        self.rpc._verify_turn_permissions.assert_not_called()
        record = auto.load(self.path)
        self.assertEqual((record["turn_id"], record["marker"]), ("original", FIRST))
        with self.assertRaisesRegex(PeerRPCError, "mismatch"):
            self.recover([turn(identity="replacement")])
        self.assertEqual(self.recover([turn()], [turn(SECOND, "correction")]), "correction")

    def test_malformed_later_match_keeps_the_earlier_identity_without_output(self):
        for damaged in (turn(id=""), turn(threadId="other")):
            with self.subTest(damaged=damaged):
                self.path.unlink(missing_ok=True)
                with self.assertRaises(PeerRPCError):
                    self.recover([turn()], [damaged])
                self.rpc._verify_turn_permissions.assert_not_called()
                self.assertEqual(auto.load(self.path)["turn_id"], "original")
                with self.assertRaisesRegex(PeerRPCError, "mismatch"):
                    self.recover([turn(identity="replacement")])
                self.rpc._verify_turn_permissions.reset_mock()

    def test_scan_interrupted_after_correction_never_falls_back_to_original(self):
        with self.assertRaises(PeerRPCError):
            self.recover([turn()], [turn(SECOND, "second")], PeerRPCError("lost"))
        self.rpc._verify_turn_permissions.assert_not_called()
        self.assertEqual(auto.load(self.path)["turn_id"], "second")
        with self.assertRaisesRegex(PeerRPCError, "Unknown delivery"):
            self.recover([turn()])
        self.assertEqual(self.recover([turn(SECOND, "second")]), "second")

    def test_permission_denial_cannot_enable_an_earlier_or_later_answer(self):
        self.rpc._verify_turn_permissions.side_effect = PeerRPCError("denied")
        with self.assertRaisesRegex(PeerRPCError, "denied"):
            self.recover([turn()], [turn(SECOND, "second")])
        self.assertEqual(auto.load(self.path)["state"], "failed")
        self.assertEqual(auto.load(self.path)["marker"], SECOND)
        with self.assertRaises(PeerRPCError):
            self.recover([turn()])
        self.assertEqual(self.cursors, [])

    def test_marker_comparison_needs_no_copy_of_the_body(self):
        class LongText(str):
            def partition(self, *args):
                raise AssertionError("A marker check copied the entire prompt")

        first = turn()
        first["items"][0]["content"][0]["text"] = LongText(FIRST + "\n" + "证据" * 100000)
        self.assertEqual(self.recover([turn(SECOND + "0"), first, turn(SECOND + "\r")]), "original")

    def test_multiline_marker_is_not_one_dispatch_id(self):
        self.pages = [[turn()]]
        self.assertIsNone(self.rpc.find_turn(ROOT, FIRST + "\nOriginal prompt"))

    def test_old_transport_keeps_two_lookups_in_descending_order(self):
        class Transport:
            team_members = True

            def find_turn(inner, root, label, timeout):
                self.cursors.append(label)
                if label == FIRST:
                    return {"turn_id": "t", "status": "completed", "output": turn()["items"][1]["text"]}

        self.rpc = Transport()
        self.assertEqual(self.recover(), "original")
        self.assertEqual(self.cursors, [SECOND, FIRST])


if __name__ == "__main__":
    unittest.main()
