"""Regression checks for non-destructive installation into an existing DSH profile."""

import tempfile
import hashlib
import json
import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from unittest.mock import patch
from install_dsh import codex_executable, install as install_skill, merge_profile
import install_files
import install_dsh


def install(directory, **kwargs):
    # Installation tests do not launch the CLI; use a real cross-platform executable.
    return install_skill(directory, codex=Path(sys.executable), **kwargs)


class DshInstallTests(unittest.TestCase):
    def test_missing_shared_runtime_is_detected_before_writing_profile(self):
        for module in ("file_transaction.py", "review_context.py"):
            with self.subTest(module=module), tempfile.TemporaryDirectory() as directory:
                original = Path.glob

                def filtered(path, pattern):
                    return (f for f in original(path, pattern) if f != install_dsh.ROOT / "scripts" / module)

                home = Path(directory) / "dsh"
                with patch.object(Path, "glob", filtered), self.assertRaisesRegex(ValueError, module):
                    install(home)
                self.assertFalse((home / "profiles").exists())
                self.assertFalse((home / "skills").exists())

    def test_codex_resolved_and_pinned_without_desktop_path(self):
        with tempfile.TemporaryDirectory() as directory:
            result = install(directory)
            expected = str(Path(sys.executable).resolve())
            self.assertEqual(result["codex"], expected)
            self.assertIn("codex: " + json.dumps(expected, ensure_ascii=False),
                          Path(result["native_overlay"]).read_text(encoding="utf-8"))
            with self.assertRaisesRegex(ValueError, "--codex"):
                install_skill(Path(directory) / "missing", codex=Path(directory) / "not-installed")
        with patch("install_dsh.os.get_exec_path", return_value=[".", ""]):
            with self.assertRaisesRegex(ValueError, "--codex"):
                codex_executable()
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

    def test_desktop_profile_editor_wins_at_replacement(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory).resolve()
            profile = home / "profiles/desktop/cordis.patch.yml"
            profile.parent.mkdir(parents=True)
            profile.write_bytes(b"# previous note\n")
            latest = b"# concurrent editor note\n"
            move = install_files.move

            def write_then_move(source, destination, src, dst):
                if source == profile:
                    profile.write_bytes(latest)
                return move(source, destination, src, dst)

            with patch.object(install_files, "move", side_effect=write_then_move):
                with self.assertRaisesRegex(ValueError, "changed during installation"):
                    install(home)
            self.assertEqual(profile.read_bytes(), latest)
            self.assertFalse((home / "skills/coordinate-codex-sessions/.dsh-install.json").exists())
            install(home)
            self.assertTrue(profile.read_bytes().startswith(latest))

    def test_v2_profile_gains_routing_once_without_resetting_other_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            profile = home / "profiles/desktop/cordis.patch.yml"
            profile.parent.mkdir(parents=True)
            prior = b"- insert:\n    - id: tool-coordinate-codex-sessions\n      name: /old/index.cjs\n"
            profile.write_bytes(merge_profile(b"# existing settings\n", prior.decode()))
            config = Path(install(home)["native_overlay"]).read_bytes()
            updated = profile.read_bytes()
            self.assertEqual(updated.count(b"- id: coordinate-codex-project-routing"), 1)
            self.assertTrue(updated.startswith(b"# existing settings\n"))
            self.assertIn(config, updated)
            for stem in ("index", "project-routing", "edit-routing"):
                source = (Path(install(home)["skill"]) / "integrations" / "dsh" / (stem + ".cjs"))
                version = hashlib.sha256(source.read_bytes()).hexdigest()[:16]
                alias = source.with_name(f"{stem}.{version}.cjs")
                self.assertIn(alias.name.encode(), config)
                self.assertEqual(alias.read_bytes(), source.read_bytes())
            self.assertNotIn(b"/old/index.cjs", updated)
            self.assertEqual(Path(install(home)["desktop_profile"]), profile.resolve())
            self.assertEqual(profile.read_bytes(), updated)

    def test_empty_profiles_and_edit_conflicts(self):
        for initial in (b"", b"[]\n", b"---\n# managed elsewhere\n[]\n...\n"):
            installed = merge_profile(initial, "- insert: []\n")
            self.assertEqual(installed, merge_profile(installed, "- insert: []\n"))
        for invalid in (b"root: {}\n", b"[]\n# BEGIN coordinate-codex-sessions native tool\n"):
            with self.assertRaises(ValueError):
                merge_profile(invalid, "- insert: []\n")

    def test_external_routing_ids_are_preserved_on_both_fresh_install_and_upgrade(self):
        managed = merge_profile(b"", "- insert: []\n")
        for prefix in (b"", managed):
            for name in ("tool-coordinate-codex-sessions", "coordinate-codex-project-routing",
                         "coordinate-codex-edit-routing"):
                external = f'- insert:\n    - id: "{name}"  # local plugin\n      name: custom\n'.encode()
                with self.assertRaisesRegex(ValueError, "outside the managed block"):
                    merge_profile(prefix + external, "- insert: []\n")


if __name__ == "__main__":
    unittest.main()
