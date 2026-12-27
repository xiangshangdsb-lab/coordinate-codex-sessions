"""Managed peers acknowledge only the exact terminal result processed by this client."""
import io
import json
import os
from pathlib import Path
from queue import Queue
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from peer_rpc import PeerRPC, PeerRPCError


class MemberReceipts(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.parent, self.worker, self.other = (str(uuid4()) for _ in range(3))
        env = patch.dict(os.environ, CODEX_HOME=str(self.home), CODEX_THREAD_ID=self.parent,
                         CODEX_TEAM_KEEP_NOTIFICATIONS="0")
        env.start()
        self.addCleanup(env.stop)
        self.turn = "completed-member-turn"

    @staticmethod
    def event(root, turn, revision="observed"):
        return {"method": "thread/readState/changed", "params": {
            "threadId": root, "readState": {"revision": revision, "firstUnread": {"type": "turn", "turnId": turn}}}}

    def run_batch(self, notifications, *, result="answer", terminal="completed", verified=True,
                  conflict=False, sibling=False, host_mode=None, root=None, team=True, ack=True, starts_first=False,
                  after_completion=(), streamed=False, delayed_check=False):
        root = root or self.worker
        rpc = PeerRPC(self.home, codex=sys.executable, team_members=team, inherit_permissions=team,
                      register_v1_roots=host_mode is None, host_mode=host_mode)
        self.addCleanup(rpc.close)
        grant = Mock()
        grant.parameters.return_value = {}
        def check(*args):
            if delayed_check and grant.verify_turn.call_count == 1:
                return False
            return True if verified else self.deny()

        grant.verify_turn.side_effect = check
        rpc.host_permissions = grant if team else None
        self.sent = []
        self.updates = []
        self.finished_at_update = []
        self.rpc = rpc
        targets = [root, self.other] if sibling else [root]
        for member in targets:
            rpc.roots.add(member)
            rpc.permissions[member] = {}
            rpc.rollout_paths[member] = str(self.home / (member + ".jsonl"))

        def send(data, **options):
            self.sent.append(data["method"])
            if data["method"] == "thread/readState/update":
                self.finished_at_update.append(set(rpc.finished_turns))
                self.updates.append(data["params"])
                if ack:
                    failed = {"code": -32600, "message": "conflict", "data": {"reason": "readStateConflict"}}
                    reply = {"error": failed} if conflict else {
                        "result": {"readState": {"revision": "after", "firstUnread": None}}}
                    rpc.messages.put({"id": data["id"], **reply})

        rpc._send = send
        starts = []
        for index, member in enumerate(targets, 1):
            turn_id = self.turn if index == 1 else "other-turn"
            starts.append({"id": index, "result": {"turn": {"id": turn_id}}})
        if starts_first:
            for start in starts:
                rpc.messages.put(start)
        for index, (member, start) in enumerate(zip(targets, starts), 1):
            turn_id = start["result"]["turn"]["id"]
            if not starts_first:
                rpc.messages.put(start)
            if index == 1:
                for event in notifications:
                    rpc.messages.put(event)
            answer = {"type": "agentMessage", "phase": "final_answer", "text": result}
            if streamed:
                rpc.messages.put({"method": "item/completed", "params": {
                    "threadId": member, "turnId": turn_id, "item": answer}})
            rpc.messages.put({"method": "turn/completed", "params": {"threadId": member, "turn": {
                "id": turn_id, "status": terminal if index == 1 else "completed",
                "items": [] if streamed else [answer]}}})
            if index == 1:
                for event in after_completion:
                    rpc.messages.put(event)
        return rpc.run_turns(dict.fromkeys(targets, "Inspect"), timeout=2)

    @staticmethod
    def deny():
        raise ValueError("mismatched permission grant")

    def test_normal_and_dsh_members_acknowledge_only_the_original_revision(self):
        event = self.event(self.worker, self.turn)
        for mode in (None, "danger-full-access"):
            with self.subTest(mode=mode):
                answers = self.run_batch([event, event], host_mode=mode, sibling=True)
                self.assertEqual(answers, {self.worker: "answer", self.other: "answer"})
                self.assertEqual(self.updates, [{"threadId": self.worker, "expectedRevision": "observed",
                                                "operation": {"type": "read"}}])
                self.assertEqual(self.sent.count("turn/start"), 2)
                self.assertFalse(self.rpc.responses)

    def test_missing_unsupported_or_foreign_state_is_left_alone(self):
        manual = self.event(self.worker, self.turn)
        manual["params"]["readState"]["firstUnread"] = {"type": "threadStart"}
        for events in ([], [manual], [self.event(self.worker, "earlier")],
                       [self.event(self.parent, self.turn)], [self.event(self.other, self.turn)],
                       [self.event(self.worker, self.turn, "")], [self.event(self.worker, self.turn, True)]):
            with self.subTest(events=events):
                self.assertEqual(self.run_batch(events), {self.worker: "answer"})
                self.assertEqual(self.sent, ["turn/start"])
        for options in (dict(root=self.parent), dict(team=False)):
            root = options.get("root", self.worker)
            self.run_batch([self.event(root, self.turn)], **options)
            self.assertFalse(self.updates)

    def test_conflict_is_not_retried_and_missing_reply_cannot_fail_the_work(self):
        for options in (dict(conflict=True), dict(ack=False)):
            with self.subTest(options=options):
                self.assertEqual(self.run_batch([self.event(self.worker, self.turn)], **options),
                                 {self.worker: "answer"})
                self.assertEqual(len(self.updates), 1)
                self.assertEqual(self.sent.count("turn/start"), 1)

    def test_failed_unverified_and_empty_results_keep_their_attention_state(self):
        for options in (dict(verified=False), dict(terminal="failed"), dict(terminal="interrupted"), dict(result="")):
            with self.subTest(options=options):
                with self.assertRaises(PeerRPCError):
                    self.run_batch([self.event(self.worker, self.turn)], **options)
                self.assertFalse(self.updates)

    def test_receipt_precedes_sibling_completion_after_both_starts(self):
        answers = self.run_batch([self.event(self.worker, self.turn)], sibling=True, starts_first=True)
        self.assertEqual(answers, {self.worker: "answer", self.other: "answer"})
        self.assertEqual(self.finished_at_update, [{(self.worker, self.turn)}])
        self.assertEqual(self.rpc.notices.status, {(self.worker, self.turn): "read"})

    def test_queued_receipt_after_completion_uses_first_revision_once(self):
        events = [self.event(self.worker, self.turn, rev) for rev in ("first", "first", "later")]
        for sibling in (False, True):
            for conflict in (False, True):
                with self.subTest(sibling=sibling, conflict=conflict):
                    expected = {self.worker: "answer"}
                    if sibling:
                        expected[self.other] = "answer"
                    self.assertEqual(self.run_batch([], after_completion=events, starts_first=True,
                                                    sibling=sibling, conflict=conflict), expected)
                    self.assertEqual(self.sent, ["turn/start"] * len(expected) + ["thread/readState/update"])
                    self.assertEqual(self.updates, [{"threadId": self.worker, "expectedRevision": "first",
                                                     "operation": {"type": "read"}}])
                    self.assertEqual(self.finished_at_update, [{(self.worker, self.turn)}])
                    self.assertEqual(self.rpc.notices.status, {
                        (self.worker, self.turn): "unconfirmed" if conflict else "read"})

    def test_queued_receipt_requires_matching_turn_and_valid_answer(self):
        manual = self.event(self.worker, self.turn)
        manual["params"]["readState"]["firstUnread"] = {"type": "threadStart"}
        for event in (manual, self.event(self.worker, "another-turn")):
            with self.subTest(event=event):
                self.assertEqual(self.run_batch([], after_completion=[event], sibling=True, starts_first=True),
                                 {self.worker: "answer", self.other: "answer"})
                self.assertEqual(self.sent, ["turn/start"] * 2)
        for options in (dict(verified=False), dict(result="  "), dict(terminal="failed"),
                        dict(terminal="interrupted")):
            with self.subTest(options=options):
                with self.assertRaises(PeerRPCError):
                    self.run_batch([], after_completion=[self.event(self.worker, self.turn)],
                                   sibling=True, starts_first=True, **options)
                self.assertEqual(self.sent, ["turn/start"] * 2)

    def test_late_notice_cannot_skip_conflicting_terminal_information(self):
        for status, text in (("failed", "answer"), ("completed", "different")):
            with self.subTest(status=status):
                dispute = {"method": "turn/completed", "params": {"threadId": self.worker, "turn": {
                    "id": self.turn, "status": status, "items": [
                        {"type": "agentMessage", "phase": "final_answer", "text": text}]}}}
                self.run_batch([], after_completion=[dispute, self.event(self.worker, self.turn)])
                self.assertFalse(self.updates)

    def test_late_notice_cannot_confirm_a_replaced_or_blank_streamed_answer(self):
        for sibling in (False, True):
            for text in ("  ", "replacement"):
                with self.subTest(sibling=sibling, text=text):
                    update = {"method": "item/completed", "params": {
                        "threadId": self.worker, "turnId": self.turn,
                        "item": {"type": "agentMessage", "phase": "final_answer", "text": text}}}
                    try:
                        self.run_batch([], streamed=True, sibling=sibling, starts_first=True,
                                       after_completion=[update, self.event(self.worker, self.turn)])
                    except PeerRPCError:
                        self.assertTrue(sibling and not text.strip())
                    self.assertFalse(self.updates)

    def test_late_conflicting_final_cannot_hide_behind_completed_snapshot(self):
        for text in (" ", "changed"):
            with self.subTest(text=text):
                incoming = {"method": "item/completed", "params": {
                    "threadId": self.worker, "turnId": self.turn,
                    "item": {"type": "agentMessage", "phase": "final_answer", "text": text}}}
                self.run_batch([], sibling=True, starts_first=True,
                               after_completion=[incoming, self.event(self.worker, self.turn)])
                self.assertFalse(self.updates)

    def test_disputed_finals_cannot_be_rearmed_by_a_later_permission_check(self):
        for text in (" ", "different", "answer"):
            for before_terminal in (True, False):
                with self.subTest(text=text, before_terminal=before_terminal):
                    final = {"method": "item/completed", "params": {
                        "threadId": self.worker, "turnId": self.turn,
                        "item": {"type": "agentMessage", "phase": "final_answer", "text": text}}}
                    notice = self.event(self.worker, self.turn)
                    self.run_batch([final] if before_terminal else [], sibling=True, starts_first=True,
                                   delayed_check=True, after_completion=[notice] if before_terminal else [final, notice])
                    self.assertEqual(len(self.updates), int(text == "answer"))

    def test_optional_receipt_does_not_execute_or_lose_queued_tools(self):
        tool = {"id": 83, "method": "item/tool/call", "params": {"threadId": self.worker}}
        reply = {"id": 51, "result": {}}
        self.assertEqual(self.run_batch([], after_completion=[tool, reply]), {self.worker: "answer"})
        self.assertEqual(self.sent, ["turn/start"])
        self.assertEqual([self.rpc.messages.get_nowait() for _ in range(2)], [tool, reply])

    def test_new_revision_cannot_replace_original_even_on_conflict(self):
        events = [self.event(self.worker, self.turn, rev) for rev in ("first", "second")]
        self.assertEqual(self.run_batch(events, conflict=True), {self.worker: "answer"})
        self.assertEqual(self.updates, [{"threadId": self.worker, "expectedRevision": "first",
                                         "operation": {"type": "read"}}])
        self.assertEqual(self.rpc.notices.status, {(self.worker, self.turn): "unconfirmed"})

    def test_wrapped_lifecycle_and_invalid_notifiers_are_preserved(self):
        config = self.home / "config.toml"
        for command in ('["wrapper", "turn-ended", "toast"]', '["CODEX-COMPUTER-USE.exe"]',
                        '["toast", 1]', '["broken"'):
            with self.subTest(command=command):
                original = ("notify = " + command).encode()
                config.write_bytes(original)
                rpc = PeerRPC(self.home, codex=sys.executable, team_members=True, inherit_permissions=True)
                self.assertNotIn("notify=[]", rpc._cli_options)
                self.assertEqual(config.read_bytes(), original)

    def test_user_can_keep_member_notifications(self):
        with patch.dict(os.environ, CODEX_TEAM_KEEP_NOTIFICATIONS="1"):
            self.run_batch([self.event(self.worker, self.turn)])
            self.assertEqual(self.sent, ["turn/start"])

    def test_stdio_reader_delivers_receipt_changes(self):
        rpc = PeerRPC(self.home, codex=sys.executable, team_members=True, inherit_permissions=True)
        event = self.event(self.worker, self.turn)
        messages = Queue()
        rpc._read_stdout(SimpleNamespace(stdout=io.StringIO(json.dumps(event) + "\n")), messages)
        self.assertEqual(messages.get_nowait(), event)

    def test_completion_command_override_is_local_to_the_member_process(self):
        config = self.home / "config.toml"
        custom = 'notify = ["toast-helper", "finished"]\n'
        builtin = 'notify = ["C:/Program Files/Tools/codex-computer-use.exe", "turn-ended"]\n'
        for settings, keep in ((custom, False), (custom, True), (builtin, False),
                               ('notify = ["SkyComputerUseClient", "turn-ended"]\n', False),
                               ('[profile.unrelated]\nnotify = ["notify"]\n', False)):
            with self.subTest(settings=settings, keep=keep):
                config.write_bytes(settings.encode())
                with patch.dict(os.environ, CODEX_TEAM_KEEP_NOTIFICATIONS=str(int(keep))):
                    rpc = PeerRPC(self.home, codex=sys.executable, team_members=True, inherit_permissions=True)
                    opts = rpc._cli_options
                    expected = settings == custom and not keep and sys.version_info >= (3, 11)
                    self.assertEqual("notify=[]" in opts, expected)
                    self.assertNotIn("--disable", opts)
                    self.assertNotIn("notify=[]", PeerRPC(self.home, codex=sys.executable)._cli_options)
                self.assertEqual(config.read_bytes(), settings.encode())
