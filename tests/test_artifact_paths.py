"""Exercise artifact directory diagnosis and repair on isolated filesystem trees."""
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
NAME = 'artifact-sessions'
BACKUP = NAME + '.codex-team-backup'


def snapshot(root):
    """Record identities and bytes without descending through links."""
    result = {}

    def visit(path):
        info = path.lstat()
        key = path.relative_to(root)
        identity = (info.st_dev, info.st_ino, info.st_mode)
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
            result[key] = identity + (os.readlink(path),)
        elif stat.S_ISDIR(info.st_mode):
            result[key] = identity
            for child in path.iterdir():
                visit(child)
        else:
            result[key] = identity + (info.st_mtime_ns, path.read_bytes())

    visit(root)
    return result


class ArtifactPathsTests(unittest.TestCase):
    def setUp(self):
        with patch.object(sys, 'path', [str(SCRIPTS)] + sys.path):
            from artifact_paths import inspect_pair
        self.inspect = inspect_pair
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve(strict=True)

    def pair(self, label='pair'):
        root = self.base / label
        shadow = root / 'roaming' / 'web' / NAME
        packaged = root / 'package' / 'web' / NAME
        (shadow / 'store').mkdir(parents=True)
        (packaged / 'store').mkdir(parents=True)
        (packaged / 'store' / 'record').write_bytes(b'original\x00\xff')
        (packaged / 'exports').mkdir()
        return shadow, packaged

    def check(self, expected, shadow, packaged, **options):
        result = self.inspect(shadow, packaged, **options)
        self.assertIsInstance(result, dict)
        json.dumps(result, allow_nan=False)
        self.assertEqual(result['status'], expected, result)

    def unchanged(self, expected, shadow, packaged, **options):
        before = snapshot(self.base)
        self.check(expected, shadow, packaged, **options)
        self.assertEqual(snapshot(self.base), before)

    def blocked(self, shadow, packaged):
        self.unchanged('blocked', shadow, packaged)
        self.unchanged('blocked', shadow, packaged, repair=True)


    @unittest.skipUnless(os.name == 'nt', 'Windows handle-based rename')
    def test_package_changes_during_move_require_backup_verification(self):
        import peer_files

        move = peer_files._windows_rename
        for case in ('replace', 'nested-write', 'nested-add', 'late-arrival'):
            with self.subTest(case=case):
                shadow, packaged = self.pair(case)
                original = shadow.stat().st_ino
                folder = packaged / 'store' / 'session'
                folder.mkdir()
                child = folder / 'document'
                child.write_bytes(b'old')
                incoming = b'new content'
                backup = shadow.with_name(BACKUP)

                def change_then_move(handle, target):
                    if case == 'replace':
                        child.rename(folder / 'retained')
                        child.write_bytes(incoming)
                    elif case == 'nested-write':
                        child.write_bytes(incoming)
                    elif case == 'nested-add':
                        (folder / 'added').write_bytes(incoming)
                    else:
                        (shadow / 'store' / 'late').write_bytes(incoming)
                    return move(handle, target)

                with patch.object(peer_files, '_windows_rename', side_effect=change_then_move) as rename:
                    result = self.inspect(shadow, packaged, repair=True)
                rename.assert_called_once()
                self.assertEqual(result['status'], 'blocked')
                self.assertEqual(result['reason'], 'verify_backup')
                self.assertEqual(backup.stat().st_ino, original)
                self.assertFalse(shadow.exists())
                location = {'late-arrival': backup / 'store' / 'late',
                            'nested-add': folder / 'added'}.get(case, child)
                self.assertEqual(location.read_bytes(), incoming)
                if case == 'replace':
                    self.assertEqual((folder / 'retained').read_bytes(), b'old')

    def test_nested_redirect_is_not_a_working_store(self):
        shadow, packaged = self.pair('nested-link')
        folder = packaged / 'store' / 'session'
        folder.mkdir()
        target = self.base / 'unrelated'
        target.mkdir()
        (target / 'keep').write_bytes(b'private')
        try:
            (folder / 'redirect').symlink_to(target, target_is_directory=True)
        except OSError as error:
            if os.name == 'nt' and error.winerror in (5, 1314):
                self.skipTest('Windows symlink permission unavailable')
            raise
        self.blocked(shadow, packaged)

    def test_excessive_depth_is_not_accepted_as_empty(self):
        shadow, packaged = self.pair('depth')
        path = packaged / 'store'
        for _ in range(40):
            path = path / 'n'
        path.mkdir(parents=True)
        self.blocked(shadow, packaged)

    def test_default_diagnosis_is_read_only_and_repeatable(self):
        shadow, packaged = self.pair()
        self.unchanged('shadow', shadow, packaged)
        self.unchanged('shadow', shadow, packaged, repair=False)

    def test_clear_with_and_without_later_output(self):
        shadow, packaged = self.pair()
        (shadow / 'store').rmdir()
        shadow.rmdir()
        self.unchanged('clear', shadow, packaged)
        (packaged / 'exports' / 'output').write_bytes(b'keep')
        self.unchanged('clear', shadow, packaged)
        if os.name == 'nt':
            self.unchanged('clear', shadow, packaged, repair=True)

    def export_pair(self, label, *, shadow_exists=False, leaf='presentation-export-slide-1.png'):
        shadow, packaged = self.pair(label)
        if not shadow_exists:
            (shadow / 'store').rmdir()
            shadow.rmdir()
        published = packaged / 'exports' / ('a' * 64) / leaf
        latest = packaged / 'exports' / 'latest' / ('b' * 64) / leaf
        for path in (published, latest):
            path.parent.mkdir(parents=True)
        published.write_bytes(b'synthetic preview')
        os.link(published, latest)
        return shadow, packaged, published, latest

    def test_clear_accepts_both_names_of_a_published_slide(self):
        shadow, packaged, published, latest = self.export_pair('normal')
        self.assertTrue(published.samefile(latest))
        self.assertEqual(published.stat().st_nlink, 2)
        self.unchanged('clear', shadow, packaged)
        if os.name == 'nt':
            self.unchanged('clear', shadow, packaged, repair=True)

    def test_real_shadow_cannot_be_repaired_with_a_published_preview(self):
        shadow, packaged, _, _ = self.export_pair('busy', shadow_exists=True)
        self.blocked(shadow, packaged)
        self.assertFalse(shadow.with_name(BACKUP).exists())

    def test_unrecognized_or_unaccounted_hardlinks_block_diagnosis(self):
        for case in ('external', 'store', 'third', 'two-publications', 'two-latest',
                     'different-name', 'short-id', 'not-preview', 'extra-level'):
            with self.subTest(case=case):
                filename = 'unrelated.json' if case == 'not-preview' else 'presentation-export-slide-2.png'
                shadow, packaged, pub, latest = self.export_pair(case, leaf=filename)
                if case == 'third':
                    os.link(latest, self.base / 'third-link')
                elif case != 'not-preview':
                    exports = packaged / 'exports'
                    target = {
                        'external': self.base / 'outside.png',
                        'store': packaged / 'store' / filename,
                        'two-publications': exports / ('c' * 64) / filename,
                        'two-latest': exports / 'latest' / ('c' * 64) / filename,
                        'different-name': latest.with_name('presentation-export-slide-3.png'),
                        'short-id': exports / 'latest' / 'abc' / filename,
                        'extra-level': latest.parent / 'other' / filename,
                    }[case]
                    target.parent.mkdir(parents=True, exist_ok=True)
                    (pub if case == 'two-latest' else latest).rename(target)
                self.blocked(shadow, packaged)

    def test_replacing_latest_between_read_only_snapshots_still_blocks(self):
        import artifact_paths
        shadow, packaged, pub, latest = self.export_pair('swap')
        original = artifact_paths._entries
        calls = []

        def inspect_then_move(*args, **kwargs):
            records = original(*args, **kwargs)
            if not calls:
                calls.append(True)
                latest.rename(self.base / 'moved.png')
            return records

        with patch.object(artifact_paths, '_entries', side_effect=inspect_then_move):
            self.check('blocked', shadow, packaged)
        self.assertTrue(calls)
        self.assertTrue(pub.samefile(self.base / 'moved.png'))
        self.assertFalse(shadow.exists())

    def test_empty_missing_and_wrong_type(self):
        for part in ('shadow', 'shadow-store', 'packaged', 'store', 'exports'):
            for replacement in ('missing', 'file'):
                with self.subTest(part=part, replacement=replacement):
                    shadow, packaged = self.pair(part + '-' + replacement)
                    target = {'shadow': shadow, 'shadow-store': shadow / 'store',
                              'packaged': packaged, 'store': packaged / 'store',
                              'exports': packaged / 'exports'}[part]
                    target.rename(target.with_name('saved'))
                    if replacement == 'file':
                        target.write_bytes(b'keep this file')
                    elif part == 'shadow':
                        # Missing shadow alone is clear. An absent pair is unknown.
                        packaged.rename(packaged.with_name('saved-package'))
                    self.blocked(shadow, packaged)
        shadow, packaged = self.pair('empty-package-store')
        (packaged / 'store' / 'record').unlink()
        self.blocked(shadow, packaged)
        shadow, packaged = self.pair('empty-package-root')
        packaged.rename(packaged.with_name('saved'))
        packaged.mkdir()
        self.blocked(shadow, packaged)

    def test_conflicts_including_changes_after_diagnosis(self):
        for part in ('extra', 'store', 'exports', 'backup'):
            for kind in ('file', 'directory'):
                with self.subTest(part=part, kind=kind):
                    shadow, packaged = self.pair(part + '-' + kind)
                    self.unchanged('shadow', shadow, packaged)
                    target = {'extra': shadow / '.hidden',
                              'store': shadow / 'store' / 'new',
                              'exports': packaged / 'exports' / 'new',
                              'backup': shadow.with_name(BACKUP)}[part]
                    if kind == 'file':
                        target.write_bytes(b'never overwrite')
                    else:
                        target.mkdir()
                    self.blocked(shadow, packaged)

    def test_same_directory_and_wrong_leaf_names(self):
        shadow, packaged = self.pair()
        self.blocked(shadow, shadow)
        self.blocked(packaged, packaged)
        other = shadow.with_name('other')
        shadow.rename(other)
        self.blocked(other, packaged)
        other.rename(shadow)
        other = packaged.with_name('other')
        packaged.rename(other)
        self.blocked(shadow, other)

    def test_links_in_ancestors_roots_children_and_backup(self):
        for part in ('shadow-parent', 'package-parent', 'shadow', 'packaged',
                     'shadow-store', 'store', 'exports', 'backup', 'dangling'):
            with self.subTest(part=part):
                shadow, packaged = self.pair(part)
                target = {'shadow-parent': shadow.parent.parent,
                          'package-parent': packaged.parent.parent,
                          'shadow': shadow, 'packaged': packaged,
                          'shadow-store': shadow / 'store', 'store': packaged / 'store',
                          'exports': packaged / 'exports', 'backup': shadow.with_name(BACKUP),
                          'dangling': shadow.with_name(BACKUP)}[part]
                original = target.with_name('original')
                if part == 'backup':
                    original.mkdir()
                elif part != 'dangling':
                    target.rename(original)
                try:
                    target.symlink_to(original, target_is_directory=True)
                except OSError as error:
                    if os.name == 'nt' and error.winerror in (5, 1314):
                        self.skipTest('Windows symlink permission unavailable')
                    raise
                self.blocked(shadow, packaged)

    @unittest.skipIf(os.name == 'nt', 'Windows supports repair')
    def test_non_windows_cannot_move_shadow(self):
        shadow, packaged = self.pair()
        self.unchanged('blocked', shadow, packaged, repair=True)

    @unittest.skipUnless(os.name == 'nt', 'Windows directory sharing semantics')
    def test_denied_rename_fails_closed(self):
        import ctypes
        from ctypes import wintypes

        shadow, packaged = self.pair()
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        create = kernel.CreateFileW
        create.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                           ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
        create.restype = wintypes.HANDLE
        close = kernel.CloseHandle
        close.argtypes = (wintypes.HANDLE,)
        close.restype = wintypes.BOOL
        # Request FILE_LIST_DIRECTORY | FILE_READ_ATTRIBUTES without FILE_SHARE_DELETE.
        handle = create(str(shadow), 0x81, 3, None, 3, 0x02000000, None)
        if handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            self.unchanged('blocked', shadow, packaged, repair=True)
        finally:
            self.assertTrue(close(handle))
        self.unchanged('shadow', shadow, packaged)

    @unittest.skipUnless(os.name == 'nt', 'Windows-only repair')
    def test_repair_moves_original_tree_once_and_preserves_package(self):
        shadow, packaged = self.pair()
        backup = shadow.with_name(BACKUP)
        before = snapshot(self.base)
        expected = {}
        for relative, value in before.items():
            path = self.base / relative
            if path == shadow or shadow in path.parents:
                self.assertNotEqual(value[1], 0, 'stable file identity required')
                relative = (backup / path.relative_to(shadow)).relative_to(self.base)
            expected[relative] = value
        self.check('repaired', shadow, packaged, repair=True)
        self.assertEqual(snapshot(self.base), expected)
        self.unchanged('clear', shadow, packaged)
        self.unchanged('clear', shadow, packaged, repair=True)
        (packaged / 'exports' / 'later').write_bytes(b'new output')
        self.unchanged('clear', shadow, packaged, repair=True)
