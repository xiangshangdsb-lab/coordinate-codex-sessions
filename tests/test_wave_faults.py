"""Exercise V1 fan-out, completion ordering and recovery using an in-memory protocol."""
from io import StringIO
import json
import os
from pathlib import Path
from queue import Queue
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import develop
import peer_rpc
from peer_permissions import PermissionGrant
from peer_rpc import PeerRPCError


class FixtureGrant(PermissionGrant):
    def verify_turn(self, path, root, turn_id, *, usage_records=None):
        # Only synthetic events. The real V1 wrapper must match the exact model and turn.
        usage_records.read_line(json.dumps(dict(type="turn_context", payload=dict(
            turn_id=turn_id, model="fixture", effort="medium"))))
        return True


class WaveFaults(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name).resolve()
        env = patch.dict(os.environ, CODEX_HOME=str(self.folder), CODEX_THREAD_ID=str(uuid4()),
                         CODEX_TEAM_PARENT_TOOLS="", CODEX_TEAM_TEST_RUN="", COORDINATE_HOST_USAGE="")
        env.start()
        self.addCleanup(env.stop)
        self.plan = develop.parse_plan(dict(
            goal="Separate assignments", acceptance=["Preserve the global rule 甲"],
            tasks=[dict(id=f"t{i}", goal=f"Update {i}", files=[f"{i}.txt"],
                        acceptance=[f"Keep boundary {i}"]) for i in range(10)]))
        self.before = {f"{i}.txt": b"old" for i in range(10)}
        self.roots = [str(uuid4()) for _ in self.plan["tasks"]]
        self.next_root = iter(self.roots)
        self.rpc = develop.PeerRPC(self.folder, codex=sys.executable, team_members=True,
                                   inherit_permissions=True, register_v1_roots=False,
                                   worker_profile={"model": "fixture", "effort": "medium"})
        self.rpc.catalog = {"fixture": {"medium"}}
        self.rpc.host_permissions = FixtureGrant(":read-only", "read-only", {"type": "readOnly"},
                                                 "on-request", "user", "coordinator_turn", ["excluded"])
        self.rpc._request = self.request
        self.rpc._send = self.send
        self.receive = self.rpc._receive
        self.rpc._receive = self.next_event
        self.result, self.outgoing, self.waves = {}, [], []
        self.held = None
        self.fault = None

    def request(self, method, params, **kwargs):
        if method == "thread/name/set":
            return {}
        self.assertEqual(method, "thread/start")
        root = next(self.next_root)
        return dict(thread=dict(id=root, sessionId=root, parentThreadId=None, ephemeral=False,
                                cwd=str(self.folder), path="synthetic", source="cli"),
                    model="fixture", reasoningEffort="medium", isolatedDynamicTools=False,
                    approvalPolicy="on-request", approvalsReviewer="user",
                    sandbox={"type": "readOnly"}, activePermissionProfile={"id": ":read-only"})

    def send(self, message, *, deadline):
        self.assertEqual(message["method"], "turn/start")
        params = message["params"]
        self.assertEqual(params["disabledPluginIds"], ["excluded"])
        self.assertEqual(params["permissions"], ":read-only")
        self.assertEqual(params["approvalPolicy"], "on-request")
        self.assertEqual((params["model"], params["effort"]), ("fixture", "medium"))
        self.outgoing.append(message)

    def batch(self):
        return develop.load(self.folder / "dispatch.json")["data"]["batches"][-1]

    def next_event(self, *args, **kwargs):
        # Don't ACK anything until the coordinator starts receiving. The first
        # root stays pending until every faster peer has been processed.
        if self.outgoing:
            requests, self.outgoing = self.outgoing, []
            roots = [m["params"]["threadId"] for m in requests]
            self.assertCountEqual(roots, self.batch()["markers"])
            self.waves.append(roots)
            self.held = requests[0]
            for message in reversed(requests[1:]):
                self.reply(message)
        if self.rpc.messages.empty():
            self.assertIsNotNone(self.held, "Unexpected wait for an additional protocol frame")
            if len(self.waves) == 1 and self.fault != "author":
                batch = self.batch()
                self.assertEqual(set(batch["answers"]), set(self.roots[1:]))
                self.assertIsNone(batch["sent"][self.roots[0]])
            self.reply(self.held)
            self.held = None
        return self.receive(*args, **kwargs)

    def reply(self, request):
        params = request["params"]
        root = params["threadId"]
        actor = self.roots.index(root)
        prompt = params["input"][0]["text"]
        data = json.loads(prompt[prompt.index('{"team_plan":'):])
        self.assertEqual(data["team_plan"]["acceptance"], self.plan["acceptance"])
        reviewing = params["outputSchema"] == develop.REVIEW
        target = (actor - 1) % 10 if reviewing else actor
        task = self.plan["tasks"][target]
        self.assertEqual(data["review_assignment" if reviewing else "your_assignment"], task)
        turn = dict(id=str(uuid4()), threadId=root, status="completed", error=None)
        if reviewing:
            self.assertEqual(data["proposal"]["edits"][0]["path"], task["files"][0])
            verdict = True
            if self.fault == "revise" and len(self.waves) == 2:
                if target == 4:
                    verdict = 1  # Malformed approval must go back to this reviewer only.
                if target == 8:
                    verdict = False
            answer = dict(approved=verdict, reason=f"review-{target}")
            if self.fault == "review" and target == 3:
                turn["error"] = {"message": "invalid completion"}
        else:
            if self.fault == "author" and target == 3:
                turn.update(status="failed", error={"message": "failed author"})
            value = f"new-{target}"
            if len(self.waves) > 1:
                self.assertEqual(data["review_feedback"], "review-8")
                value = "revised"
            answer = dict(outcome="edit", summary=f"author-{target}",
                          edits=[dict(path=task["files"][0], before="old", after=value)])
        if self.fault == "reroute" and reviewing and target == 3:
            self.rpc.messages.put(dict(method="model/rerouted", params=dict(
                threadId=root, turnId=turn["id"], fromModel="fixture", toModel="other")))
        # The stream supplied the answer. The terminal frame omits its items
        # and arrives before the launch ACK, including on a failed turn.
        self.rpc.messages.put(dict(method="item/completed", params=dict(threadId=root, turnId=turn["id"],
            item=dict(type="agentMessage", phase="final_answer", text=json.dumps(answer)))))
        self.rpc.messages.put(dict(method="turn/completed", params=dict(threadId=root, turn=turn)))
        self.rpc.messages.put(dict(id=request["id"], result=dict(turn={"id": turn["id"]})))
        if self.fault == "late" and reviewing and target == 3:
            # The first copy can already be checkpointed when the conflict arrives.
            duplicate = dict(turn, error={})
            self.rpc.messages.put(dict(method="turn/completed", params=dict(threadId=root, turn=duplicate)))

    def exercise(self, fault):
        self.fault = fault
        return develop.collaborate(self.rpc, self.plan, self.before, self.folder,
                                   time.monotonic() + 30, self.result, project="offline",
                                   context={"plan": self.plan})

    def test_slow_first_root_and_out_of_order_review_corrections(self):
        changed = self.exercise("revise")
        reviewers = self.roots[1:] + self.roots[:1]
        self.assertEqual(self.waves, [self.roots, reviewers, [reviewers[4]], [self.roots[8]], reviewers])
        self.assertEqual(changed, {f"{i}.txt": b"revised" if i == 8 else f"new-{i}".encode()
                                   for i in range(10)})
        old = develop.load(self.folder / "reviews-1.json")
        final = self.result["evidence"]
        self.assertEqual(len(final), 10)
        self.assertEqual(len({row["candidate_sha256"] for row in final.values()}), 1)
        for label, row in final.items():
            self.assertIs(row["approved"], True)
            self.assertEqual(row["round"], 2)
            self.assertNotEqual(row["candidate_sha256"], old[label]["candidate_sha256"])
        self.assertIsNone(self.rpc.review_batch)

    def check_failure(self, stage, index):
        with self.assertRaises(PeerRPCError) as caught:
            self.exercise(stage)
        failed = self.roots[index]
        siblings = set(self.roots) - {failed}
        self.assertEqual(set(caught.exception.failed_turns), {failed})
        self.assertEqual(set(caught.exception.completed_replies), siblings)
        batch = self.batch()
        self.assertEqual(set(batch["failed"]), {failed})
        self.assertEqual(batch["answers"].keys() - batch["failed"].keys(), siblings)
        if stage != "late":
            self.assertNotIn(failed, batch["answers"])
        self.assertEqual(len(self.waves), 1 if stage == "author" else 2)
        self.assertNotIn("review_sha256", self.result)
        self.assertFalse((self.folder / "reviews-1.json").exists())

    def test_failed_author_preserves_all_other_answers_and_stops_before_review(self):
        self.check_failure("author", 3)

    def test_completed_with_error_cannot_approve_from_a_streamed_final(self):
        self.check_failure("review", 4)

    def test_late_conflict_cannot_reuse_a_previously_verified_approval(self):
        self.check_failure("late", 4)

    def test_rerouted_review_cannot_approve_from_a_streamed_final(self):
        self.check_failure("reroute", 4)

    def test_drain_reroute_quarantines_only_the_matching_turn(self):
        root = self.roots[0]
        self.rpc.working_roots.add(root)
        for uid in ("old", "current"):
            self.rpc.messages.put(dict(method="turn/completed", params=dict(
                threadId=root, turn=dict(id=uid, status="completed", error=None))))
        self.rpc.messages.put(dict(method="model/rerouted", params=dict(
            threadId=root, turnId="current", fromModel="fixture", toModel="other")))
        self.rpc._drain_turn_evidence([], {root})
        self.assertEqual(self.rpc.finished_turns[root, "old"]["status"], "completed")
        self.assertEqual(self.rpc.finished_turns[root, "current"]["status"], "conflict")

    def test_reroute_stdio_notifications_are_development_only(self):
        notice = dict(method="model/rerouted", params=dict(
            threadId=self.roots[0], turnId="current", fromModel="fixture", toModel="other"))
        shared = peer_rpc.PeerRPC(self.folder, codex=sys.executable, team_members=True)
        for rpc in (self.rpc, shared):
            with self.subTest(rpc=type(rpc).__name__):
                messages = Queue()
                rpc._read_stdout(SimpleNamespace(stdout=StringIO(json.dumps(notice) + "\n")), messages)
                self.assertEqual(messages.qsize(), 2 if rpc is self.rpc else 1)
                if rpc is self.rpc:
                    self.assertEqual(messages.get_nowait(), notice)
                self.assertIs(messages.get_nowait(), peer_rpc._END_OF_STREAM)

    def test_drain_keeps_a_conflicting_completion_quarantined(self):
        root = self.roots[0]
        for errors in (({}, None), (None, {})):
            uid = str(uuid4())
            for error in errors:
                self.rpc.messages.put(dict(method="turn/completed", params=dict(
                    threadId=root, turn=dict(id=uid, status="completed", error=error))))
            self.rpc._drain_turn_evidence([], {root})
            self.assertEqual(self.rpc.finished_turns[root, uid]["status"], "conflict")


if __name__ == "__main__":
    unittest.main()
