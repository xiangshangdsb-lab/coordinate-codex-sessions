"""Diagnose artifact directories only. Host availability is never tested."""
from contextlib import ExitStack
import ctypes
import json
import os
from pathlib import Path
import re
import stat
import sys

import peer_files as files


NAME = 'artifact-sessions'
BACKUP = NAME + '.codex-team-backup'


def _require(condition):
    if not condition:
        raise ValueError('unsafe directory layout')


def _missing(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    return False


def _directory(path):
    info = path.lstat()
    _require(stat.S_ISDIR(info.st_mode) and not files.linked(info))
    return files.identity(info)


def _ancestors(source, package):
    return dict.fromkeys(list(reversed(source.parents)) + list(reversed(package.parents)))


def _names(directory, limit):
    names = set()
    with os.scandir(directory) as scan:
        for item in scan:
            _require(len(names) < limit and item.name not in names)
            names.add(item.name)
    return names


def _entries(store, exports):
    # One budget across both trees, including the cost of long paths.
    records = {}
    previews = {}
    remaining = 4_000_000

    def visit(directory, key):
        nonlocal remaining
        with os.scandir(directory) as scan:
            for item in scan:
                _require(len(key) <= 32 and len(records) < 16384)
                remaining -= len(item.path)
                _require(remaining >= 0)
                if os.name == 'nt':
                    _require(not item.name.endswith((' ', '.')) and
                             ':' not in item.name and not files.windows_reserved(item.name))
                path = directory / item.name
                info = path.lstat()
                folder = stat.S_ISDIR(info.st_mode)
                _require(not files.linked(info) and
                         (folder or (stat.S_ISREG(info.st_mode) and info.st_nlink in (1, 2))))
                child = key + (item.name,)
                _require(child not in records)
                identity = files.identity(info)
                if not folder and info.st_nlink == 2:
                    _require(key[:-1] in (('exports',), ('exports', 'latest')) and
                             re.fullmatch(r'[0-9a-f]{64}', key[-1]) and
                             re.fullmatch(r'presentation-export-slide-[1-9][0-9]*\.png', item.name))
                    previews.setdefault(tuple(identity), []).append((len(key), item.name))
                records[child] = (identity, info.st_mode, info.st_size, info.st_mtime_ns,
                                  info.st_ctime_ns, info.st_nlink, getattr(info, 'st_file_attributes', 0))
                if folder:
                    with ExitStack() as pins:
                        if os.name == 'nt':
                            _pin(pins, path, identity)
                        visit(path, child)
                        _require(_directory(path) == identity)

    visit(store, ('store',))
    _require(records)
    visit(exports, ('exports',))
    for names in previews.values():
        _require(len(names) == 2 and names[0][0] != names[1][0] and names[0][1] == names[1][1])
    return records


def _snapshot(source, package, backup, *, source_pinned=False):
    with ExitStack() as pins:
        def checked(path):
            identity = _directory(path)
            if os.name == 'nt' and not (source_pinned and path == source):
                _pin(pins, path, identity)
            return identity

        parents = [checked(path) for path in _ancestors(source, package)]
        store, exports = package / 'store', package / 'exports'
        package_ids = [checked(path) for path in (package, store, exports)]
        _require(_names(package, 2) == {'store', 'exports'})
        records = _entries(store, exports)
        if _missing(source):
            return parents, package_ids, None, records
        root = checked(source)
        _require(root not in package_ids and _missing(backup))
        _require(_names(source, 1) == {'store'})
        child = checked(source / 'store')
        _require(not _names(source / 'store', 0) and not _names(exports, 0))
        _require(all(key[0] == 'store' for key in records))
        return parents, package_ids, (root, child), records


def _pin(stack, path, expected, access=0x80):
    handle, fd = stack.enter_context(files._windows_fd(path, access))
    _require(files.identity(os.fstat(fd)) == expected == _directory(path))
    return handle


def inspect_pair(shadow, packaged, *, repair=False):
    """Only an explicitly requested Windows repair can rename a directory."""
    moved = False
    try:
        _require(type(repair) is bool and (not repair or os.name == 'nt'))
        for path in (shadow, packaged):
            _require(isinstance(path, Path) and path.is_absolute()
                     and path.name == NAME and '..' not in path.parts)
            if os.name == 'nt':
                _require(len(path.drive) == 2 and path.drive[1] == ':'
                         and all(not part.endswith((' ', '.')) and ':' not in part
                                 for part in path.parts[1:]))
        _require(shadow != packaged and shadow not in packaged.parents
                 and packaged not in shadow.parents)
        backup = shadow.with_name(BACKUP)
        initial = _snapshot(shadow, packaged, backup)
        parents, package_ids, source_ids = initial[:3]
        if not repair or source_ids is None:
            _require(initial == _snapshot(shadow, packaged, backup))
            return {'status': 'clear' if source_ids is None else 'shadow'}

        with ExitStack() as pins:
            for path, expected in zip(_ancestors(shadow, packaged), parents):
                _pin(pins, path, expected)
            for path, expected in zip(
                    (packaged, packaged / 'store', packaged / 'exports'), package_ids):
                _pin(pins, path, expected)
            handle = _pin(pins, shadow, source_ids[0], 0x10080)  # DELETE + attributes
            # An open child can prevent a Windows directory rename. Recheck
            # its identity and contents at the destination before reporting success.
            _require(initial == _snapshot(shadow, packaged, backup, source_pinned=True))
            files._windows_rename(handle, backup)
            moved = True
            _require(initial == _snapshot(backup, packaged, shadow, source_pinned=True))
        return {'status': 'repaired'}
    except (OSError, ValueError, OverflowError):
        return {'status': 'blocked', 'reason': 'verify_backup' if moved else 'unsafe_or_unavailable'}


def _user_pair():
    # Require an unpackaged caller (APPMODEL_ERROR_NO_PACKAGE).
    kernel = ctypes.WinDLL('kernel32')
    length = ctypes.c_uint()
    _require(kernel.GetCurrentPackageFullName(ctypes.byref(length), None) == 15700)
    folder = ctypes.WinDLL('shell32').SHGetFolderPathW

    def known(csidl):
        buffer = ctypes.create_unicode_buffer(260)
        _require(folder(None, csidl, None, 0, buffer) == 0)
        return Path(buffer.value)

    tail = Path('Codex/web/Codex') / NAME
    cache = Path('Packages/OpenAI.Codex_2p2nqsd0c76g0/LocalCache/Roaming')
    return known(0x1a) / tail, known(0x1c) / cache / tail


def main():
    args = sys.argv[1:]
    if args not in ([], ['--repair-empty-shadow']):
        result = {'status': 'blocked', 'reason': 'invalid_arguments'}
    elif os.name != 'nt':
        result = {'status': 'unsupported'}
    else:
        try:
            result = inspect_pair(*_user_pair(), repair=bool(args))
        except (AttributeError, OSError, ValueError):
            result = {'status': 'blocked', 'reason': 'user_context_unavailable'}
    print(json.dumps(dict(result, host_checked=False)))
    return int(result['status'] in ('blocked', 'unsupported'))


if __name__ == '__main__':
    raise SystemExit(main())
