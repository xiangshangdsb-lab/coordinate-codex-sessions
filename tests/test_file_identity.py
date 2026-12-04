import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import develop_files
import dsh_work_files
import peer_files


class FileIdentity(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = self.base / "workspace"
        self.root.mkdir()

    def test_workspace_reader_rejects_same_path_replacement(self):
        (self.root / "data.txt").write_text("assigned", encoding="utf-8")
        workspace = peer_files.bind_workspace(self.root)
        self.assertEqual("assigned", json.loads(peer_files.handle(
            "workspace_read", {"path": "data.txt"}, workspace))["text"])
        self.root.rename(self.base / "original")
        self.root.mkdir()
        (self.root / "data.txt").write_text("unrelated", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "identity|changed"):
            peer_files.handle("workspace_read", {"path": "data.txt"}, workspace)

    def test_workspace_reader_rejects_outside_hardlink(self):
        outside = self.base / "unassigned.txt"
        outside.write_text("unrelated", encoding="utf-8")
        os.link(outside, self.root / "data.txt")
        with self.assertRaisesRegex(ValueError, "link"):
            peer_files.handle("workspace_read", {"path": "data.txt"}, self.root)

    def test_unowned_stage_is_preserved_even_with_candidate_bytes(self):
        for fs, prefix in ((develop_files, ".codex-wave-"), (dsh_work_files, ".dsh-")):
            with self.subTest(module=fs.__name__):
                nonce = uuid4().hex
                src = self.root / f"{nonce}.txt"
                src.write_bytes(b"baseline")
                stage = self.root / (prefix + nonce + ".stage")
                stage.write_bytes(b"approved")
                with self.assertRaisesRegex(ValueError, "stage"):
                    fs.install_one(self.root, src.name, b"baseline", b"approved", nonce)
                self.assertEqual(b"baseline", src.read_bytes())
                self.assertEqual(b"approved", stage.read_bytes())

    def test_cold_transaction_rejects_replaced_parent_with_identical_bytes(self):
        for fs in (develop_files, dsh_work_files):
            with self.subTest(module=fs.__name__):
                root = self.root / fs.__name__
                folder = root / "docs"
                folder.mkdir(parents=True)
                path = folder / "report.txt"
                path.write_bytes(b"baseline")
                rel = "docs/report.txt"
                before, binding = fs.snapshot(root, rel)
                journal = json.loads(json.dumps({"bindings": {rel: binding}}))
                folder.rename(root / "original-docs")
                folder.mkdir()
                path.write_bytes(before)
                with fs.transaction_scope(root, journal, lambda: None):
                    with self.assertRaisesRegex(ValueError, "identity changed"):
                        fs.install_one(root, rel, before, b"approved", uuid4().hex)
                self.assertEqual(before, path.read_bytes())

    def test_replacement_during_detach_keeps_both_original_and_concurrent_file(self):
        for fs in (develop_files, dsh_work_files):
            with self.subTest(module=fs.__name__):
                root = self.root / fs.__name__
                root.mkdir()
                path = root / "report.txt"
                path.write_bytes(b"baseline")
                before, binding = fs.snapshot(root, path.name)
                journal = {"bindings": {path.name: binding}}
                rename = peer_files.WorkspaceDirectory.rename

                def swap(directory, src, dest, expected):
                    path.rename(root / "original.txt")
                    path.write_bytes(before)
                    rename(directory, src, dest, expected)

                with fs.transaction_scope(root, journal, lambda: None), \
                        patch.object(peer_files.WorkspaceDirectory, "rename", swap):
                    with self.assertRaisesRegex(ValueError, "identity changed"):
                        fs.install_one(root, path.name, before, b"approved", uuid4().hex)
                self.assertEqual(before, path.read_bytes())
                self.assertEqual(before, (root / "original.txt").read_bytes())
                self.assertCountEqual(root.iterdir(), [path, root / "original.txt"])

    def test_cold_commit_retains_replaced_file_even_with_identical_candidate_bytes(self):
        for fs, prefix in ((develop_files, ".codex-wave-"), (dsh_work_files, ".dsh-")):
            with self.subTest(module=fs.__name__):
                root = self.root / fs.__name__
                root.mkdir()
                path = root / "report.txt"
                path.write_bytes(b"baseline")
                before, binding = fs.snapshot(root, path.name)
                nonce = uuid4().hex
                change = {"path": path.name, "before": fs.encode(before), "after": fs.encode(b"approved"),
                          "nonce": nonce}
                journal = {"bindings": {path.name: binding}}
                with fs.transaction_scope(root, journal, lambda: None):
                    fs.install_one(root, path.name, before, b"approved", nonce)
                self.assertEqual(b"approved", path.read_bytes())
                path.rename(root / "displaced.txt")
                path.write_bytes(b"approved")
                with fs.transaction_scope(root, json.loads(json.dumps(journal)), lambda: None):
                    with self.assertRaises(ValueError):
                        fs.cleanup_one(root, change)
                self.assertEqual(b"approved", path.read_bytes())
                self.assertTrue((root / (prefix + nonce + ".stage")).exists())
                self.assertEqual(before, (root / (prefix + nonce + ".original")).read_bytes())

    def test_rollback_cold_restores_original_and_removes_only_owned_partial_stage(self):
        class InterruptedStage:
            def __init__(self, stream):
                self.stream = stream

            def __enter__(self):
                self.stream.__enter__()
                return self

            def __exit__(self, *args):
                return self.stream.__exit__(*args)

            def fileno(self):
                return self.stream.fileno()

            def write(self, data):
                self.stream.write(data[:3])
                raise KeyboardInterrupt

        create = peer_files.WorkspaceDirectory.create
        for fs, prefix in ((develop_files, ".codex-wave-"), (dsh_work_files, ".dsh-")):
            with self.subTest(module=fs.__name__):
                root = self.root / fs.__name__
                root.mkdir()
                path = root / "report.txt"
                path.write_bytes(b"baseline")
                before, binding = fs.snapshot(root, path.name)
                nonce = uuid4().hex
                change = {"path": path.name, "before": fs.encode(before), "after": fs.encode(b"approved"),
                          "nonce": nonce}
                journal = {"bindings": {path.name: binding}}
                persisted = root / "journal.json"
                with fs.transaction_scope(root, journal, lambda: persisted.write_text(json.dumps(journal))), \
                        patch.object(peer_files.WorkspaceDirectory, "create",
                                     lambda s, name: InterruptedStage(create(s, name))), \
                        self.assertRaises(KeyboardInterrupt):
                    fs.install_one(root, path.name, before, b"approved", nonce)
                stage = root / (prefix + nonce + ".stage")
                self.assertFalse(path.exists())
                self.assertEqual(b"app", stage.read_bytes())
                with fs.transaction_scope(root, json.loads(persisted.read_text()), lambda: None):
                    fs.rollback_one(root, change)
                    fs.rollback_one(root, change)
                self.assertEqual(before, path.read_bytes())
                self.assertFalse(stage.exists())

    def test_cold_commit_retains_shared_created_directory_identity(self):
        for fs in (develop_files, dsh_work_files):
            with self.subTest(module=fs.__name__):
                root = self.root / fs.__name__
                root.mkdir()
                paths = ["new/docs/a.txt", "new/docs/b.txt"]
                journal = {"bindings": {rel: fs.snapshot(root, rel)[1] for rel in paths}}
                changes = [{"path": rel, "before": None, "after": fs.encode(b"approved"),
                            "nonce": uuid4().hex} for rel in paths]
                # Keep the directory ownership between the two cold calls.
                for change in changes:
                    with fs.transaction_scope(root, journal, lambda: None):
                        fs.install_one(root, change["path"], None, b"approved", change["nonce"])
                    journal = json.loads(json.dumps(journal))
                with fs.transaction_scope(root, journal, lambda: None):
                    for change in changes:
                        fs.cleanup_one(root, change)
                        fs.cleanup_one(root, change)
                for rel in paths:
                    self.assertEqual(b"approved", (root / rel).read_bytes())
                self.assertCountEqual((root / "new/docs").iterdir(), [root / rel for rel in paths])

    def test_rollback_with_missing_original_retains_candidate_and_diagnoses(self):
        for fs, prefix in ((develop_files, ".codex-wave-"), (dsh_work_files, ".dsh-")):
            with self.subTest(module=fs.__name__):
                root = self.root / fs.__name__
                root.mkdir()
                path = root / "report.txt"
                path.write_bytes(b"baseline")
                before, binding = fs.snapshot(root, path.name)
                nonce = uuid4().hex
                change = {"path": path.name, "before": fs.encode(before), "after": fs.encode(b"approved"),
                          "nonce": nonce}
                journal = {"bindings": {path.name: binding}}
                with fs.transaction_scope(root, journal, lambda: None):
                    fs.install_one(root, path.name, before, b"approved", nonce)
                (root / (prefix + nonce + ".original")).unlink()
                with fs.transaction_scope(root, json.loads(json.dumps(journal)), lambda: None):
                    with self.assertRaisesRegex(ValueError, "original|backup"):
                        fs.rollback_one(root, change)
                self.assertEqual(b"approved", path.read_bytes())
                self.assertEqual(b"approved", (root / (prefix + nonce + ".stage")).read_bytes())


if __name__ == "__main__":
    unittest.main()
