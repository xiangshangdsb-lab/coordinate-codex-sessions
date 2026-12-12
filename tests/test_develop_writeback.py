"""Recover only verified in-flight files and preserve the source newline convention."""
import codecs
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import develop
import develop_files as files


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "project"
        self.run = Path(temp.name) / "run"
        self.root.mkdir()
        self.run.mkdir()
        self.first = self.root / "first.txt"
        self.second = self.root / "later.txt"

    def reviewed_journal(self, original):
        if original is not None:
            self.first.write_bytes(original)
        paths = [self.first.name, self.second.name]
        journal = {"phase": "reviewed", "attempted": 0, "workspace": str(self.root),
                   "baseline": {}, "bindings": {}, "changes": []}
        for rel in paths:
            before, binding = files.snapshot(self.root, rel)
            journal["baseline"][rel] = files.sha(before)
            journal["bindings"][rel] = binding
            journal["changes"].append({"path": rel, "before": files.encode(before),
                                       "after": files.encode(b"approved"), "nonce": uuid4().hex})
        return journal

    def interrupt_before_second(self, original=None):
        journal = self.reviewed_journal(original)

        def interrupt(root, rel, *args):
            if rel == self.second.name:
                raise KeyboardInterrupt
            files.install_one(root, rel, *args)

        with patch.object(develop, "install_one", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            develop.settle(self.root, self.run, journal)
        self.assertEqual(self.first.read_bytes(), b"approved")
        self.assertFalse(self.second.exists())
        return develop.load(self.run / "transaction.json")

    def interrupt_after_first_publish(self, original):
        self.second.write_bytes(b"later original")
        journal = self.reviewed_journal(original)
        install = develop.install_one

        def interrupt(*args):
            install(*args)
            raise KeyboardInterrupt

        with patch.object(develop, "install_one", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            develop.settle(self.root, self.run, journal)
        journal = develop.load(self.run / "transaction.json")
        self.assertEqual(journal["phase"], "applying")
        self.assertEqual(journal["attempted"], 1)
        self.assertEqual(journal.get("installed", 0), 0)
        stage = files.transaction_file(self.first, journal["changes"][0]["nonce"], ".stage")
        self.assertTrue(stage.samefile(self.first))
        self.assertEqual(self.first.read_bytes(), b"approved")
        self.assertEqual(self.second.read_bytes(), b"later original")
        return journal

    def check_deleted_publication(self, original):
        journal = self.interrupt_after_first_publish(original)
        backup = files.transaction_file(self.first, journal["changes"][0]["nonce"], ".original")
        if original is not None:
            backup_inode = backup.stat().st_ino
        later = files.snapshot(self.root, self.second.name)
        self.first.unlink()
        for _ in range(2):
            journal = develop.load(self.run / "transaction.json")
            with self.assertRaisesRegex(ValueError, r"first\.txt"):
                develop.settle(self.root, self.run, journal)
            phase = develop.load(self.run / "transaction.json")["phase"]
            self.assertNotIn(phase, ("committed", "rolled_back"))
            self.assertFalse(self.first.exists())
            self.assertEqual(files.snapshot(self.root, self.second.name), later)
            if original is not None:
                self.assertEqual(backup.stat().st_ino, backup_inode)
                self.assertEqual(backup.read_bytes(), original)

    def test_deleted_new_file_conflicts_before_install_count_is_saved(self):
        self.check_deleted_publication(None)

    def test_deleted_replacement_conflicts_before_install_count_is_saved(self):
        self.check_deleted_publication(b"original")

    def check_unchanged_publication(self, original):
        journal = self.interrupt_after_first_publish(original)
        develop.settle(self.root, self.run, journal)
        self.assertEqual(develop.load(self.run / "transaction.json")["phase"], "committed")
        self.assertEqual(self.first.read_bytes(), b"approved")
        self.assertEqual(self.second.read_bytes(), b"approved")
        self.assertCountEqual(self.root.iterdir(), [self.first, self.second])

    def test_unchanged_new_file_resumes_before_install_count_is_saved(self):
        self.check_unchanged_publication(None)

    def test_unchanged_replacement_resumes_before_install_count_is_saved(self):
        self.check_unchanged_publication(b"original")

    def test_resume_verifies_completed_files_and_only_installs_remaining_files(self):
        journal = self.interrupt_before_second(b"original")
        with patch.object(develop, "install_one", wraps=files.install_one) as install:
            develop.settle(self.root, self.run, journal)
        self.assertEqual([call.args[1] for call in install.call_args_list], [self.second.name])
        self.assertEqual(journal["phase"], "committed")
        self.assertEqual(self.first.read_bytes(), b"approved")
        self.assertEqual(self.second.read_bytes(), b"approved")
        self.assertCountEqual(self.root.iterdir(), [self.first, self.second])

    def test_interruption_during_final_verification_remembers_the_last_install(self):
        journal = self.interrupt_before_second()
        verify = files.verify_after

        def interrupt(root, change):
            if self.second.exists():
                raise KeyboardInterrupt
            verify(root, change)

        with patch.object(files, "verify_after", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            develop.settle(self.root, self.run, journal)
        self.second.unlink()
        recovered = develop.load(self.run / "transaction.json")
        with self.assertRaisesRegex(ValueError, "later.txt"):
            develop.settle(self.root, self.run, recovered)
        self.assertFalse(self.second.exists())
        self.assertEqual(self.first.read_bytes(), b"approved")

    def test_missing_original_before_commit_cannot_become_a_successful_wave(self):
        journal = self.interrupt_before_second(b"original")
        next(self.root.glob("*.original")).unlink()
        with self.assertRaisesRegex(ValueError, "backup"):
            develop.settle(self.root, self.run, journal)
        self.assertEqual(journal["phase"], "applying")
        self.assertFalse(self.second.exists())
        self.assertEqual(self.first.read_bytes(), b"approved")
        self.assertTrue(next(self.root.glob("*.stage")).samefile(self.first))

    def test_lost_stage_cannot_report_rollback_while_an_installed_file_remains(self):
        journal = self.interrupt_before_second()
        next(self.root.glob("*.stage")).unlink()
        # The second install failed and the process stopped before restoring
        # the first file. A retry must not claim that this file was removed.
        journal["phase"] = "rolling_back"
        with self.assertRaisesRegex(ValueError, "stage"):
            develop.settle(self.root, self.run, journal)
        self.assertEqual(journal["phase"], "rolling_back")
        self.assertEqual(self.first.read_bytes(), b"approved")
        self.assertFalse(self.second.exists())

    def test_cold_resume_does_not_recreate_an_installed_file_removed_by_an_editor(self):
        journal = self.interrupt_before_second()
        self.first.unlink()
        with self.assertRaisesRegex(ValueError, "first.txt"):
            develop.settle(self.root, self.run, journal)
        self.assertFalse(self.first.exists())
        self.assertFalse(self.second.exists())

    def test_deleted_replacement_keeps_the_original_detached_on_resume(self):
        journal = self.interrupt_before_second(b"original")
        self.first.unlink()
        with self.assertRaisesRegex(ValueError, "first.txt"):
            develop.settle(self.root, self.run, journal)
        self.assertFalse(self.first.exists())
        self.assertFalse(self.second.exists())
        self.assertEqual(next(self.root.glob("*.original")).read_bytes(), b"original")

    def test_resume_of_older_journal_verifies_completed_prefix(self):
        journal = self.interrupt_before_second()
        journal.pop("installed", None)
        self.first.unlink()
        with self.assertRaisesRegex(ValueError, "first.txt"):
            develop.settle(self.root, self.run, journal)
        self.assertFalse(self.first.exists())

    def test_missing_original_during_apply_keeps_the_candidate_and_blocks_commit(self):
        self.first.write_bytes(b"original")
        before, binding = files.snapshot(self.root, self.first.name)
        change = {"path": self.first.name, "nonce": uuid4().hex,
                  "before": files.encode(before), "after": files.encode(b"approved")}
        journal = {"phase": "reviewed", "attempted": 0, "workspace": str(self.root),
                   "bindings": {self.first.name: binding}, "baseline": {self.first.name: files.sha(before)},
                   "changes": [change]}

        def lose_backup(*args):
            files.install_one(*args)
            next(self.root.glob("*.original")).unlink()

        with patch.object(develop, "install_one", side_effect=lose_backup), self.assertRaisesRegex(ValueError, "backup"):
            develop.settle(self.root, self.run, journal)
        self.assertEqual(journal["phase"], "rolling_back")
        self.assertEqual(self.first.read_bytes(), b"approved")


class TextTests(unittest.TestCase):
    def test_crlf_proposal_matches_lf_source_and_preserves_bom_across_edits(self):
        original = codecs.BOM_UTF8 + b"one\ntwo\nthree\n"
        edits = [{"before": "one\r\n", "after": "first\r\nnext\r\n"},
                 {"before": "three", "after": "third\r\nlast"}]
        self.assertEqual(files.edited(original, edits), codecs.BOM_UTF8 + b"first\nnext\ntwo\nthird\nlast\n")

    def test_crlf_replacement_does_not_introduce_mixed_endings_in_lf_file(self):
        self.assertEqual(files.edited(b"a\nb\n", [{"before": "a", "after": "x\r\ny"}]), b"x\ny\nb\n")

    def test_newline_style_is_not_guessed_for_mixed_or_new_files(self):
        edits = [{"before": "old", "after": "new\r\nline"}]
        self.assertEqual(files.edited(b"old\r\nkeep\n", edits), b"new\r\nline\r\nkeep\n")
        self.assertEqual(files.edited(None, [{"before": "", "after": "x\r\ny\n"}]), b"x\r\ny\n")
