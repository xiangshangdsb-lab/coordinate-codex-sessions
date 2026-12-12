"""The release ZIP includes precisely the intended runtime, docs and tests."""
from pathlib import Path
import shutil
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
    def test_local_files_are_not_part_of_a_dsh_build(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            for subdir in ("references", "scripts", "integrations", "tests"):
                shutil.copytree(ROOT / subdir, source / subdir)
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
