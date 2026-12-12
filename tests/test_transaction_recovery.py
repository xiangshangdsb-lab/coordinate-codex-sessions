"""Both drivers must keep every backup until all committed paths check out."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import develop
import dsh_work


class ColdResume(unittest.TestCase):
    def test_failed_second_install_does_not_undo_an_external_deletion(self):
        for driver in (develop, dsh_work):
            with self.subTest(driver=driver.__name__), tempfile.TemporaryDirectory() as tmp:
                root, run = Path(tmp) / "project", Path(tmp) / "run"
                root.mkdir()
                run.mkdir()
                first = root / "first.txt"
                first.write_bytes(b"original")
                journal = {"phase": "reviewed", "attempted": 0, "workspace": str(root),
                           "baseline": {"first.txt": driver.sha(b"original"), "last.txt": None},
                           "changes": [{"path": name, "nonce": uuid4().hex, "before": driver.encode(before),
                                        "after": driver.encode(b"approved")}
                                       for name, before in (("first.txt", b"original"), ("last.txt", None))]}
                install = driver.install_one

                def fail_after_deletion(workspace, name, *args):
                    if name == "last.txt":
                        self.assertEqual(first.read_bytes(), b"approved")
                        first.unlink()
                        raise OSError("second install interrupted")
                    install(workspace, name, *args)

                with patch.object(driver, "install_one", side_effect=fail_after_deletion), self.assertRaises(ValueError):
                    driver.settle(root, run, journal)
                self.assertFalse(first.exists(), "rollback recreated the path deleted by an editor")
                self.assertFalse((root / "last.txt").exists())
                backup, = root.glob("*.original")
                self.assertEqual(backup.read_bytes(), b"original")
                with self.assertRaises(ValueError):
                    driver.settle(root, run, driver.load(run / "transaction.json"))
                self.assertFalse(first.exists())
                self.assertTrue(backup.is_file())

    def test_later_conflict_preserves_first_backup_in_both_editions(self):
        self.check_conflict("project")

    def test_later_edit_to_detached_original_preserves_all_backups(self):
        self.check_conflict("backup")

    def check_conflict(self, conflict):
        for driver in (develop, dsh_work):
            with self.subTest(driver=driver.__name__), tempfile.TemporaryDirectory() as tmp:
                project = Path(tmp) / "project"
                project.mkdir()
                record = Path(tmp) / "receipt"
                record.mkdir()
                names = ["first.txt", "last.txt"]
                for name in names:
                    (project / name).write_bytes(b"original")
                journal = {"phase": "reviewed", "attempted": 0, "workspace": str(project),
                           "baseline": {name: driver.sha(b"original") for name in names},
                           "changes": [{"path": name, "nonce": uuid4().hex,
                                        "before": driver.encode(b"original"), "after": driver.encode(b"approved")}
                                       for name in names]}
                save = driver.write_json

                def stop_after_commit(path, value):
                    save(path, value)
                    if value["phase"] == "committed":
                        raise KeyboardInterrupt

                with patch.object(driver, "write_json", side_effect=stop_after_commit), self.assertRaises(KeyboardInterrupt):
                    driver.settle(project, record, journal)
                backups = set(project.glob("*.original"))
                self.assertEqual(len(backups), 2)
                target = project / "last.txt"
                if conflict == "backup":
                    # A file open in an editor can still refer to the detached original.
                    token = journal["changes"][-1]["nonce"]
                    target, = project.glob(f"*{token}.original")
                target.write_bytes(b"new local work")
                with self.assertRaisesRegex(ValueError, "last.txt|backup"):
                    driver.settle(project, record, driver.load(record / "transaction.json"))
                self.assertEqual(target.read_bytes(), b"new local work")
                self.assertEqual(set(project.glob("*.original")), backups)
