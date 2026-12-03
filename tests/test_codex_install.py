"""Public Codex edition installation and global guidance regression checks."""
import codecs
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import install_codex as installer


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
        real = installer.replace

        def fail_at_guide(path, data):
            if path == self.guide:
                raise OSError("unwritable guide")
            real(path, data)

        with patch.object(installer, "replace", side_effect=fail_at_guide):
            with self.assertRaisesRegex(OSError, "unwritable"):
                self.run_install()
        self.assertEqual(self.guide.read_bytes(), b"existing guide")
        self.assertFalse((self.skill / "scripts/develop.py").exists())


if __name__ == "__main__":
    unittest.main()
