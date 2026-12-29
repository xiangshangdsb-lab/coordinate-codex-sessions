"""A public gallery, map and unrelated font. Never use project or user inputs."""
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import develop as dev


def locations(edits, remove_last, show_public):
    # The gallery emits members and the map consumes them without its own edit history.
    members = set()
    for action, item in edits:
        if action == "publish":
            members.add(item)
        elif remove_last or len(members) > 1:
            members.discard(item)
    visible = sorted(members) if show_public else []
    return visible, len(visible)


class Gallery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name).resolve()
        self.root, self.folder, self.plan = home / "workspace", home / "run", home / "draft.json"
        self.root.mkdir()
        self.folder.mkdir()
        (self.root / "spec").write_bytes(b"public fixture")
        tasks = [dict(id=k, files=[k], goal=goal, acceptance=criteria, read_files=["spec"], depends_on=[])
                 for k, goal, criteria in [
                     ("A", "Gallery membership", ["Publishing adds a member", "Repeated publication is idempotent"]),
                     ("B", "Public map", ["Show members", "Count visible markers"]),
                     ("C", "Font", ["Use a legible weight"])]]
        self.joint = dict(id="withdraw", members=["A", "B"],
                          acceptance="Withdrawing the final public edit removes the marker and count")
        self.scope = dict(complete=True, reuse=True, joints=[self.joint])
        self.data = dict(goal="Public atlas", tasks=tasks, review_scope=self.scope)
        self.repair, self.break_withdrawal = "C", False
        self.approvals, self.seen, self.joint_runs = [], [], []
        self.authored = set()
        self.pause = self.conflict = self.missing = self.stale = False
        self.unbounded = None
        mock = patch.object(dev, "PeerRPC")
        self.rpc = mock.start().return_value.__enter__.return_value
        self.addCleanup(mock.stop)
        self.rpc.supports_dispatch_events = True
        self.rpc.dispatch_event = None
        self.rpc.profiles = self.rpc.permissions = {}
        self.rpc.start_root.side_effect = list("ABC")
        self.rpc.resume_root.side_effect = lambda root, profile: root
        self.rpc.run_turns.side_effect = self.turns
        self.rpc.find_turn.side_effect = AssertionError("duplicate lookup")

    def run_plan(self, resume=False):
        if not resume:
            dev.write_json(self.plan, self.data)
        result = dict(run_dir=str(self.folder))
        dev.run(SimpleNamespace(plan=self.plan, auto_plan=False, resume=resume, codex="unused", timeout=30),
                self.root, self.folder, result)
        return result

    def turns(self, prompts, timeout, schema):
        replies = {}
        for root, prompt in prompts.items():
            payload = json.loads(prompt.splitlines()[-1])
            reviewing = "review_assignment" in payload
            task = payload["review_assignment" if reviewing else "your_assignment"]
            key = task["id"]
            self.assertEqual(key != root, reviewing)
            if not reviewing:
                revised = key in self.authored
                self.authored.add(key)
                content = {"A": "keep_last" if revised and self.break_withdrawal else "remove_last",
                           "B": "show_public", "C": "regular" if revised else "thin"}[key]
                reply = dict(outcome="edit", summary=("更新 🍎 " if revised else "初次 🎨 ") + key,
                             edits=[dict(path=key, before="", after=content)])
            else:
                self.seen.append(key)
                report = payload["review_contract"]
                values = {k: v["edits"][0]["after"] for k, v in
                          {key: payload["proposal"], **payload["neighbors"]}.items() if "edits" in v}
                events = [("publish", "pin"), ("publish", "pin")]
                args = (values.get("A") == "remove_last", values.get("B") == "show_public")
                checks = []
                for name in report["checks"]:
                    success = True
                    if name == "+withdraw":
                        self.assertNotIn(root, "AB")
                        self.assertEqual(payload["team_plan"]["review_scope"]["joints"], [self.joint])
                        self.assertTrue({"A","B","spec"} <= payload["snapshot"]["baseline_sha256"].keys())
                        self.assertEqual(locations(events, *args), (["pin"], 1))
                        success = locations(events + [("withdraw", "pin")], *args) == ([], 0)
                        self.joint_runs.append((root, success))
                    elif key != "C":
                        self.assertEqual(locations(events, *args), (["pin"], 1))
                    if key == self.repair and self.seen.count(key) == 1 and name.endswith("/1"):
                        success = False
                    checks.append(dict(id=name, status="PASS" if success else "FAIL", evidence="fixture " + name))
                ok = all(c["status"] == "PASS" for c in checks)
                reply = dict(approved=ok or self.conflict, bounded=(key, self.seen.count(key)) != self.unbounded,
                             reason="checked fixture", checks=checks)
                if self.stale and key == "B":
                    reply["checks"][-1]["status"] = "KEEP"
                if self.missing and key == "B":
                    reply["checks"].pop()
                self.approvals.append(ok)
            self.rpc.dispatch_event(root, "sending", None)
            self.rpc.dispatch_event(root, "started", str(self.rpc.run_turns.call_count))
            replies[root] = json.dumps(reply)
            self.rpc.dispatch_event(root, "verified", replies[root])
            if self.pause and reviewing and self.seen.count(key) == 2:
                raise KeyboardInterrupt
        return replies

    def test_font_only_reuses_joint_proof_and_checks_origin_at_settlement(self):
        result = self.run_plan()
        self.assertEqual(self.seen, list("ABCC"))
        self.assertEqual(self.joint_runs, [("C", True)])
        receipts = result["evidence"]
        self.assertNotIn("origin", receipts["C"])
        for k in "AB":
            self.assertEqual(receipts[k]["origin"]["round"], 1)
            self.assertEqual(receipts[k]["round"], 2)
            self.assertEqual(receipts[k]["candidate_sha256"], receipts["C"]["candidate_sha256"])
        self.assertEqual(receipts["B"]["reviewer_thread_id"], "C")
        self.assertEqual([c["id"] for c in receipts["B"]["checks"]], ["B/1", "B/2", "+withdraw"])
        path = self.folder / "reviews-1.json"
        rows = dev.load(path)
        rows["B"]["checks"][-1]["evidence"] = "substituted proof"
        dev.write_json(path, rows)
        with self.assertRaises(ValueError):
            dev.check_approvals(self.folder, dev.load(self.folder / "transaction.json"))

    def test_changed_gallery_breaks_joint_even_when_local_checks_pass(self):
        self.repair, self.break_withdrawal, self.conflict = "A", True, True
        with self.assertRaises(ValueError):
            self.run_plan()
        self.assertEqual(self.joint_runs[:2], [("C", True), ("C", False)])
        self.assertEqual(self.seen[:5], list("ABCAB"))
        self.assertFalse((self.folder / "transaction.json").exists())
        self.assertEqual([p.name for p in self.root.iterdir()], ["spec"])

    def test_unbounded_reviewer_completes_full_review(self):
        self.unbounded = ("C", 2)
        result = self.run_plan()
        self.assertCountEqual(self.seen, list("ABCABC"))
        self.assertTrue(all("origin" not in row for row in result["evidence"].values()))

    def test_uncertain_plan_keeps_joint_check_and_reviews_all(self):
        self.scope["complete"] = False
        self.run_plan()
        self.assertEqual(self.seen, list("ABCABC"))
        self.assertEqual(self.joint_runs, [("C", True)] * 2)

    def test_missing_joint_never_installs(self):
        self.missing = True
        with self.assertRaises(ValueError):
            self.run_plan()
        self.assertFalse((self.folder / "transaction.json").exists())

    def test_replay_verified_review_does_not_repeat_or_trust_progress(self):
        self.pause = True
        with self.assertRaises(KeyboardInterrupt):
            self.run_plan()
        self.pause = False
        self.assertEqual(dev.load_context(self.folder)["prompt_version"], 9)
        dev.write_json(self.folder / "reviews-1.json", {})
        result = self.run_plan(resume=True)
        self.assertEqual(self.seen, list("ABCC"))
        self.assertTrue(result["evidence"]["B"]["origin"])

    def test_joint_needs_outside_witness(self):
        self.joint["members"].append("C")
        with self.assertRaises(ValueError):
            self.run_plan()
        self.rpc.start_root.assert_not_called()

    def test_frozen_group_replays_but_joint_members_stay_independent(self):
        self.data["tasks"].extend(dict(id=k, files=[k], goal="Tiny", acceptance=["check "+k],
                                      read_files=["spec"], depends_on=[]) for k in "DEF")
        for task in self.data["tasks"]:
            task["goal"] = "Tiny"
        planned = dev.plan_draft(self.data)
        self.assertEqual(dev.planning_report(planned)["groups"], {"C": ["C","D"]})
        self.assertEqual(dev.restore_plan(planned), planned)

    def test_global_criteria_and_prior_uncertainty_disable_reuse(self):
        self.data["acceptance"] = ["Combined site behavior"]
        self.run_plan()
        self.assertEqual(self.seen, list("ABCABC"))

    def test_identity_change_blocks_before_dispatch(self):
        self.pause = True
        with self.assertRaises(KeyboardInterrupt):
            self.run_plan()
        path = self.folder / "progress.json"
        progress = dev.load(path)
        progress["workers"][1]["reviewer_thread_id"] = "A"
        dev.write_json(path, progress)
        with self.assertRaises(ValueError):
            self.run_plan(resume=True)
        self.rpc.resume_root.assert_not_called()

    def test_inputs_must_match_even_without_dependency_edges(self):
        def mutate(prompts, timeout, schema):
            reply = self.turns(prompts, timeout, schema)
            if self.seen == list("ABC"):
                (self.root / "spec").write_bytes(b"new")
            return reply
        self.rpc.run_turns.side_effect = mutate
        with self.assertRaises(ValueError):
            self.run_plan()
        self.assertEqual(self.seen, list("ABC"))
        self.assertFalse((self.folder / "transaction.json").exists())

    def test_joint_requires_explicit_current_result(self):
        self.stale = True
        with self.assertRaises(ValueError):
            self.run_plan()
        self.assertFalse((self.folder / "transaction.json").exists())

    def test_misspelled_relation_cannot_be_ignored(self):
        self.data["tasks"][2]["related_tasks"] = ["B"]
        with self.assertRaises(ValueError):
            self.run_plan()
        self.rpc.start_root.assert_not_called()

    def test_legacy_part_veto_survives_contradictory_structured_passes(self):
        task = dict(id="A", parts=[dict(id=k, acceptance=[k]) for k in "AB"], files=["A", "B"],
                    depends_on=[], read_files=["spec"])
        plan = dict(tasks=[task, self.data["tasks"][-1]], review_scope=dict(self.scope, joints=[]))
        contract = dev.scoped.ReviewMap(plan, {"A":"C", "C":"A"})
        checks = [dict(id=k + "/1", status="PASS", evidence="checked") for k in "AB"]
        reply = dict(approved=True, bounded=True, reason="[A] PASS ok\n[B] FAIL broken", checks=checks)
        verdict, detail = contract.verdict("A", json.dumps(reply))
        self.assertFalse(verdict["approved"])
        self.assertFalse(detail["bounded"])

    def test_original_review_changed_in_replay_cannot_attach_to_old_batch(self):
        from develop_checkpoint import _digest
        self.pause = True
        with self.assertRaises(KeyboardInterrupt):
            self.run_plan()
        self.pause = False
        path = self.folder / "dispatch.json"
        stored = dev.load(path)
        first = next(b for b in stored["data"]["batches"] if b["stage"] == "review")
        old = json.loads(first["answers"]["C"])
        old["checks"][-1]["evidence"] = "different conclusion"
        first["answers"]["C"] = json.dumps(old)
        stored["sha256"] = _digest(stored["data"])
        dev.write_json(path, stored)
        with self.assertRaisesRegex(ValueError, "replay mismatch"):
            self.run_plan(resume=True)
        self.assertEqual(self.seen, list("ABCC"))
        self.assertFalse((self.folder / "transaction.json").exists())


class ScopeComparison(unittest.TestCase):
    def test_full_and_selective_have_identical_proofs(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
        self.addCleanup(sys.path.pop, 0)
        import measure_review as lab
        for case, count in (("pair", 13), ("joint", 15), ("uncertain", 20), ("holdout", 13)):
            with self.subTest(case=case):
                baseline = lab.exercise(case, "full")
                actual = lab.exercise(case, "selective")
                self.assertEqual((baseline["reviewed"], baseline["false_keep"]), (20, 0))
                self.assertEqual((actual["reviewed"], actual["extra"], actual["false_keep"]), (count, 0, 0))
                self.assertEqual(actual["proof"], baseline["proof"])
                self.assertEqual(actual["restarts"], 1)
                if count != 20:
                    self.assertLess(actual["turns"], baseline["turns"])
                    self.assertLess(actual["wire_bytes"], baseline["wire_bytes"])
                else:
                    self.assertEqual(actual["turns"], baseline["turns"])
                self.assertIsNone(actual["tokens"])
