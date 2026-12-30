"""The release ZIP includes precisely the intended runtime, docs and tests."""
from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import build_release
import check_upgrade
import publish_releases


class ReleasePackageTests(unittest.TestCase):
    DESKTOP = ("scripts/desktop_member.py", "references/desktop-tools.md")

    def test_desktop_files_ship_only_with_v1(self):
        v1 = build_release.package_files("codex-team")
        dsh = build_release.package_files("dsh-codex-task")
        for rel in self.DESKTOP:
            with self.subTest(rel=rel):
                self.assertIn(rel, v1.keys())
                self.assertEqual(v1[rel], (ROOT / rel).read_bytes())
                self.assertNotIn(rel, dsh.keys())

    def test_v1_rollback_checks_exact_unmanaged_desktop_files(self):
        import json

        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder).resolve()
            (home / "AGENTS.md").write_bytes(check_upgrade.NOTES)
            source, payload = check_upgrade.release(
                ROOT / "dist/v1.6.24/codex-team.zip", home / "old", False)
            check_upgrade.install(home, source, False)
            count = check_upgrade.verify(home, payload, False)
            skill = home / check_upgrade.SKILL
            manifest = skill / ".codex-v1-install.json"
            original = manifest.read_bytes()
            frozen = {rel: (rel + "\r\n").encode() for rel in self.DESKTOP}
            for rel, data in frozen.items():
                self.assertNotIn(rel, json.loads(original)["files"])
                (skill / rel).write_bytes(data)

            def verify(retained=frozen):
                return check_upgrade.verify(home, payload, False, retained_desktop=retained)

            with self.assertRaises(AssertionError):
                check_upgrade.verify(home, payload, False)
            self.assertEqual(verify(), count)
            extra = skill / "scripts/unexpected.py"
            extra.write_bytes(b"extra")
            with self.assertRaises(AssertionError):
                verify()
            with self.assertRaises(AssertionError):
                verify({**frozen, "scripts/unexpected.py": b"extra"})
            extra.unlink()
            for rel, data in frozen.items():
                with self.subTest(rel=rel):
                    path = skill / rel
                    path.write_bytes(data.replace(b"\r\n", b"\n"))
                    with self.assertRaises(AssertionError):
                        verify()
                    path.unlink()
                    with self.assertRaises(AssertionError):
                        verify()
                    with self.assertRaises(AssertionError):
                        verify({key: value for key, value in frozen.items() if key != rel})
                    path.write_bytes(data)
                    record = json.loads(original)
                    record["files"][rel] = check_upgrade.digest(data)
                    manifest.write_text(json.dumps(record), encoding="utf-8")
                    with self.assertRaises(AssertionError):
                        verify()
                    manifest.write_bytes(original)
            self.assertEqual(verify(), count)

    def test_artifact_paths_ships_only_with_v1(self):
        import install_codex

        rel = "scripts/artifact_paths.py"
        self.assertEqual(install_codex.FILES.count(rel), 1)
        v1 = build_release.package_files("codex-team")
        self.assertEqual(v1[rel], (ROOT / rel).read_bytes())
        self.assertTrue(v1[rel])
        self.assertNotIn(rel, build_release.package_files("dsh-codex-task"))

    def test_artifact_paths_release_and_upgrade_versions(self):
        self.assertEqual((build_release.V1, build_release.V2), ("v1.6.42", "v2.2.34"))
        self.assertEqual(tuple(check_upgrade.EDITIONS), (
            ("codex-team", "v1.6.41", "v1.6.42"),
            ("dsh-codex-task", "v2.2.33", "v2.2.34"),
        ))
        self.assertEqual(check_upgrade.DESKTOP_FILES, set(self.DESKTOP))

    def test_v1_native_receipts_and_626_rollback(self):
        rel = "scripts/desktop_receipts.py"
        payload = build_release.package_files("codex-team")
        self.assertIn(rel, payload)
        self.assertNotIn(rel, build_release.package_files("dsh-codex-task"))
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder).resolve()
            (home / "AGENTS.md").write_bytes(check_upgrade.NOTES)
            old, previous = check_upgrade.release(
                ROOT / "dist/v1.6.26/codex-team.zip", home / "old", False)
            self.assertNotIn(rel, previous)
            check_upgrade.install(home, old, False)
            count = check_upgrade.verify(home, previous, False)
            path = home / check_upgrade.SKILL / rel
            self.assertFalse(path.exists())
            data = payload[rel]
            path.write_bytes(data)
            retained = {rel: data}

            def verify(allowed):
                return check_upgrade.verify(home, previous, False, retained_desktop=allowed)

            self.assertEqual(verify(retained), count)
            for invalid in ({}, {rel: b""}, {rel: data + b"\n"}, {"scripts/other.py": data},
                            {**retained, "scripts/artifact_paths.py": data}):
                with self.assertRaises(AssertionError):
                    verify(invalid)
            path.write_bytes(data + b"\n")
            with self.assertRaises(AssertionError):
                verify(retained)
            path.unlink()
            with self.assertRaises(AssertionError):
                verify(retained)

    def test_root_checks_are_v1_only_and_rollback_requires_the_exact_file(self):
        self.check_v1_rollback_helper("v1.6.28", "scripts/develop_roots.py")

    def test_probe_is_v1_only_and_rollback_requires_the_exact_file(self):
        self.check_v1_rollback_helper("v1.6.29", "scripts/host_probe.py")

    def test_mcp_readiness_rollback_requires_the_exact_file(self):
        self.check_v1_rollback_helper("v1.6.41", "scripts/peer_readiness.py")

    def test_launch_pressure_rollback_requires_the_exact_file(self):
        self.check_v1_rollback_helper("v1.6.40", "scripts/launch_pressure.py")

    def test_scoped_review_rollback_requires_the_exact_file(self):
        self.check_v1_rollback_helper("v1.6.35", "scripts/develop_review.py")

    def check_v1_rollback_helper(self, version, rel):
        data = build_release.package_files("codex-team")[rel]
        self.assertNotIn(rel, build_release.package_files("dsh-codex-task"))
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder).resolve()
            (home / "AGENTS.md").write_bytes(check_upgrade.NOTES)
            old, previous = check_upgrade.release(
                ROOT / "dist" / version / "codex-team.zip", home / "old", False)
            self.assertNotIn(rel, previous)
            check_upgrade.install(home, old, False)
            count = check_upgrade.verify(home, previous, False)
            path = home / check_upgrade.SKILL / rel
            path.write_bytes(data)
            retained = {rel: data}
            self.assertEqual(check_upgrade.verify(home, previous, False, retained_desktop=retained), count)
            for invalid in ({}, {rel: b""}, {rel: data + b"!"}, {"scripts/other.py": data}):
                with self.assertRaises(AssertionError):
                    check_upgrade.verify(home, previous, False, retained_desktop=invalid)
            path.write_bytes(data + b"!")
            with self.assertRaises(AssertionError):
                check_upgrade.verify(home, previous, False, retained_desktop=retained)

    def test_v1_625_rollback_retains_only_unmanaged_artifact_paths(self):
        import json

        rel = "scripts/artifact_paths.py"
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder).resolve()
            (home / "AGENTS.md").write_bytes(check_upgrade.NOTES)
            source, payload = check_upgrade.release(
                ROOT / "dist/v1.6.25/codex-team.zip", home / "old", False)
            self.assertTrue(set(self.DESKTOP).issubset(payload))
            self.assertNotIn(rel, payload)
            check_upgrade.install(home, source, False)
            count = check_upgrade.verify(home, payload, False)
            skill = home / check_upgrade.SKILL
            manifest = skill / ".codex-v1-install.json"
            original = manifest.read_bytes()
            self.assertNotIn(rel, json.loads(original)["files"])
            path = skill / rel
            data = b"# preserved helper\r\n"
            frozen = {rel: data}

            def verify(retained=frozen, expected=payload):
                return check_upgrade.verify(home, expected, False, retained_desktop=retained)

            with self.assertRaises(AssertionError):
                verify()
            with self.assertRaises(AssertionError):
                verify({})
            path.write_bytes(data)
            with self.assertRaises(AssertionError):
                check_upgrade.verify(home, payload, False)
            self.assertEqual(verify(), count)
            path.write_bytes(data.replace(b"\r\n", b"\n"))
            with self.assertRaises(AssertionError):
                verify()
            path.write_bytes(b"")
            with self.assertRaises(AssertionError):
                verify({rel: b""})
            path.write_bytes(data)
            extra = "scripts/unexpected.py"
            (skill / extra).write_bytes(data)
            with self.assertRaises(AssertionError):
                verify()
            with self.assertRaises(AssertionError):
                verify({**frozen, extra: data})
            path.unlink()
            with self.assertRaises(AssertionError):
                verify({extra: data})
            (skill / extra).unlink()
            path.write_bytes(data)
            record = json.loads(original)
            record["files"][rel] = check_upgrade.digest(data)
            manifest.write_text(json.dumps(record), encoding="utf-8")
            with self.assertRaises(AssertionError):
                verify()
            with self.assertRaises(AssertionError):
                verify(expected={**payload, rel: data})
            manifest.write_bytes(original)

            # Keep the reduced payload, manifest and installed tree consistent.
            # An unrelated mismatch must not mask an over-broad whitelist.
            for omitted in ((self.DESKTOP[0],), (self.DESKTOP[1],), self.DESKTOP):
                with self.subTest(omitted=omitted):
                    reduced = payload.copy()
                    record = json.loads(original)
                    for key in omitted:
                        reduced.pop(key)
                        record["files"].pop(key)
                        (skill / key).unlink()
                    manifest.write_text(json.dumps(record), encoding="utf-8")
                    path.unlink()
                    self.assertEqual(check_upgrade.verify(home, reduced, False), count - len(omitted))
                    path.write_bytes(data)
                    with self.assertRaises(AssertionError):
                        verify(expected=reduced)
                    for key in omitted:
                        (skill / key).write_bytes(payload[key])
                    manifest.write_bytes(original)
            self.assertEqual(verify(), count)

    def test_dsh_rejects_retained_artifact_paths(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder).resolve()
            profile = home / "profiles/desktop/cordis.patch.yml"
            profile.parent.mkdir(parents=True)
            profile.write_bytes(check_upgrade.NOTES + b"---\r\n- id: existing\r\n...\r\n")
            name = "dsh-codex-task"
            archive = home / (name + ".zip")
            archive.write_bytes(build_release.archive(name, build_release.package_files(name)))
            source, payload = check_upgrade.release(archive, home / "unpacked", True)
            check_upgrade.install(home, source, True)
            check_upgrade.verify(home, payload, True)
            rel = "scripts/artifact_paths.py"
            data = b"# unmanaged\r\n"
            (home / check_upgrade.SKILL / rel).write_bytes(data)
            with self.assertRaises(AssertionError):
                check_upgrade.verify(home, payload, True, retained_desktop={rel: data})

    def test_previous_dsh_rollback_checks_the_exact_preserved_helper(self):
        # v2.2.32 never owned this file. Its installer leaves a newer copy
        # alone on rollback. Verify that one file in addition to the old tree.
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder).resolve()
            profile = home / "profiles/desktop/cordis.patch.yml"
            profile.parent.mkdir(parents=True)
            profile.write_bytes(check_upgrade.NOTES + b"---\r\n- id: existing\r\n...\r\n")
            source, payload = check_upgrade.release(
                ROOT / "dist/v2.2.32/dsh-codex-task.zip", home / "old", False)
            check_upgrade.install(home, source, True)
            count = check_upgrade.verify(home, payload, True)
            skill = home / check_upgrade.SKILL
            helper = skill / "scripts/desktop_recents.ps1"
            frozen = (ROOT / "scripts/desktop_recents.ps1").read_bytes()
            helper.write_bytes(frozen)
            with self.assertRaisesRegex(AssertionError, "extra / missing"):
                check_upgrade.verify(home, payload, True)
            self.assertEqual(check_upgrade.verify(home, payload, True, retained_sidebar=frozen), count)
            extra = skill / "scripts/unexpected.ps1"
            extra.write_bytes(frozen)
            with self.assertRaisesRegex(AssertionError, "extra / missing"):
                check_upgrade.verify(home, payload, True, retained_sidebar=frozen)
            extra.unlink()
            helper.write_bytes(frozen + b"changed")
            with self.assertRaisesRegex(AssertionError, "sidebar"):
                check_upgrade.verify(home, payload, True, retained_sidebar=frozen)
            helper.unlink()
            with self.assertRaisesRegex(AssertionError, "sidebar"):
                check_upgrade.verify(home, payload, True, retained_sidebar=frozen)

    def test_routing_hash_strips_only_one_trailing_crlf(self):
        import json

        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            skill = home / check_upgrade.SKILL
            skill.mkdir(parents=True)
            block = b"<!-- BEGIN -->\r\nrouter\r\n<!-- END -->"
            digest = check_upgrade.digest(block.replace(b"\r\n", b"\n"))
            (skill / ".codex-v1-install.json").write_text(
                json.dumps({"files": {}, "routing": digest}), encoding="utf-8")
            profile = home / "AGENTS.md"
            for ending in (b"", b"\r\n", b"\r\n\r\n"):
                with self.subTest(ending=ending):
                    profile.write_bytes(check_upgrade.NOTES + b"\r\n\r\n" + block + ending)
                    if ending == b"\r\n\r\n":
                        with self.assertRaisesRegex(AssertionError, "wrong routing hash"):
                            check_upgrade.verify(home, {}, False)
                    else:
                        self.assertEqual(check_upgrade.verify(home, {}, False), 0)

    def test_bundled_tests_use_extracted_tree_and_propagate_failures(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "unpacked"
            (source / "tests").mkdir(parents=True)
            for rel in build_release.DSH_TESTS:
                (source / rel).touch()
            case = source / "tests/test_peer_answers.py"
            run = subprocess.run
            evidence = root / "outputs"
            node_exit = 9

            def execute(command, **kwargs):
                self.assertEqual(kwargs["cwd"], source)
                self.assertEqual(kwargs["env"].get("PATHEXT"), ".COM;.EXE")
                for key in ("PYTHONPATH", "NODE_PATH", "NODE_OPTIONS"):
                    self.assertNotIn(key, kwargs["env"])
                self.assertNotEqual(kwargs["env"].get("GITHUB_OUTPUT"), str(evidence))
                if command[0] == "node":
                    return subprocess.CompletedProcess(command, node_exit, "# pass 1", "node failed")
                return run(command, **kwargs)

            with patch.dict(os.environ, GITHUB_OUTPUT=str(evidence), PYTHONPATH=str(ROOT / "scripts"),
                            NODE_PATH=str(ROOT), PATHEXT=".COM;.EXE"), \
                    patch.object(subprocess, "run", side_effect=execute) as calls:
                with self.assertRaisesRegex(AssertionError, "Ran 0 tests"):
                    check_upgrade.bundled_tests(source, root)
                case.write_text("import peer_rpc\n", encoding="utf-8")
                with self.assertRaisesRegex(AssertionError, "No module named 'peer_rpc'"):
                    check_upgrade.bundled_tests(source, root)
                self.assertEqual(calls.call_count, 2)
                case.write_text("import unittest\nclass Case(unittest.TestCase):\n"
                                "    def test_only(self): self.skipTest('no evidence')\n", encoding="utf-8")
                with self.assertRaisesRegex(AssertionError, "no passing Python tests"):
                    check_upgrade.bundled_tests(source, root)
                self.assertEqual(calls.call_count, 3)
                case.write_text("import unittest\nclass Case(unittest.TestCase):\n"
                                "    def test_ok(self): pass\n", encoding="utf-8")
                with self.assertRaisesRegex(AssertionError, "node failed"):
                    check_upgrade.bundled_tests(source, root)
                self.assertEqual(calls.call_count, 5)
                self.assertFalse(evidence.exists())
                node_exit = 0
                case.write_text("import unittest\nclass Case(unittest.TestCase):\n"
                                "    def test_ok(self): pass\n"
                                "    def test_skipped(self): self.skipTest('other OS')\n", encoding="utf-8")
                check_upgrade.bundled_tests(source, root)
                import json
                line, = evidence.read_text(encoding="utf-8").splitlines()
                platform, raw = line.split("=", 1)
                self.assertEqual(platform, "windows" if sys.platform == "win32" else sys.platform)
                self.assertEqual(json.loads(raw), {
                    "platform": platform, "passed": ["test_peer_answers.Case.test_ok"],
                    "skipped": ["test_peer_answers.Case.test_skipped"],
                })
                case.unlink()
                with self.assertRaisesRegex(AssertionError, "test_peer_answers"):
                    check_upgrade.bundled_tests(source, root)

    def test_local_files_are_not_part_of_a_dsh_build(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            for subdir in ("references", "scripts", "integrations", "tests"):
                shutil.copytree(ROOT / subdir, source / subdir)
            # Both frozen inputs are verified against the historical archives.
            for archive in (Path("dist/v2.2.33/dsh-codex-task.zip"), Path("dist/v1.6.28/codex-team.zip")):
                (source / archive).parent.mkdir(parents=True)
                shutil.copyfile(ROOT / archive, source / archive)
            extras = {"scripts/local_experiment.py", "references/notes.md", "references/local.yml",
                      "integrations/dsh/index.1234567890abcdef.cjs", "tests/test_dsh_local.py"}
            for name in extras:
                (source / name).write_bytes(b"not part of the release")
            with patch.object(build_release, "ROOT", source):
                self.assertFalse(extras.intersection(build_release.dsh_files()))

    def test_routing_copy_is_exact_and_cannot_hide_other_install_changes(self):
        import json

        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            profile = home / "AGENTS.md"
            profile.write_bytes(b"before")
            other = home / "unmanaged"
            other.write_bytes(b"unchanged")
            before = check_upgrade.files(home)
            archive = home / (".coordinate-v1-install-pending-recovery-" + "a" * 32)
            archive.mkdir(mode=0o700)
            leaf = ".coordinate-install-" + "b" * 32
            private = home / leaf
            backup = archive / (leaf + ".original")
            backup.write_bytes(b"before")
            operation = {"path": str(profile), "retained": backup.name, "backup": str(private / "original"),
                         "stage": str(private / "new"), "undo": str(private / "unpublished"),
                         "stage_anchor": str(private / "new.keep"), "held": str(home / (leaf + ".held"))}
            log = archive / "operations.jsonl"

            def journal(entry):
                records = [{"status": "writing", "paths": [str(profile)]}, entry, {"status": "committed"}]
                log.write_text("".join(json.dumps(item) + "\n" for item in records), encoding="utf-8")

            journal(operation)
            profile.write_bytes(b"after")
            def verify():
                return check_upgrade.verify_routing_change(home, before, b"after", retain=True)

            self.assertEqual(verify(), check_upgrade.files(home))
            for file in (profile, other, backup, log, archive / "extra"):
                with self.subTest(file=file.name):
                    original = file.read_bytes() if file.exists() else None
                    file.write_bytes(b"unexpected")
                    with self.assertRaises((AssertionError, ValueError)):
                        verify()
                    if original is None:
                        file.unlink()
                    else:
                        file.write_bytes(original)
            journal({**operation, "path": str(other)})
            with self.assertRaises(AssertionError):
                verify()

    def test_current_zip_must_match_all_declared_files(self):
        cases = [("missing", "references/dsh.md"), ("stale", "tests/test_dsh_work.py"),
                 ("stale", "README.md"), ("extra", "tests/test_dsh_local.py")]
        for problem, rel in cases:
            with self.subTest(file=rel), tempfile.TemporaryDirectory() as directory:
                package = Path(directory) / "dsh-codex-task.zip"
                files = build_release.dsh_files()
                if problem == "missing":
                    del files[rel]
                else:
                    files[rel] = b"unrelated or stale content"
                package.write_bytes(build_release.archive(package.stem, files))
                with self.assertRaisesRegex(AssertionError, rel):
                    check_upgrade.release(package, Path(directory) / "unpack", True)

    def test_publication_targets_only_the_current_build_pair(self):
        self.assertEqual([item[0] for item in publish_releases.RELEASES], [build_release.V1, build_release.V2])

    def test_conflicting_second_tag_stops_the_pair_before_creation(self):
        second = build_release.V2

        def cli(*args):
            if args[0] == "git":
                return "head"
            if "commits/" + second in args[2]:
                return "different-commit"
            return second if args[2].endswith("/tags") else ""

        items = [(tag, ROOT / "dist" / tag / "fixture.zip", "title", "notes", "digest")
                 for tag in (build_release.V1, build_release.V2)]
        with patch.object(publish_releases, "cli", side_effect=cli), \
                patch.object(publish_releases, "publish") as publish:
            with self.assertRaisesRegex(ValueError, second + " already points"):
                publish_releases.publish_all(items)
            publish.assert_not_called()
