"""Exercise all three transaction gates with real v9 approvals and synthetic workers."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sys
from threading import Event
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_scoped_review as fixture

dev = fixture.dev


class Settlement(unittest.TestCase):
    def setUp(self):
        self.demo = fixture.Gallery()
        self.demo.setUp()
        self.addCleanup(self.demo.doCleanups)
        self.folder = self.demo.folder
        self.journal = self.folder / "transaction.json"

    def between_checks(self, phase, mutate):
        write = dev.write_json
        fired = []
        def intercept(path, value, **kwargs):
            write(path, value, **kwargs)
            if path == self.journal and value["phase"] == phase and not fired:
                fired.append(phase)
                mutate(value)
        with patch.object(dev, "write_json", intercept):
            self.demo.run_plan()
        self.assertEqual(fired, [phase])

    def test_all_inputs_reread_at_each_gate_only_one_scope_validation(self):
        reads = []
        original = Path.open
        def observe(path, *args, **kw):
            stream = original(path, *args, **kw)
            if path.parent == self.folder and stream.mode.startswith("r"):
                reads.append(path.name)
            return stream
        with patch.object(Path, "open", observe), patch.object(dev, "review_digest", wraps=dev.review_digest) as hashes:
            self.demo.run_plan()
        for name in ("reviews-1.json", "reviews-2.json", "proposals-1.json", "proposals-2.json", "plan.json",
                     "progress.json"):
            self.assertEqual(reads.count(name), 3, name)
        self.assertEqual(hashes.call_count, 2)  # issuance, then one full validation
        with patch.object(dev, "review_digest", wraps=dev.review_digest) as cold:
            self.demo.run_plan(resume=True)
        self.assertEqual(cold.call_count, 1)

    def test_machine_journals_use_compact_json_with_full_unicode(self):
        self.demo.run_plan()
        for path in [self.journal, self.folder / "progress.json"]:
            raw = path.read_text(encoding="utf-8")
            self.assertEqual(raw, json.dumps(json.loads(raw), ensure_ascii=False, separators=(",", ":")) + "\n")
        self.assertIn("更新 🍎", (self.folder / "progress.json").read_text(encoding="utf-8"))

    def replace(self, name, old, new):
        path = self.folder / name
        info = path.stat()
        data = path.read_bytes()
        updated = data.replace(old.encode(), new.encode())
        self.assertNotEqual(updated, data)
        self.assertEqual(len(updated), len(data))
        other = path.with_suffix(".new")
        other.write_bytes(updated)
        os.replace(other, path)
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))

    def test_origin_evidence_same_size_and_timestamp_changed_before_install(self):
        with self.assertRaisesRegex(ValueError, "rolled back"):
            self.between_checks("applying", lambda _: self.replace("reviews-1.json", "fixture +withdraw",
                                                                     "changed +withdraw"))
        self.assertEqual([p.name for p in self.demo.root.iterdir()], ["spec"])

    def test_earlier_proposal_evidence_only_change_blocks_cleanup(self):
        with self.assertRaisesRegex(ValueError, "original evidence"):
            self.between_checks("committed", lambda _: self.replace("proposals-1.json", "初次", "伪造"))
        with self.assertRaises(ValueError):
            self.demo.run_plan(resume=True)

    def test_roster_change_in_progress_fails(self):
        with self.assertRaises(ValueError):
            self.between_checks("applying", lambda _: self.replace("progress.json", "Gallery", "gallery"))
        self.assertFalse((self.demo.root / "A").exists())

    def test_journal_digest_change_fails_even_with_unchanged_sources(self):
        with self.assertRaisesRegex(ValueError, "rolled back"):
            self.between_checks("applying", lambda j: j.update(review_sha256="0" * 64))
        self.assertFalse((self.demo.root / "B").exists())

    def test_live_input_drift_aborts_despite_matching_receipts(self):
        with self.assertRaisesRegex(ValueError, "rolled back"):
            self.between_checks("applying", lambda _: (self.demo.root / "spec").write_bytes(b"different"))
        self.assertFalse((self.demo.root / "C").exists())

    def test_crash_then_corrupt_current_review_requires_cold_validation(self):
        def crash(_):
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.between_checks("applying", crash)
        path = self.folder / "reviews-2.json"
        path.write_bytes(path.read_bytes()[:-8])
        with self.assertRaises(ValueError):
            self.demo.run_plan(resume=True)
        self.assertFalse((self.demo.root / "A").exists())

    def test_concurrent_replacement_invalidates_before_third_check(self):
        ready = Event()
        def edit():
            self.assertTrue(ready.wait(10))
            self.replace("reviews-2.json", "fixture C/1", "changed C/1")
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(edit)
            def intervene(_):
                ready.set()
                future.result(timeout=10)
            with self.assertRaises(ValueError):
                self.between_checks("committed", intervene)

    def test_old_whitespace_bom_revalidates_without_losing_proof(self):
        def legacy(_):
            path = self.folder / "progress.json"
            path.write_bytes(json.dumps(dev.load(path), indent=2).replace("\n", "\r\n").encode("utf-8-sig"))
        with patch.object(dev, "review_digest", wraps=dev.review_digest) as hashes:
            self.between_checks("applying", legacy)
        self.assertEqual(hashes.call_count, 3)
        self.assertEqual(self.demo.seen, list("ABCC"))

    def test_host_grant_change_is_not_a_receipt_hit(self):
        self.demo.rpc.permissions = {"A": {"policy": "limited"}}
        with self.assertRaisesRegex(ValueError, "rolled back"):
            self.between_checks("applying", lambda _: self.replace("progress.json", "limited", "changed"))
        self.assertFalse((self.demo.root / "A").exists())

    def test_review_protocol_substitution_aborts_before_reconnecting(self):
        from develop_checkpoint import _digest
        self.demo.pause = True
        with self.assertRaises(KeyboardInterrupt):
            self.demo.run_plan()
        path = self.folder / "dispatch.json"
        old = dev.load(path)
        old["data"]["context"]["prompt_version"] = 7
        old["sha256"] = _digest(old["data"])
        dev.write_json(path, old)
        with self.assertRaisesRegex(ValueError, "version"):
            self.demo.run_plan(resume=True)
        self.demo.rpc.resume_root.assert_not_called()

    def test_candidate_bytes_are_rechecked_on_every_transition(self):
        def substitute(journal):
            journal["changes"][0]["after"] = dev.encode(b"modified after approval")
        with self.assertRaisesRegex(ValueError, "rolled back"):
            self.between_checks("applying", substitute)
        self.assertFalse((self.demo.root / "A").exists())

    def test_other_batch_cannot_inherit_an_approval_for_identical_outputs(self):
        self.demo.run_plan()
        other = fixture.Gallery()
        other.setUp()
        self.addCleanup(other.doCleanups)
        other.rpc.permissions = {"A": {"policy": "new grant"}}
        other.run_plan()
        self.assertEqual(dev.load(self.journal)["candidate_sha256"],
                         dev.load(other.folder / "transaction.json")["candidate_sha256"])
        (other.folder / "progress.json").write_bytes((self.folder / "progress.json").read_bytes())
        with self.assertRaises(ValueError):
            other.run_plan(resume=True)

    def test_atomic_failure_preserves_previous_progress(self):
        path = self.folder / "progress.json"
        dev.write_json(path, {"evidence": "上一轮"})
        original = path.read_bytes()
        for method in ("fsync", "replace"):
            with patch.object(os, method, side_effect=OSError(method)), self.assertRaises(OSError):
                dev.write_json(path, {"evidence": "新内容"})
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(list(self.folder.iterdir()), [path])
