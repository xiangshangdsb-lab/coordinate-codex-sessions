"""Public Codex edition installation and global guidance regression checks."""
import codecs
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import install_codex as installer
import install_files


class CodexInstallerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.home, self.source = root / "user", root / "release"
        self.home.mkdir()
        for rel in installer.FILES:
            entry = self.source / rel
            entry.parent.mkdir(parents=True, exist_ok=True)
            entry.write_text("release " + rel, encoding="utf-8")
        (self.source / "unrelated.txt").write_bytes(b"should not be installed")
        self.skill = self.home / "skills" / installer.NAME
        self.guide = self.home / "AGENTS.md"

    def run_install(self, **kwargs):
        return installer.install(self.home, self.source, **kwargs)

    def test_install_update_and_remove_with_exact_guidance_round_trip(self):
        content = codecs.BOM_UTF8 + "# 用户指引\r\n保留空白  ".encode()
        self.guide.write_bytes(content)
        self.run_install()
        first = self.guide.read_bytes()
        self.assertTrue(first.startswith(content))
        self.assertNotIn(b"\n", first.replace(b"\r\n", b""))
        self.assertFalse((self.skill / "unrelated.txt").exists())
        self.run_install()
        self.assertEqual(first, self.guide.read_bytes())
        (self.source / "scripts/develop.py").write_bytes(b"new driver")
        self.run_install()
        self.assertEqual((self.skill / "scripts/develop.py").read_bytes(), b"new driver")
        self.run_install(remove_routing=True)
        self.run_install(remove_routing=True)
        self.assertEqual(self.guide.read_bytes(), content)
        self.assertTrue((self.skill / "scripts/develop.py").is_file())

    def test_active_global_override_and_empty_override(self):
        self.guide.write_bytes(b"original")
        override = self.home / "AGENTS.override.md"
        override.write_bytes(b"\r\n")
        self.run_install()
        self.assertIn(installer.BEGIN.encode(), self.guide.read_bytes())
        override.write_bytes(b"new preferences\n")
        result = self.run_install()
        self.assertEqual(result["guidance"], str(override))
        self.assertEqual(self.guide.read_bytes(), b"original")
        self.assertIn(installer.BEGIN.encode(), override.read_bytes())
        self.run_install(remove_routing=True)
        self.assertEqual(override.read_bytes(), b"new preferences\n")

    def test_local_edits_and_malformed_guide_refused_before_writes(self):
        self.guide.write_text(installer.BEGIN + "\nunfinished", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "markers"):
            self.run_install()
        self.assertFalse(self.skill.exists())
        self.guide.write_bytes(b"notes")
        self.run_install()
        (self.skill / "scripts/develop.py").write_bytes(b"local change")
        (self.source / "SKILL.md").write_bytes(b"updated skill")
        with self.assertRaisesRegex(ValueError, "Local edits"):
            self.run_install()
        self.assertEqual((self.skill / "SKILL.md").read_bytes(), b"release SKILL.md")
        (self.skill / "scripts/develop.py").write_bytes(b"release scripts/develop.py")
        custom = self.guide.read_bytes().replace(installer.END.encode(), b"my addition\n" + installer.END.encode())
        self.guide.write_bytes(custom)
        with self.assertRaisesRegex(ValueError, "local edits"):
            self.run_install()
        self.assertEqual(self.guide.read_bytes(), custom)

    def test_installer_run_inside_installed_bundle(self):
        self.run_install()
        previous = self.guide.read_bytes()
        self.assertEqual(installer.install(self.home, self.skill)["skill"], str(self.skill))
        self.assertEqual(self.guide.read_bytes(), previous)

    def test_upgrade_known_unmanaged_release_without_overwriting_other_files(self):
        self.skill.mkdir(parents=True)
        (self.skill / "SKILL.md").write_bytes(b"previous public version")
        (self.skill / "local-notes.md").write_bytes(b"private")
        with patch.dict(installer.LEGACY, {"SKILL.md": installer.digest(b"previous public version")}):
            self.run_install()
        self.assertEqual((self.skill / "SKILL.md").read_bytes(), b"release SKILL.md")
        self.assertEqual((self.skill / "local-notes.md").read_bytes(), b"private")

    def test_failure_writing_guide_restores_previous_runtime(self):
        self.guide.write_bytes(b"existing guide")
        link = install_files.link

        def fail_at_guide(source, destination, src, dst):
            if destination == self.guide and source.name == "new":
                raise OSError("unwritable guide")
            return link(source, destination, src, dst)

        with patch.object(install_files, "link", side_effect=fail_at_guide):
            with self.assertRaisesRegex(OSError, "unwritable"):
                self.run_install()
        self.assertEqual(self.guide.read_bytes(), b"existing guide")
        self.assertFalse((self.skill / "scripts/develop.py").exists())

    def test_editor_update_at_replacement_is_preserved(self):
        self.guide.write_bytes(b"original\n")
        latest = b"concurrent editor history\n"
        move = install_files.move

        def write_then_move(source, destination, src, dst):
            if source == self.guide:
                self.guide.write_bytes(latest)
            return move(source, destination, src, dst)

        with patch.object(install_files, "move", side_effect=write_then_move):
            with self.assertRaisesRegex(ValueError, "changed during installation"):
                self.run_install()
        self.assertEqual(self.guide.read_bytes(), latest)
        self.assertFalse((self.skill / "SKILL.md").exists())

    def test_interrupt_inside_link_after_publish_restores_original_unless_deleted(self):
        self.run_install()
        target = self.skill / "SKILL.md"
        old = target.read_bytes()
        (self.source / "SKILL.md").write_bytes(b"replacement")
        link = install_files.link

        def cut(source, dest, src, dst):
            link(source, dest, src, dst)
            if dest == target and source.name == "new":
                if deleted:
                    target.unlink()
                raise KeyboardInterrupt

        with patch.object(install_files, "link", side_effect=cut):
            deleted = False
            with self.assertRaises(KeyboardInterrupt):
                self.run_install()
            self.assertEqual(target.read_bytes(), old)
            deleted = True
            with self.assertRaises(ValueError):
                self.run_install()
        self.assertFalse(target.exists())
        backup, = self.skill.glob(".coordinate-install-*/original")
        self.assertEqual(backup.read_bytes(), old)

    def test_unknown_install_link_outcome_cannot_overwrite_an_external_deletion(self):
        import errno

        self.run_install()
        target = self.skill / "SKILL.md"
        old = target.read_bytes()
        (self.source / "SKILL.md").write_bytes(b"replacement")
        link = install_files.link

        def uncertain(source, destination, src, dst):
            link(source, destination, src, dst)
            if destination == target and source.name == "new":
                target.unlink()
                raise OSError(errno.EIO, "outcome unknown after link")

        with patch.object(install_files, "link", side_effect=uncertain):
            with self.assertRaises((OSError, ValueError)):
                self.run_install()
        self.assertFalse(target.exists())
        backup, = self.skill.glob(".coordinate-install-*/original")
        self.assertEqual(backup.read_bytes(), old)

    def test_upgrade_rollback_retains_editor_deletion_and_detached_original(self):
        self.run_install()
        target = self.skill / "SKILL.md"
        old = target.read_bytes()
        (self.source / "SKILL.md").write_bytes(b"next version")
        real = install_files.Change.publish

        def remove_then_fail(change):
            if change.path == target:
                real(change)
                target.unlink()
                raise OSError("simulated installation error")
            real(change)

        with patch.object(install_files.Change, "publish", remove_then_fail):
            with self.assertRaises((OSError, ValueError)):
                self.run_install()
        self.assertFalse(target.exists(), "installation rollback undid the editor deletion")
        backup, = self.skill.glob(".coordinate-install-*/original")
        self.assertEqual(backup.read_bytes(), old)
        with self.assertRaisesRegex(ValueError, "operations.jsonl"):
            self.run_install()

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux lease fallback")
    def test_unavailable_leases_preserve_normal_publication_and_preimages(self):
        import errno
        import fcntl

        project = self.home / "work"
        project.mkdir()
        original = project / "report"
        original.write_bytes(b"before")
        import develop
        from uuid import uuid4

        run = self.home / "receipt"
        run.mkdir()
        before, binding = develop.files.snapshot(project, original.name)
        change = dict(path=original.name, nonce=uuid4().hex,
                      before=develop.encode(before), after=develop.encode(b"after"))
        journal = dict(phase="reviewed", attempted=0, workspace=str(project), changes=[change],
                       baseline={original.name: develop.sha(before)}, bindings={original.name: binding})
        fcntl_call = fcntl.fcntl

        def without_leases(fd, operation, *args):
            if operation == fcntl.F_SETLEASE:
                raise OSError(errno.ENOTSUP, "leases unsupported on test mount")
            return fcntl_call(fd, operation, *args)

        with patch.object(fcntl, "fcntl", without_leases):
            self.run_install()
            (self.source / "SKILL.md").write_bytes(b"updated")
            self.run_install()
            self.assertEqual((self.skill / "SKILL.md").read_bytes(), b"updated")
            self.assertTrue(any(p.read_bytes() == b"release SKILL.md"
                                for p in self.home.glob("*/.coordinate-install-*.original")))
            develop.settle(project, run, journal)
            develop.settle(project, run, develop.load(run / "transaction.json"))
        self.assertEqual(original.read_bytes(), b"after")
        self.assertEqual(original.stat().st_nlink, 1)
        self.assertTrue(any(p.read_bytes() == b"before" for p in run.glob("*.original")))

    def test_editor_write_to_detached_rollback_original_remains_recoverable(self):
        import os
        import peer_files

        self.run_install()
        target = self.skill / "SKILL.md"
        (self.source / "SKILL.md").write_bytes(b"replacement")
        if os.name == "nt":
            import msvcrt
            handle = peer_files._windows_handle(target, 0x40000000, share=7)
            writer = os.fdopen(msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY), "wb", buffering=0)
        else:
            writer = target.open("r+b", buffering=0)
        old = target.stat()
        move = install_files.move
        link = install_files.link

        def abort(src, dst, parent, private):
            move(src, dst, parent, private)
            if src == target:
                raise OSError("interrupted after moving preimage")

        def replace_after_restore(src, dst, private, parent):
            link(src, dst, private, parent)
            if dst == target and src.name == "original":
                other = self.home / "editor"
                other.write_bytes(b"replacement by editor")
                other.replace(target)

        with writer, patch.object(install_files, "move", abort), patch.object(install_files, "link", replace_after_restore):
            with self.assertRaises((OSError, ValueError)):
                self.run_install()
            writer.write(b"late save by original editor")
            os.fsync(writer.fileno())
        names = [p for p in (target, *self.skill.glob(".coordinate-install-*/original"))
                 if p.exists() and os.path.samestat(old, p.stat())]
        self.assertTrue(names, "rollback removed the only name of an open document")
        self.assertEqual(names[0].read_bytes(), b"late save by original editor")
        if not target.exists() or target not in names:
            self.assertTrue(list(self.home.glob("*/operations.jsonl")))

    def test_post_commit_atomic_save_during_backup_removal_preserves_editor_and_original(self):
        from peer_files import WorkspaceDirectory

        self.run_install()
        target = self.skill / "SKILL.md"
        old = target.read_bytes()
        (self.source / "SKILL.md").write_bytes(b"replacement")
        remove = WorkspaceDirectory.remove
        replacement = self.home / "editor.save"
        replacement.write_bytes(b"late editor save")
        attempted = []

        def save(directory, name, identity):
            if name in ("original", "new") and directory.path.parent == self.skill and not attempted and (
                    name == "original" or (directory.path.parent / target.name).samefile(directory.path / "new")):
                attempted.append(name)
                try:
                    replacement.replace(target)
                except PermissionError:  # A host may prevent replacement while the commit is pinned.
                    pass
            remove(directory, name, identity)

        diagnostic = None
        with patch.object(WorkspaceDirectory, "remove", save):
            try:
                self.run_install()
            except ValueError as exc:
                diagnostic = exc
        self.assertTrue(attempted)
        if replacement.exists():
            self.assertEqual(target.read_bytes(), b"replacement")
            return
        self.assertEqual(target.read_bytes(), b"late editor save")
        backups = [*self.skill.glob(".coordinate-install-*/original"), *self.home.glob("*/.coordinate-install-*.original")]
        self.assertTrue(any(p.read_bytes() == old for p in backups))
        self.assertIsNotNone(diagnostic)
        self.assertTrue(list(self.home.glob("*/operations.jsonl")))

    def test_post_commit_change_keeps_backup_and_reports_incomplete_cleanup(self):
        self.run_install()
        target = self.skill / "SKILL.md"
        old = target.read_bytes()
        (self.source / "SKILL.md").write_bytes(b"next version")
        record = install_files.record

        def concurrent_edit(log, **event):
            record(log, **event)
            if event.get("status") == "committed":
                target.write_bytes(b"local work")

        with patch.object(install_files, "record", side_effect=concurrent_edit):
            with self.assertRaisesRegex(ValueError, "committed"):
                self.run_install()
        self.assertEqual(target.read_bytes(), b"local work")
        backup, = self.skill.glob(".coordinate-install-*/original")
        self.assertEqual(backup.read_bytes(), old)

    def test_killed_upgrade_leaves_a_clear_recovery_diagnostic(self):
        self.run_install()
        target = self.skill / "SKILL.md"
        previous = target.read_bytes()
        (self.source / "SKILL.md").write_bytes(b"next release")
        code = """
from pathlib import Path
import os, sys
import install_codex
import install_files
home, source, target = map(Path, sys.argv[1:])
move = install_files.move

def move_then_exit(source, destination, src, dst):
    result = move(source, destination, src, dst)
    if source == target:
        os._exit(91)
    return result

install_files.move = move_then_exit
install_codex.install(home, source)
"""
        outcome = subprocess.run([sys.executable, "-X", "utf8", "-c", code, str(self.home), str(self.source),
                                  str(target)], cwd=Path(installer.__file__).parent, check=False, timeout=20)
        self.assertEqual(outcome.returncode, 91)
        with self.assertRaisesRegex(ValueError, "Installation (may be active|is interrupted)") as error:
            self.run_install()
        operations = list(self.home.glob("*/operations.jsonl"))
        self.assertEqual(len(operations), 1)
        self.assertIn(str(operations[0]), str(error.exception))
        entries = [json.loads(line) for line in operations[0].read_text(encoding="utf-8").splitlines()]
        operation, = [entry for entry in entries if entry.get("path") == str(target)]
        self.assertFalse(target.exists())
        self.assertEqual(Path(operation["backup"]).read_bytes(), previous)
        self.assertEqual(Path(operation["stage"]).read_bytes(), b"next release")


if __name__ == "__main__":
    unittest.main()
