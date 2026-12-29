"""Exercise selective repair, evidence and replay without a live transport."""
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import develop as dev


class PartialRework(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        self.root, self.folder, self.plan = base / "work", base / "run", base / "input.json"
        self.root.mkdir()
        self.folder.mkdir()
        self.original = {"rules": b"shared", **dict.fromkeys("abcd", b"old")}
        for path, data in self.original.items():
            (self.root / path).write_bytes(data)
        tasks = [dict(id=k, files=[k], goal="pair" if k in "ab" else k, acceptance=["verify " + k],
                      read_files=["rules"], depends_on=[]) for k in "abcd"]
        dev.write_json(self.plan, dict(goal="Update outputs", tasks=tasks))
        transport = patch.object(dev, "PeerRPC")
        self.rpc = transport.start().return_value.__enter__.return_value
        self.addCleanup(transport.stop)
        self.rpc.profiles = self.rpc.permissions = {}
        self.rpc.supports_dispatch_events = True
        self.rpc.dispatch_event = None
        self.rpc.start_root.side_effect = list("acd")
        self.rpc.resume_root.side_effect = lambda root, profile: root
        self.rpc.find_turn.side_effect = AssertionError("unexpected lookup of a verified reply")
        self.rpc.run_turns.side_effect = self.send
        self.authors, self.reviews, self.candidates = [], [], []
        self.keep = "a"
        self.pause = self.overstep = self.contradiction = self.single_veto = False

    def invoke(self, resume=False):
        result = dict(run_dir=str(self.folder))
        args = SimpleNamespace(plan=self.plan, resume=resume, auto_plan=not resume, codex="unused", timeout=60)
        dev.run(args, self.root, self.folder, result)
        return result

    def send(self, prompts, timeout, schema):
        reviewing = schema is dev.REVIEW
        replies = {}
        for root, prompt in prompts.items():
            payload = json.loads(prompt.splitlines()[-1])
            task = payload["review_assignment" if reviewing else "your_assignment"]
            key = task["id"]
            self.assertEqual(key != root, reviewing)
            retry = not reviewing and key in self.authors
            if reviewing:
                self.reviews.append(key)
                self.candidates.append(payload["snapshot"]["candidate_sha256"])
                reply = dict(approved=True, reason="checked")
                if key == "a":
                    self.assertEqual(task["files"], ["a", "b"])
                    proposed = {e["path"]: e["after"] for e in payload["proposal"]["edits"]}
                    self.assertEqual(set(proposed), {"a", "b"})
                    self.assertEqual(payload["proposal"]["summary"], "\n".join(
                        f"[{k}] {proposed[k]}" for k in "ab"))
                    if self.contradiction:
                        reply["reason"] = "[a] PASS checked a\n[b] FAIL incorrect b"
                    elif self.single_veto and self.reviews.count(key) == 1:
                        reply["reason"] = "[b] FAIL fix b"
                    elif self.reviews.count(key) == 1:
                        reason = "\n".join(f"[{k}] KEEP independent {k}" if k == self.keep
                                           else f"[{k}] FAIL fix {k}" for k in "ab")
                        reply = dict(approved=False, reason=reason if self.keep else "Check both")
                    else:
                        reply["reason"] = "[a] PASS checked a\n[b] PASS checked b"
            else:
                self.authors.append(key)
                files = task["files"]
                if retry:
                    self.assertEqual(key, "a")
                    self.assertEqual(files, [k for k in "ab" if k != self.keep])
                    self.assertEqual([p["id"] for p in task["parts"]], files)
                edits = [dict(path=k, before="old", after=("fixed " if retry else "first ") + k) for k in files]
                summary = "\n".join(f"[{e['path']}] {e['after']}" for e in edits)
                if retry and self.overstep:
                    edits.append(dict(path=self.keep, before="old", after="unexpected"))
                reply = dict(outcome="edit", edits=edits, summary=summary)
            self.rpc.dispatch_event(root, "sending", None)
            self.rpc.dispatch_event(root, "started", f"turn-{self.rpc.run_turns.call_count}")
            replies[root] = json.dumps(reply)
            self.rpc.dispatch_event(root, "verified", replies[root])
            if retry and self.pause:
                raise KeyboardInterrupt
        return replies

    def unchanged(self):
        self.assertFalse((self.folder / "transaction.json").exists())
        self.assertEqual({p.name: p.read_bytes() for p in self.root.iterdir()}, self.original)

    def check_final(self, result):
        self.assertEqual(result["status"], "applied")
        self.assertEqual(self.authors, list("acda"))
        self.assertEqual(self.reviews, list("acdacd"))
        self.assertEqual(len(set(self.candidates[:3])), 1)
        self.assertNotEqual(self.candidates[0], self.candidates[-1])
        digest = dev.load(self.folder / "transaction.json")["candidate_sha256"]
        self.assertEqual(self.candidates[3:], [digest] * 3)
        expected = {k: ("first " if k == self.keep or k in "cd" else "fixed ") + k for k in "abcd"}
        for k, text in expected.items():
            self.assertEqual((self.root / k).read_bytes(), text.encode())
        row = result["evidence"]["a"]
        self.assertEqual(row["summary"], "\n".join(f"[{k}] {expected[k]}" for k in "ab"))
        self.assertEqual(row.get("retained", {}).get("id"), self.keep)

    def test_keep_first_and_resume_after_verified_repair_of_second(self):
        self.pause = True
        with self.assertRaises(KeyboardInterrupt):
            self.invoke()
        self.unchanged()
        self.pause = False
        self.check_final(self.invoke(resume=True))

    def test_keep_second_and_repair_first(self):
        self.keep = "b"
        self.check_final(self.invoke())

    def test_ambiguous_rejection_requires_both_parts_again(self):
        self.keep = None
        self.check_final(self.invoke())

    def test_repair_cannot_replace_retained_file(self):
        self.overstep = True
        with self.assertRaises(ValueError):
            self.invoke()
        self.unchanged()

    def test_explicit_fail_cannot_be_overridden_by_true(self):
        self.contradiction = True
        self.keep = None
        with self.assertRaises(ValueError):
            self.invoke()
        self.unchanged()

    def test_single_line_veto_requires_author_revision_even_with_group_true(self):
        self.keep = None
        self.single_veto = True
        self.check_final(self.invoke())

    def test_changed_shared_input_invalidates_before_repair_dispatch(self):
        def change_source(prompts, timeout, schema):
            result = self.send(prompts, timeout, schema)
            if schema is dev.REVIEW:
                (self.root / "rules").write_bytes(b"new source")
            return result

        self.rpc.run_turns.side_effect = change_source
        with self.assertRaisesRegex(ValueError, "repair"):
            self.invoke()
        self.assertEqual(self.authors, list("acd"))
        self.assertFalse((self.folder / "transaction.json").exists())
        self.assertEqual((self.root / "rules").read_bytes(), b"new source")
        self.assertEqual((self.root / "a").read_bytes(), b"old")

    def test_unchanged_keep_with_withdrawn_sibling_has_no_edits(self):
        task = dev.plan_draft(dev.load(self.plan))["tasks"][0]
        edits = [dict(path="a", before="old", after="old"), dict(path="b", before="old", after="new")]
        original = dict(outcome="edit", edits=edits, summary="[a] no change\n[b] update")
        verdict = dict(review="[a] KEEP independently verified\n[b] FAIL revert", round=1, candidate_sha256="x")
        repair = dev.local_repair(task, original, verdict, dev.draft(task, original, self.original), {})
        retry = dict(outcome="satisfied", summary="[b] verified original", edits=[])
        result = dev.finish_repair(task, repair, retry, self.original)
        self.assertEqual(result["summary"], "[a] no change\n[b] verified original")
        self.assertEqual(dev.draft(task, result, self.original), {})
