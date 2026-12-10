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
    def test_later_conflict_preserves_first_backup_in_both_editions(self):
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
                (project / "last.txt").write_bytes(b"new local work")
                with self.assertRaisesRegex(ValueError, "last.txt"):
                    driver.settle(project, record, driver.load(record / "transaction.json"))
                self.assertEqual((project / "last.txt").read_bytes(), b"new local work")
                self.assertEqual(set(project.glob("*.original")), backups)
