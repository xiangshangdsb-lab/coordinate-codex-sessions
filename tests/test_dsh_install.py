"""Regression checks for non-destructive installation into an existing DSH profile."""

import tempfile
import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from install_dsh import install, merge_profile


class DshInstallTests(unittest.TestCase):
    def test_preserves_existing_profile_and_local_edits(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            profile = home / "profiles/desktop/cordis.patch.yml"
            profile.parent.mkdir(parents=True)
            prefix = b"\xef\xbb\xbf---\r\n# local settings\r\n- id: old\r\n  disabled: true\r\n"
            profile.write_bytes(prefix + b"...\r\n")
            first = install(home)
            data = profile.read_bytes()
            self.assertTrue(data.startswith(prefix))
            self.assertTrue(data.endswith(b"...\r\n"))
            self.assertEqual(first, install(home))
            self.assertEqual(data, profile.read_bytes())
            plugin = Path(first["skill"]) / "integrations/dsh/index.cjs"
            plugin.write_text("my changes", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Locally edited"):
                install(home)
            self.assertEqual(plugin.read_text(encoding="utf-8"), "my changes")
            self.assertEqual(data, profile.read_bytes())

    def test_headless_only_leaves_desktop_profile_untouched(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            result = install(home, headless_only=True)
            self.assertTrue(Path(result["native_overlay"]).is_file())
            self.assertFalse((home / "profiles/desktop/cordis.patch.yml").exists())

    def test_empty_profiles_and_edit_conflicts(self):
        for initial in (b"", b"[]\n", b"---\n# managed elsewhere\n[]\n...\n"):
            installed = merge_profile(initial, "- insert: []\n")
            self.assertEqual(installed, merge_profile(installed, "- insert: []\n"))
        for invalid in (b"root: {}\n", b"[]\n# BEGIN coordinate-codex-sessions native tool\n"):
            with self.assertRaises(ValueError):
                merge_profile(invalid, "- insert: []\n")


if __name__ == "__main__":
    unittest.main()
