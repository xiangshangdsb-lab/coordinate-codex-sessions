"""Codex Team installation lifecycle through the public install entry point."""
import codecs
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import install_codex


class Installation(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.home = self.base / "home"
        self.home.mkdir()
        self.source = self.base / "release"
        for name in install_codex.FILES:
            file = self.source / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(("Original release " + name).encode())
        self.guide = self.home / "AGENTS.md"
        self.guide.write_bytes(b"# First")
        self.skill = Path(install_codex.install(self.home, self.source)["skill"])
        self.manifest = self.skill / ".codex-v1-install.json"

    def test_removing_last_user_preference_reactivates_primary_guidance(self):
        override = self.home / "AGENTS.override.md"
        override.write_bytes(b"# Local\r\n")
        install_codex.install(self.home, self.source)
        self.assertEqual(self.guide.read_bytes(), b"# First")
        override.write_bytes(override.read_bytes().replace(b"# Local\r\n", b""))
        result = install_codex.install(self.home, self.skill)
        self.assertEqual(result["guidance"], str(self.guide))
        self.assertFalse(override.read_bytes().strip())
        self.assertIn(install_codex.BEGIN.encode(), self.guide.read_bytes())
        install_codex.install(self.home, self.source, remove_routing=True)
        self.assertEqual(self.guide.read_bytes(), b"# First")

    def test_I01_self_install_must_not_reclassify_local_edits(self):
        prior = self.manifest.read_bytes()
        notes = self.skill / "references" / "workflow.md"
        edited = notes.read_bytes() + b"\nMy local workflow notes\n"
        notes.write_bytes(edited)
        with self.assertRaisesRegex(ValueError, "Local edits.*workflow.md"):
            install_codex.install(self.home, self.skill)
        self.assertEqual(self.manifest.read_bytes(), prior)
        with self.assertRaisesRegex(ValueError, "Local edits"):
            install_codex.install(self.home, self.source)
        self.assertEqual(notes.read_bytes(), edited)

    def test_missing_or_incomplete_manifest_cannot_be_rebuilt_from_installed_files(self):
        original = self.manifest.read_bytes()
        partial = json.loads(original)
        del partial["files"]["scripts/develop.py"]
        self.manifest.write_bytes(json.dumps(partial).encode())
        with self.assertRaisesRegex(ValueError, "baseline.*develop.py"):
            install_codex.install(self.home, self.skill)
        self.manifest.unlink()
        with self.assertRaisesRegex(ValueError, "baseline"):
            install_codex.install(self.home, self.skill)
        self.assertFalse(self.manifest.exists())
        # A separate release can still adopt a byte-identical unmodified copy.
        install_codex.install(self.home, self.source)
        self.assertEqual(self.manifest.read_bytes(), original)

    def test_in_place_reactivation_preserves_install_manifest(self):
        manifest = self.manifest.read_bytes()
        install_codex.install(self.home, self.skill, remove_routing=True)
        self.assertEqual(self.guide.read_bytes(), b"# First")
        install_codex.install(self.home, self.skill)
        self.assertIn(install_codex.BEGIN.encode(), self.guide.read_bytes())
        self.assertEqual(self.manifest.read_bytes(), manifest)

    def test_I02_remove_routing_keeps_headers_separate(self):
        for prefix, suffix, separator in (
            (b"# First", b"# Second\n", b"\n"),
            (b"# First\n", b"# Second\n", b""),
            (codecs.BOM_UTF8 + b"# First\r\ntext", b"# Second\r\n", b"\r\n"),
            (b"# First", b"# Second\r\n", b"\n"),
            (b"", b"# Second\n", b""),
        ):
            with self.subTest(prefix=prefix, suffix=suffix):
                self.guide.write_bytes(prefix)
                install_codex.install(self.home, self.source)
                with self.guide.open("ab") as stream:
                    stream.write(suffix)
                install_codex.install(self.home, self.source)
                install_codex.install(self.home, self.source, remove_routing=True)
                self.assertEqual(self.guide.read_bytes(), prefix + separator + suffix)


if __name__ == "__main__":
    unittest.main()
