"""Scoped evidence for late Desktop metadata writeback."""
import json
import os
import re
import stat
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import UUID

from test_session_store import _file, _read_db, _unique_fields


def _check(ok):
    if not ok:
        raise ValueError("Unsafe or changed Desktop replay evidence")


def _digest(value):
    return sha256(json.dumps(value, separators=(',', ':')).encode('ascii')).hexdigest()


def _check_windows_acl(sddl, user_sid, default_owner, directory):
    owner, sep, acl = sddl.partition('D:')
    # SDDL uses short aliases. Elevated tokens can assign new objects to
    # Administrators, but membership alone must never authorize that owner.
    admins = 'S-1-5-32-544'
    principal = {'BA': admins, 'SY': 'S-1-5-18'}.get(owner[2:], owner[2:])
    _check(sep and owner.startswith('O:') and
           (principal == user_sid or principal == default_owner == admins))
    flags, first, rules = acl.partition('(')
    _check(first and re.fullmatch('(?:P|AI|AR)*', flags))
    # A shared parent must not be able to grant access by inheritance.
    _check(not directory or 'P' in flags)
    for rule in rules.split('('):
        parts = rule.rstrip(')').split(';')
        _check(len(parts) == 6 and parts[0] == 'A' and
               parts[5] in (user_sid, 'OW', 'SY', 'BA'))


def _private_windows(path, directory):
    import ctypes as c
    from ctypes import wintypes as w

    api = c.WinDLL('advapi32', use_last_error=True)
    kernel = c.WinDLL('kernel32', use_last_error=True)
    size = w.DWORD()
    token = w.HANDLE()
    sddl = w.LPWSTR()

    def token_sid(info_class):
        # TOKEN_USER and TOKEN_OWNER both start with a PSID.
        length, sid = w.DWORD(), w.LPWSTR()
        api.GetTokenInformation(token, info_class, None, 0, c.byref(length))
        _check(length.value >= c.sizeof(c.c_void_p))
        buf = c.create_string_buffer(length.value)
        _check(api.GetTokenInformation(token, info_class, buf, length, c.byref(length)))
        _check(api.ConvertSidToStringSidW(c.c_void_p.from_buffer(buf), c.byref(sid)))
        try:
            return sid.value
        finally:
            kernel.LocalFree(sid)

    _check(api.OpenProcessToken(w.HANDLE(-1), 8, c.byref(token)))
    try:
        user = token_sid(1)   # TokenUser
        owner = token_sid(4)  # TokenOwner
        # OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION
        api.GetFileSecurityW(str(path), 5, None, 0, c.byref(size))
        descriptor = c.create_string_buffer(size.value)
        _check(api.GetFileSecurityW(str(path), 5, descriptor, size, c.byref(size)))
        _check(api.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            descriptor, 1, 5, c.byref(sddl), None))
        _check_windows_acl(sddl.value, user, owner, directory)
    finally:
        kernel.CloseHandle(token)
        kernel.LocalFree(sddl)


def _stamp(path, directory=False):
    try:
        s = path.lstat()
    except FileNotFoundError:
        return None
    _check(not getattr(s, 'st_file_attributes', 0) & 0x400 and s.st_ino)
    if directory:
        _check(stat.S_ISDIR(s.st_mode))
        stamp = (s.st_dev, s.st_ino)
    else:
        _check(stat.S_ISREG(s.st_mode) and s.st_nlink == 1)
        stamp = (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns)
    if os.name == 'nt':
        _private_windows(path, directory)
    else:
        _check(s.st_uid == os.getuid() and not s.st_mode & 0o077)
    return stamp


class _Cache:
    def __init__(self, path, scope, guard):
        self.path, self.scope, self.guard = path, scope, guard
        self.entries = set()
        self.saved = _stamp(path)
        if self.saved:
            data = json.loads(path.read_bytes(), object_pairs_hook=_unique_fields)
            self.check()
            _check(isinstance(data, dict) and set(data) == {'scope', 'entries', 'checksum'})
            entries = data['entries']
            _check(isinstance(entries, list) and all(isinstance(x, str) and
                   re.fullmatch('[0-9a-f]{64}', x) for x in [data['scope'], *entries]))
            _check(data['checksum'] == _digest([data['scope'], entries]))
            if data['scope'] == scope:
                self.entries.update(entries)

    def check(self):
        self.guard()
        _check(_stamp(self.path) == self.saved)

    def matches(self, kind, uid, value):
        hit = _digest([self.scope, kind, uid, value]) in self.entries
        if hit:
            self.check()
        return hit

    def remember(self, entries):
        added = set()
        for kind, uid, value in entries:
            _check(str(UUID(uid)) == uid)
            _check((kind == 'descriptions' and isinstance(value, str)) or
                   (kind in ('project_assignments', 'migrated_pins') and value is None))
            added.add(_digest([self.scope, kind, uid, value]))
        if not added:
            return
        self.check()
        fields = sorted(self.entries | added)
        data = dict(scope=self.scope, entries=fields, checksum=_digest([self.scope, fields]))
        with NamedTemporaryFile(dir=self.path.parent, delete=False) as out:
            temp = Path(out.name)
            original = _stamp(temp)[:2]
            try:
                out.write(json.dumps(data).encode('ascii'))
                out.flush()
                os.fsync(out.fileno())
                out.close()
                ready = _stamp(temp)
                _check(ready[:2] == original)
                self.check()
                os.replace(temp, self.path)
                self.saved = ready
                self.check()
                self.entries.update(added)
            finally:
                out.close()
                if (_stamp(temp) or ())[:2] == original:
                    temp.unlink()


@contextmanager
def replay_cache(home, identity, owner, instance, private_mkdir):
    _check(len(identity) == 2 and all(type(n) is int and n >= 0 for n in identity)
           and identity[1] and re.fullmatch('[0-9a-f]{64}', owner)
           and re.fullmatch('[1-9][0-9]*/[1-9][0-9]*', instance))
    folder = home / '.codex-team-test-history'
    if _stamp(folder, True) is None:
        try:
            private_mkdir(folder)
        except FileExistsError:
            pass  # A concurrent creator still has to pass the same checks.
    root = _stamp(folder, True)
    _check(root and folder.resolve(strict=True) == folder)
    scope = _digest(['desktop-replay-v1', str(home.resolve(strict=True)), root, identity, owner, instance])
    # Only a live OS lock excludes other writers. An interrupted process must
    # not leave a permanent veto or require a stale lock to be forcibly removed.
    lock = folder / 'writer.guard'
    previous = _stamp(lock)
    flags = os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0)
    with os.fdopen(os.open(lock, flags, 0o600), 'r+b') as stream:
        token = _stamp(lock)
        opened = os.fstat(stream.fileno())
        _check(token and token[:2] == (opened.st_dev, opened.st_ino) and not opened.st_size)
        _check(previous is None or previous == token)
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)

        def guard():
            _check(_stamp(folder, True) == root and _stamp(lock) == token)

        guard()
        cache = _Cache(folder / 'history.json', scope, guard)
        yield cache
        cache.check()


def _check_log_names(home, wanted):
    # Transcripts can be restored under a different date, and UUIDs need not
    # encode time. Only inspect names within the authorized store roots.
    pending = [(home / name).resolve(strict=True) for name in ('sessions', 'archived_sessions')]
    locks = home / 'thread-writer-locks'
    try:
        info = locks.lstat()
    except FileNotFoundError:
        pass
    else:
        _check(stat.S_ISDIR(info.st_mode) and not getattr(info, 'st_file_attributes', 0) & 0x400)
        pending.append(locks)
    while pending:
        folder = pending.pop()
        _check(folder.resolve(strict=True) == folder)
        with os.scandir(folder) as items:
            for item in items:
                name = item.name.lower()
                if name.endswith(('.jsonl', '.lock')):
                    _check(not any(uid in name for uid in wanted))
                if not item.is_symlink() and not item.is_dir(follow_symlinks=False):
                    continue
                info = item.stat(follow_symlinks=False)
                if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
                    # A dangling local month junction is not evidence of a
                    # live transcript. Never enumerate its destination.
                    if os.name == 'nt':
                        target = os.readlink(item.path)
                        if target.startswith('\\\\?\\'):
                            target = target[4:]
                        _check(re.match(r'^[A-Za-z]:[\\/]', target))
                    try:
                        os.stat(item.path)
                    except FileNotFoundError:
                        continue
                    raise ValueError('Linked subdirectory in the session store')
                if stat.S_ISDIR(info.st_mode):
                    pending.append(Path(item.path))


def _known_queue_schema(db):
    # Match complete declarations so comments, partial indexes and extra
    # columns cannot impersonate the consumed-queue bookkeeping schema.
    expected = {
        'queued_items': (
            'CREATE TABLE queued_items (id TEXT PRIMARY KEY NOT NULL, thread_id TEXT NOT NULL, '
            'payload_json TEXT NOT NULL, queue_order INTEGER NOT NULL, '
            'created_at_ms INTEGER NOT NULL, updated_at_ms INTEGER NOT NULL)'
        ),
        'queued_thread_revisions': (
            'CREATE TABLE queued_thread_revisions (revision INTEGER PRIMARY KEY AUTOINCREMENT, '
            'thread_id TEXT NOT NULL UNIQUE)'
        ),
    }
    rows = db.execute("SELECT name, sql FROM sqlite_master WHERE type='table' "
                      "AND name IN ('queued_items', 'queued_thread_revisions')")
    actual = dict(rows)

    def tokens(sql):
        return re.findall(r'\w+|\S', sql.lower(), re.ASCII)

    return all(isinstance(actual.get(name), str) and actual[name].isascii()
               and tokens(actual[name]) == tokens(ddl) for name, ddl in expected.items())


def verify_replay_sources(home, ids):
    wanted = set(ids)
    if not wanted:
        return
    _check(all(str(UUID(uid)) == uid for uid in wanted))
    _check_log_names(home, wanted)

    # Check the actual thread columns in the current store as well as
    # paginated history and pending work. A cursor is not a thread reference.
    required = {'state_5.sqlite': {'thread_spawn_edges'}, 'codex.db': {'local_thread_catalog'}}
    for path in (home / 'state_5.sqlite', home / 'sqlite' / 'codex.db', home / 'sqlite' / 'codex-dev.db',
                 home / 'thread_history_1.sqlite', home / 'queue_1.sqlite'):
        if path.name not in required and _file(path) is None:
            _check(all(_file(path.with_name(path.name + suffix)) is None
                       for suffix in ('-wal', '-shm', '-journal')))
            continue
        with _read_db(path) as db:
            db.execute('PRAGMA trusted_schema=OFF')
            db.execute('PRAGMA busy_timeout=200')
            tables = {row[0].lower() for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            _check(required.get(path.name, set()) <= tables)
            for name in tables:
                table = name.replace('"', '""')
                columns = {row[1].lower() for row in db.execute(f'PRAGMA table_info("{table}")')}
                fields = columns & {'thread_id', 'parent_thread_id', 'child_thread_id', 'attached_thread_parent_id',
                                    'session_id', 'source_thread_id', 'target_thread_id', 'root_thread_id',
                                    'assigned_thread_id'}
                if name == 'thread_spawn_edges':
                    _check({'parent_thread_id', 'child_thread_id'} <= fields)
                if (name == 'queued_thread_revisions' and path.name == 'queue_1.sqlite'
                        and _known_queue_schema(db)):
                    continue
                if fields:
                    _check_columns(db, table, fields, sorted(wanted))


def _check_columns(db, table, fields, ids):
    # IN avoids scanning an entire history index once per candidate.
    for start in range(0, len(ids), 100):
        params = ids[start:start + 100]
        keys = ','.join('?' + str(i + 1) for i in range(len(params)))
        where = ' OR '.join(f'"{field}" COLLATE NOCASE IN ({keys})' for field in fields)
        _check(not db.execute(f'SELECT 1 FROM "{table}" WHERE {where} LIMIT 1', params).fetchone())
