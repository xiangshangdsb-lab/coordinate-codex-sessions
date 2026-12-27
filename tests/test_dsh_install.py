"""Regression checks for non-destructive installation into an existing DSH profile."""

import shutil
import subprocess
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
    def test_installed_peer_receipt_is_lazy_and_disabled_for_dsh(self):
        probe = """
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

root = Path.cwd()
sys.path.insert(0, str(root / "scripts"))
import dsh_work
from peer_rpc import PeerRPC

args = SimpleNamespace(resume=False, plan=None, timeout=10, codex=sys.executable)
with patch.object(dsh_work, "load", return_value={}), patch.object(
    dsh_work, "parse_plan", return_value={"goal": "probe", "profile": {}}
), patch.object(dsh_work, "freeze"), patch.object(dsh_work, "PeerRPC") as factory:
    factory.side_effect = StopIteration
    try:
        dsh_work.run(args, root, root, {})
    except StopIteration:
        pass
    factory.assert_called_once()
    options = factory.call_args.kwargs
    assert options["register_v1_roots"] is False
    assert PeerRPC(root, **options)._native_agents() is None
    assert "native_agents" not in sys.modules
    options["register_v1_roots"] = True
    receipt = PeerRPC(root, **options)._native_agents()
    assert receipt.path == root / "native-agents.json"
    assert Path(sys.modules["native_agents"].__file__).resolve() == root / "scripts/native_agents.py"
"""
        with tempfile.TemporaryDirectory() as directory:
            skill = Path(install(directory)["skill"])
            subprocess.run([sys.executable, "-I", "-S", "-B", "-X", "utf8", "-c", probe],
                           cwd=skill, check=True, timeout=30)

    def test_desktop_teardown_resolves_its_own_managed_helper(self):
        # Exercise the isolated installed entry. The empty batch never opens a window.
        probe = """
import os, sys
from pathlib import Path
root = Path(sys.argv[1])
sys.path.insert(0, str(root / 'scripts'))
import test_cleanup
helper = test_cleanup.SIDEBAR_SCRIPT
assert helper == root / 'scripts' / 'desktop_recents.ps1'
assert helper.is_file() and helper.resolve() == helper
if os.name == 'nt':
    import ctypes
    from unittest.mock import patch

    system = ctypes.create_unicode_buffer(32768)
    assert 0 < ctypes.windll.kernel32.GetSystemDirectoryW(system, len(system)) < len(system)
    powershell = Path(system.value) / 'WindowsPowerShell/v1.0/powershell.exe'
    sentinel = str(root / 'custom-modules')
    os.environ['PSModulePath'] = sentinel
    run = test_cleanup.subprocess.run
    launches = []

    def observe(command, **kwargs):
        env = kwargs.get('env')
        if env is None:
            env = os.environ
        paths = [value for key, value in env.items() if key.lower() == 'psmodulepath']
        launches.append((list(command), kwargs.get('timeout'), paths))
        return run(command, **kwargs)

    with patch.object(test_cleanup.subprocess, 'run', observe):
        assert test_cleanup._sidebar({}) == {'removed': [], 'remaining': []}
    assert os.environ['PSModulePath'] == sentinel
    (command, timeout, paths), = launches
    assert Path(command[0]) == powershell
    assert Path(command[command.index('-File') + 1]) == helper
    assert '-NoProfile' in command and '-NonInteractive' in command
    assert command[command.index('-ExecutionPolicy') + 1] == 'RemoteSigned'
    assert timeout == 30
    assert paths == [str(powershell.parent / 'Modules')], paths
"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(install(directory)["skill"])
            rel = "scripts/desktop_recents.ps1"
            helper = root / rel
            self.assertTrue(helper.is_file(), "The packaged launcher has no Recents helper")
            self.assertEqual(helper.read_bytes(), (install_dsh.ROOT / rel).read_bytes())
            manifest = json.loads((root / install_dsh.MANIFEST).read_bytes())
            self.assertEqual(manifest[rel], hashlib.sha256(helper.read_bytes()).hexdigest())
            # The helper has its own 30 s limit. Let it reap PowerShell
            # before ending the probe, and never let a child hold the temporary
            # installation as its working directory during cleanup.
            subprocess.run([sys.executable, "-I", "-S", "-B", "-X", "utf8", "-c", probe, str(root)],
                           stdin=subprocess.DEVNULL, check=True, timeout=45)
            helper.write_bytes(b"local edit")
            with self.assertRaisesRegex(ValueError, "Locally edited"):
                install(directory)
            self.assertEqual(helper.read_bytes(), b"local edit")

    def test_managed_desktop_config_edit_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            result = install(directory)
            profile = Path(result["desktop_profile"])
            edited = profile.read_bytes().replace(b"      config:", b"      config:\n        # local note")
            profile.write_bytes(edited)
            with self.assertRaisesRegex(ValueError, "Locally edited"):
                install(directory)
            self.assertEqual(profile.read_bytes(), edited)

    def test_desktop_yaml_path_wrap_does_not_block_an_upgrade(self):
        with tempfile.TemporaryDirectory() as directory:
            current = install(directory)
            profile = Path(current["desktop_profile"])
            native = Path(current["native_overlay"])
            before = native.read_text(encoding="utf-8")
            # The Desktop YAML writer breaks a double-quoted path at the margin.
            wrapped = before.replace("integrations", "integ\\\n        rations")
            wrapped = wrapped.replace("codex: \"", "codex: \"\\\n          ")
            self.assertNotEqual(wrapped, before)
            outside = b"\xef\xbb\xbf# user rules\r\n"
            profile.write_bytes(outside + (install_dsh.BEGIN + "\n" + wrapped + "\n" +
                                          install_dsh.END + "\n").replace("\n", "\r\n").encode("utf-8"))
            # A changed CLI path must still update the managed block.
            newer = str(Path(directory) / "new" / "codex.exe")
            with patch.object(install_dsh, "codex_executable", return_value=newer):
                install(directory)
                updated = profile.read_bytes()
                self.assertTrue(updated.startswith(outside))
                self.assertIn(json.dumps(newer, ensure_ascii=False).encode(), updated)
                self.assertIn(native.read_bytes().replace(b"\n", b"\r\n"), updated)
                install(directory)
                self.assertEqual(updated, profile.read_bytes())

    def test_wrapping_cannot_hide_changes_in_a_desktop_profile(self):
        initial = install_dsh.overlay(Path("project"), ("index", "routing", "edits"), r"C:\path\codex.exe")
        previous = hashlib.sha256(initial.encode()).hexdigest()
        for edited in (initial.replace("codex.exe", "co\\\n          dex2.exe"),
                       initial.replace(r"C:\\path", "C:\\\\\n          \\path"),
                       initial.replace("config:", "con\\\n        fig:"),
                       initial.replace("index", "ind\\\nex"),
                       initial.replace("codex.exe", "co\\\n          dex.exe") + "# local\n"):
            with self.subTest(edited=edited):
                self.assertNotEqual(edited, initial)
                profile = (install_dsh.BEGIN + "\n" + edited + install_dsh.END + "\n").encode()
                with self.assertRaisesRegex(ValueError, "Locally edited"):
                    merge_profile(profile, "- insert: []\n", previous)

    def test_headless_upgrade_preserves_desktop_until_full_upgrade(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / "home"
            source = Path(directory) / "source"
            for item in ("references", "scripts", "integrations"):
                shutil.copytree(install_dsh.ROOT / item, source / item)
            with patch.object(install_dsh, "ROOT", source):
                initial = install(home)
                profile = Path(initial["desktop_profile"])
                previous = profile.read_bytes()
                engine = Path(initial["skill"]) / "integrations/dsh"
                old, = engine.glob("index.*.cjs")
                module = source / "integrations/dsh/index.cjs"
                module.write_bytes(module.read_bytes() + b"\n// simulate next release\n")
                install(home, headless_only=True)
                self.assertEqual(profile.read_bytes(), previous)
                self.assertTrue(old.exists())
                install(home, headless_only=True)
                install(home)
                self.assertNotIn(old.name.encode(), profile.read_bytes())
                self.assertFalse(old.exists())

    def test_wrapped_desktop_aliases_survive_two_headless_upgrades(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / "home"
            initial = install(home)
            profile = Path(initial["desktop_profile"])
            root = Path(initial["skill"])
            original = profile.read_bytes()
            old = {}
            for stem in ("index", "project-routing", "edit-routing"):
                alias, = (root / "integrations/dsh").glob(stem + ".*.cjs")
                old[alias] = alias.read_bytes()
                name = alias.name.encode()
                original = original.replace(name, name[:3] + b"\\\n        " + name[3:])
            profile.write_bytes(b"\xef\xbb\xbf" + original.replace(b"\n", b"\r\n"))
            wrapped = profile.read_bytes()
            files = install_dsh.runtime_files(install_dsh.ROOT)
            for path in files:
                if path.endswith(".cjs"):
                    files[path] += b"\n// upgraded\n"
            with patch.object(install_dsh, "runtime_files", side_effect=lambda source: dict(files)):
                for _ in range(2):
                    install(home, headless_only=True)
                    self.assertEqual(profile.read_bytes(), wrapped)
                    records = json.loads((root / install_dsh.MANIFEST).read_bytes())
                    for alias, data in old.items():
                        self.assertTrue(alias.is_file(), alias.name)
                        self.assertEqual(alias.read_bytes(), data)
                        self.assertEqual(records[alias.relative_to(root).as_posix()], hashlib.sha256(data).hexdigest())
                install(home)
                for alias in old:
                    self.assertFalse(alias.exists())

    def test_source_install_and_zip_use_the_same_runtime_modules(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            skill = Path(install(home)["skill"])
            scripts = ("scripts/develop.py", "scripts/install_codex.py")
            for name in scripts:
                self.assertFalse((skill / name).exists(), name)
            # A previous source install also tracked V1-only files. Updated
            # copies may be retired only if their installed bytes match.
            manifest = skill / install_dsh.MANIFEST
            previous = json.loads(manifest.read_bytes())
            for name in scripts:
                (skill / name).write_bytes(b"old")
                previous[name] = hashlib.sha256(b"old").hexdigest()
            (skill / scripts[1]).write_bytes(b"my notes")
            manifest.write_bytes(json.dumps(previous).encode())
            install(home)
            self.assertFalse((skill / scripts[0]).exists())
            self.assertEqual((skill / scripts[1]).read_bytes(), b"my notes")

    def test_empty_yaml_with_trailing_comment_preserves_local_notes(self):
        result = merge_profile(b"---\n[]  # intentionally empty\n... # end\n", "- insert: []\n")
        self.assertIn(b"# intentionally empty\n", result)
        self.assertTrue(result.endswith(b"... # end\n"))
        self.assertEqual(merge_profile(result, "- insert: []\n"), result)

    def test_yaml_document_end_comment_stays_last(self):
        before = b"--- # local\r\n- id: prefs\r\n... # end of profile\r\n"
        result = merge_profile(before, "- insert: []\n")
        self.assertTrue(result.startswith(b"--- # local\r\n- id: prefs\r\n"))
        self.assertTrue(result.endswith(b"... # end of profile\r\n"))
        self.assertEqual(merge_profile(result, "- insert: []\n"), result)

    def test_local_source_files_stay_out_of_the_installed_skill(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            for item in ("references", "scripts", "integrations"):
                shutil.copytree(install_dsh.ROOT / item, source / item)
            extras = ("scripts/notebook.py", "references/notes.md", "integrations/dsh/scratch.cjs")
            for rel in extras:
                (source / rel).write_bytes(b"local content")
            with patch.object(install_dsh, "ROOT", source):
                skill = Path(install(root / "home")["skill"])
                for rel in extras:
                    self.assertFalse((skill / rel).exists(), rel)

    def test_missing_shared_runtime_is_detected_before_writing_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            for item in ("references", "scripts", "integrations"):
                shutil.copytree(install_dsh.ROOT / item, source / item)
            install_dsh_source = install_dsh.ROOT
            required = ["scripts/" + module + ".py" for module in
                        ("file_transaction", "review_context", "auto_run", "dsh_headless", "peer_rpc", "native_agents")]
            for rel in [*required, "references/dsh.md", "scripts/desktop_recents.ps1"]:
                with self.subTest(file=rel), patch.object(install_dsh, "ROOT", source):
                    home = root / Path(rel).stem
                    (source / rel).unlink()
                    with self.assertRaisesRegex(ValueError, rel):
                        install(home)
                    self.assertFalse((home / "profiles").exists())
                    self.assertFalse((home / "skills").exists())
                    shutil.copyfile(install_dsh_source / rel, source / rel)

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

    def test_plugin_id_after_name_is_not_registered_again(self):
        for existing in (False, True):
            with self.subTest(existing=existing), tempfile.TemporaryDirectory() as folder:
                home = Path(folder)
                profile = home / "profiles/desktop/cordis.patch.yml"
                if existing:
                    install(home)
                else:
                    profile.parent.mkdir(parents=True)
                with profile.open("ab") as stream:
                    stream.write(b"- insert:\r\n    - name: /plugins/custom.cjs\r\n"
                                 b"      config:\r\n        setting: true\r\n"
                                 b'      id: "tool-coordinate-codex-sessions"  # custom\r\n')

                def snapshot():
                    return {path: path.read_bytes() for path in home.rglob("*") if path.is_file()}

                before = snapshot()
                with self.assertRaisesRegex(ValueError, "outside the managed block"):
                    install(home)
                self.assertEqual(snapshot(), before)

    def test_plugin_id_fields_ignore_nested_config_and_noncomment_hashes(self):
        original = (b"- insert:\n    - name: custom\n      config:\n"
                    b"        id: coordinate-codex-project-routing\n"
                    b"      id: custom\n    - id: coordinate-codex-edit-routing#other\n")
        merged = merge_profile(original, "- insert: []\n")
        self.assertTrue(merged.startswith(original))
        self.assertEqual(merge_profile(merged, "- insert: []\n"), merged)

    def test_direct_plugin_id_after_nested_list_and_quoted_key(self):
        for item in (b"    - name: local", b"    -  # local plugin\n      name: local"):
            prefix = b"- insert:\n" + item + b"\n      config:\n        tags:\n          - beta\n"
            for key in (b"id", b"'id'", b'"id"'):
                with self.subTest(item=item, key=key), self.assertRaisesRegex(ValueError, "outside the managed block"):
                    merge_profile(prefix + b"      " + key + b": coordinate-codex-edit-routing\n", "- insert: []\n")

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
