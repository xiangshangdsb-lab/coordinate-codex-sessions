"""Verify and delete only the sessions from a sealed disposable test run.

The caller owns the run directory and holds its finish lock. Registered roots
come from fresh creation receipts. This module has no standalone delete entry.
"""

from __future__ import annotations

from contextlib import closing, contextmanager
from copy import deepcopy
from datetime import datetime
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
from tempfile import NamedTemporaryFile
import time
from uuid import UUID


class Hold(ValueError):
    """A required deletion or verification check could not be established."""


class LingeringWriterMarker(Hold):
    """A verified terminal source still has a writer marker before dispatch."""


class _CheckpointError(Exception):
    """Stop the batch if recovery evidence cannot be recorded."""


CHECK_ERRORS = (OSError, ValueError, KeyError, TypeError, OverflowError, RuntimeError, sqlite3.Error)
PIN_KEYS = ('pinned', 'is_pinned', 'pinned_at')


def _uuid(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise Hold('expected a canonical UUID')
    return value


def _lexical(value):
    path = os.fspath(value)
    if os.name == 'nt':
        if path.startswith('\\\\?\\UNC\\'):
            path = '\\\\' + path[8:]
        elif path.startswith('\\\\?\\'):
            path = path[4:]
    path = Path(path)
    if not path.is_absolute():
        raise Hold(f'expected an absolute path: {path}')
    if '..' in path.parts:
        raise Hold(f'unexpected parent component: {path}')
    return path


def _absolute(value):
    return _lexical(value).resolve()


def _file(path):
    if path.resolve() != path:
        raise Hold(f'linked storage path: {path}')
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise Hold(f'expected an ordinary file: {path}')
    return info


@contextmanager
def _read_db(path):
    if _file(path) is None:
        raise Hold(f'database unavailable: {path}')
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute('BEGIN')
        yield db


def _save(path, value):
    with NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                            prefix='.session-store-', delete=False) as stream:
        temporary = Path(stream.name)
    try:
        with temporary.open('w', encoding='utf-8') as stream:
            json.dump(value, stream, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _row(db, thread_id):
    row = db.execute('SELECT * FROM threads WHERE id = ?', (thread_id,)).fetchone()
    return dict(row) if row is not None else None


def _edges(db, thread_id, *, parents=False):
    left, right = ('child', 'parent') if parents else ('parent', 'child')
    rows = db.execute(f'SELECT {right}_thread_id, status FROM thread_spawn_edges '
                      f'WHERE {left}_thread_id = ?', (thread_id,))
    result = {}
    for other_id, status in rows:
        other_id = _uuid(other_id)
        if other_id in result or not isinstance(status, str) or not status:
            raise Hold(f'ambiguous spawn edge {thread_id} / {other_id}')
        result[other_id] = status
    return result


def _protected(db):
    current = os.environ.get('CODEX_THREAD_ID')
    waiting = [_uuid(current)] if current else []
    protected = set()
    while waiting:
        thread_id = waiting.pop()
        if thread_id not in protected:
            protected.add(thread_id)
            waiting.extend(_edges(db, thread_id, parents=True))
    return protected


def _paths(home, path, thread_id):
    # A Codex store root can be a user-configured junction. Trust that root only.
    logical = (home / 'sessions', home / 'archived_sessions')
    live, archive = (root.resolve() for root in logical)
    path = _lexical(path)
    for alias, physical in zip(logical, (live, archive)):
        if alias in path.parents:
            path = physical / path.relative_to(alias)
            break
    if not (live in path.parents or archive in path.parents) or path.resolve() != path:
        raise Hold(f'rollout outside the session stores or linked below the root: {path}')
    match = re.fullmatch(r'rollout-(\d{4})-(\d{2})-(\d{2})T[^/]+-' + thread_id + r'\.jsonl', path.name)
    if match is None:
        raise Hold(f'unsupported rollout name for {thread_id}: {path}')
    return list(dict.fromkeys((path, live.joinpath(*match.groups(), path.name), archive / path.name)))


def _at(value):
    stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if stamp.tzinfo is None:
        raise Hold('rollout timestamp is missing a timezone')
    return stamp.timestamp()


def _transcript(path, thread_id, parent, workspace, started, ended, *, unused=None):
    digest = sha256()
    pending, finished = {}, set()
    creation = provenance = terminal = None
    trailing_work = False
    with path.open('rb') as stream:
        before = os.fstat(stream.fileno())
        for index, line in enumerate(stream):
            digest.update(line)
            event = json.loads(line, object_pairs_hook=_unique_fields if unused else None)
            timestamp = _at(event['timestamp'])
            if not started <= timestamp <= ended:
                raise Hold('rollout contains activity outside the sealed test interval')
            if index == 0 and event['type'] != 'session_meta':
                raise Hold('rollout is missing its initial session_meta')
            if event['type'] == 'session_meta':
                meta = event['payload']
                created = _at(meta['timestamp'])
                if (meta['id'] != thread_id or _absolute(meta['cwd']) != workspace
                        or not started <= created <= ended):
                    raise Hold('session_meta id, cwd, or creation time does not match the test')
                source = meta['source']
                if not source or not isinstance(source, (str, dict)):
                    raise Hold('session_meta has no supported source')
                origin = parent if parent is not None else source
                if index and (created != creation or origin != provenance):
                    raise Hold('repeated session_meta has different ownership')
                creation, provenance = created, origin
                subagent = source.get('subagent') if isinstance(source, dict) else None
                if parent is None:
                    if isinstance(source, dict) and 'subagent' in source:
                        raise Hold('registered root has native subagent provenance')
                elif (not isinstance(subagent, dict)
                      or not isinstance(subagent.get('thread_spawn'), dict)
                      or subagent['thread_spawn'].get('parent_thread_id') != parent):
                    raise Hold('session_meta does not confirm the native spawn parent')
                continue
            if terminal is not None and event['type'] in ('response_item', 'turn_context'):
                trailing_work = True
            if event['type'] != 'event_msg':
                continue
            payload = event['payload']
            kind = payload['type']
            if terminal is not None and kind in ('user_message', 'agent_message'):
                trailing_work = True
            if kind not in ('task_started', 'task_complete', 'turn_aborted'):
                continue
            turn_id = payload.get('turn_id')
            if not isinstance(turn_id, str) or not turn_id:
                raise Hold('task event is missing a turn ID')
            if kind == 'task_started':
                if turn_id in pending or turn_id in finished:
                    raise Hold('rollout contains a repeated task start')
                if timestamp < creation:
                    raise Hold('task start precedes session creation')
                pending[turn_id] = timestamp
            else:
                if turn_id not in pending:
                    raise Hold('terminal task event has no matching start')
                if timestamp < pending.pop(turn_id):
                    raise Hold('terminal event precedes its task start')
                finished.add(turn_id)
                terminal = {'turn_id': turn_id, 'event': kind, 'at': timestamp}
                trailing_work = False
    after = _file(path)
    if after is None or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
            after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
        raise Hold('rollout changed during verification')
    if unused and creation is not None and index == 0 and provenance in ('cli', 'vscode'):
        return {'sha256': digest.hexdigest(), 'created': creation, 'unused': unused}
    if pending or terminal is None or trailing_work:
        raise Hold('rollout has work without a verified terminal state')
    return {'sha256': digest.hexdigest(), 'created': creation, 'terminal': terminal}


def _source(home, workspace, thread_id, parent, row, paths, started, ended, *, frozen=False, allow_unused=False):
    if _absolute(row['cwd']) != workspace:
        raise Hold('state cwd differs from the bound fixture')
    if not math.floor(started) <= row['created_at'] <= math.floor(ended):
        raise Hold('state creation time is outside the test interval')
    path = _paths(home, row['rollout_path'], thread_id)[0]
    archived_move = frozen and path != paths[0] and path == (home / 'archived_sessions').resolve() / path.name
    update_limit = time.time() if archived_move else ended
    for name, scale, limit in (('created_at_ms', 1000, ended), ('updated_at', 1, update_limit),
                               ('updated_at_ms', 1000, update_limit)):
        if row.get(name) is not None and not math.floor(started * scale) <= row[name] <= math.floor(limit * scale):
            raise Hold(f'{name} is outside the verified interval')
    present = [candidate for candidate in paths if _file(candidate) is not None]
    if present != [path]:
        raise Hold('state does not point to the sole verified active or archived rollout')
    title = _title(row)
    unused = (allow_unused and parent is None and path == paths[0]
              and (home / 'sessions').resolve() in path.parents
              and _tagged(thread_id, title) and row.get('first_user_message') == ''
              and all(type(row.get(k)) is int and row[k] == 0
                      for k in ('archived', 'has_user_event', 'tokens_used')))
    return _transcript(path, thread_id, parent, workspace, started, ended,
                       unused=title if unused else None)


def _tagged(thread_id, title):
    prefix = f'[CT:{thread_id}] '
    return isinstance(title, str) and title.startswith(prefix) and bool(title[len(prefix):].strip())


def _title(row):
    return next((row[k] for k in ('name', 'title') if isinstance(row.get(k), str) and row[k]), None)


def _capture(state, home, workspace, root, started, ended, *, freeze_edges=None, desktop=False):
    tree, parents, waiting = {}, {}, [(root, None)]
    with _read_db(state) as db:
        protected = _protected(db)
        # Freeze the complete edge snapshot before a shared rollout file can block.
        while waiting:
            thread_id, parent = waiting.pop()
            if thread_id in parents or thread_id in protected:
                raise Hold('repeated or protected thread in the spawn tree')
            if set(_edges(db, thread_id, parents=True)) != ({parent} if parent else set()):
                raise Hold('state does not confirm the expected spawn parent')
            parents[thread_id] = parent
            waiting.extend((child, thread_id) for child in _edges(db, thread_id))
        if freeze_edges is not None:
            freeze_edges(parents)
        for thread_id, parent in parents.items():
            try:
                row = _row(db, thread_id)
                if row is None:
                    raise Hold('no state row for the fresh creation')
                paths = _paths(home, row['rollout_path'], thread_id)
                evidence = _source(home, workspace, thread_id, parent, row, paths, started, ended,
                                   allow_unused=desktop and len(parents) == 1)
                tree[thread_id] = {'parent': parent, 'paths': list(map(str, paths)), 'evidence': evidence}
                if title := _title(row):
                    tree[thread_id].update(title=title, title_source='state')
            except CHECK_ERRORS as error:
                return tree, (thread_id, str(error), parent, parents)
    return tree, None


def _check_edges(db, thread_id, tree, present):
    parent = tree[thread_id]['parent']
    expected = {parent} if parent else set()
    parents = set(_edges(db, thread_id, parents=True))
    if parents != (expected if present else set()):
        raise Hold('spawn parent differs from the frozen tree')
    children = _edges(db, thread_id)
    for child in children:
        if child not in tree or tree[child]['parent'] != thread_id:
            raise Hold(f'child outside the frozen ownership tree: {child}')
    if thread_id in _protected(db):
        raise Hold('thread is the current coordinator or one of its ancestors')
    return children


def _catalog_columns(db, table):
    if sqlite3.sqlite_version_info < (3, 37, 0):
        # Without table_list, a virtual table's shadow tables look like ordinary tables.
        query = """
            SELECT 1 FROM main.sqlite_master WHERE name=? AND type='table' AND rootpage>0
              AND NOT EXISTS (SELECT 1 FROM main.sqlite_master
                              WHERE type='table' AND coalesce(rootpage, 0)<=0)
        """
    else:
        query = "SELECT 1 FROM pragma_table_list WHERE schema='main' AND name=? AND type='table'"
    if not db.execute(query, (table,)).fetchone():
        raise Hold(f'unsupported Desktop table: {table}')
    return {col['name']: col['pk'] for col in db.execute(f'PRAGMA main.table_info({table})')}


def _catalog_row(db, thread_id, workspace, proof):
    columns = _catalog_columns(db, 'local_thread_catalog')
    if (not {'host_id', 'thread_id', 'cwd'} <= columns.keys()
            or {name for name, pk in columns.items() if pk} != {'host_id', 'thread_id'}):
        raise Hold('unsupported Desktop local_thread_catalog identity')
    fields = ['cwd', *(key for key in ('display_title', *PIN_KEYS) if key in columns)]
    row = db.execute(f"SELECT {', '.join(fields)} FROM main.local_thread_catalog "
                     "WHERE host_id COLLATE BINARY='local' AND thread_id COLLATE BINARY=?",
                     (thread_id,)).fetchone()
    if row is None:
        return {}
    row = dict(row)
    if _absolute(row['cwd']) != workspace:
        raise Hold('Desktop local catalog cwd differs from the bound fixture')
    title = proof.get('title')
    if not isinstance(title, str) or not title:
        raise Hold('no sealed title for the Desktop local catalog')
    display = row.get('display_title')
    if display != title and not (proof.get('title_source') == 'state' and len(title) > 80
                                 and display == title[:79] + '\u2026'):
        raise Hold('Desktop local catalog title differs from the recorded title')
    return row


def _catalog_write_guard(db, thread_id):
    trigger = db.execute("SELECT 1 FROM main.sqlite_master WHERE type='trigger' "
                         "AND tbl_name='local_thread_catalog' COLLATE NOCASE").fetchone()
    cascade = db.execute("""
        SELECT 1 FROM main.sqlite_master AS t, pragma_foreign_key_list(t.name, 'main') AS fk
        WHERE t.type='table' AND t.rootpage>0
          AND fk."table"='local_thread_catalog' COLLATE NOCASE
          AND fk.on_delete NOT IN ('RESTRICT','NO ACTION') LIMIT 1
    """).fetchone()
    if trigger or cascade:
        raise Hold('Desktop catalog deletion has an unverified trigger or foreign-key action')
    for table, fields in (('local_thread_catalog_scan_checkpoints', {'host_id', 'checkpoint', 'failed_at'}),
                          ('local_thread_catalog_scan_entries', {'host_id', 'thread_id', 'removed'})):
        if not fields <= _catalog_columns(db, table).keys():
            raise Hold(f'unsupported Desktop scan schema: {table}')
    checkpoint = db.execute("SELECT 1 FROM local_thread_catalog_scan_checkpoints "
                            "WHERE host_id COLLATE BINARY='local' LIMIT 1").fetchone()
    entry = db.execute("SELECT 1 FROM local_thread_catalog_scan_entries WHERE host_id COLLATE BINARY='local' "
                       "AND thread_id COLLATE BINARY=? LIMIT 1", (thread_id,)).fetchone()
    if checkpoint or entry:
        raise Hold('Desktop has an outstanding local scan or a scan entry for this thread')


def _local_unpinned(state_row, catalog_row):
    verified = False
    for row in (state_row, catalog_row):
        for key in PIN_KEYS:
            if key in row:
                value = row[key]
                if value:
                    raise Hold('thread is pinned in local state')
                if value == 0 or (key == 'pinned_at' and value is None):
                    verified = True
    return verified


def _check_pins(home, thread_id, state_row, catalog_row, guard):
    verified = _local_unpinned(state_row, catalog_row)
    guard()
    check_preference_pins(home, (thread_id,), verified)
    guard()


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate JSON field in Desktop data")
    return fields


def desktop_pin_identity(home):
    path = home / '.codex-global-state.sqlite'
    identity = None
    for suffix in ('', '-wal', '-shm', '-journal'):
        part = path.with_name(path.name + suffix)
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or part.resolve() != part or not info.st_ino):
            raise Hold('unsafe Desktop preference file')
        if suffix and identity is None:
            raise Hold('orphan Desktop preference sidecar')
        if not suffix:
            identity = [info.st_dev, info.st_ino]
    return identity


def check_pin_identity(record, current):
    if 'desktop_pin_identity' in record:
        expected = record['desktop_pin_identity']
        if (not isinstance(expected, list) or len(expected) != 2
                or any(type(part) is not int for part in expected) or expected != current):
            raise Hold('Desktop preference database changed or disappeared')


def _pin_guard(home, store, saved, initial):
    def guard():
        current = desktop_pin_identity(home)
        if initial is not None and initial != current:
            raise Hold('Desktop preference database differs from the launch record')
        check_pin_identity(saved, current)
        # Older receipts and first-time Desktop users may acquire a database
        # during the test. Bind its first observed identity before any action.
        if 'desktop_pin_identity' not in saved and current is not None:
            saved['desktop_pin_identity'] = current
            _save(store, saved)
    return guard


def _check_list(ids, roots):
    if not isinstance(ids, list) or not all(isinstance(value, str) for value in ids):
        raise Hold('unsupported Desktop pin list')
    if not roots.isdisjoint(value.lower() for value in ids):
        raise Hold('thread is pinned in Desktop preferences')


def _sqlite_pins(path, roots):
    # A scoped order can veto an action. Only the global membership list
    # provides positive clearance in the absence of other supported evidence.
    for attempt in range(4):
        if attempt:
            time.sleep(0.05 * attempt)
        with _read_db(path) as db:
            db.execute('PRAGMA trusted_schema=OFF')
            version = db.execute('PRAGMA data_version').fetchone()[0]
            schema = db.execute("SELECT sql FROM main.sqlite_master WHERE type='table' AND name='settings'").fetchone()
            columns = [(r['name'], r['type'].upper(), r['notnull'], r['pk'], r['hidden'])
                       for r in db.execute('PRAGMA main.table_xinfo(settings)')]
            if (not schema or not re.search(r'\bWITHOUT\s+ROWID\s*$', schema[0], re.I)
                    or columns != [('scope', 'TEXT', 1, 1, 0), ('key', 'TEXT', 1, 2, 0),
                                   ('value', 'TEXT', 1, 0, 0)]):
                raise Hold('unsupported Desktop settings schema')
            global_list = False
            for scope, key, value in db.execute(
                    "SELECT scope,key,value FROM main.settings WHERE key COLLATE NOCASE IN (?,?)",
                    ('pinned-thread-ids', 'app-server-pinned-thread-order-v1')):
                if not isinstance(scope, str) or not isinstance(value, str):
                    raise Hold('unsupported Desktop pin encoding')
                _check_list(json.loads(value), roots)
                if scope == 'global' and key == 'pinned-thread-ids':
                    global_list = True
            db.rollback()
            if db.execute('PRAGMA data_version').fetchone()[0] == version:
                return global_list
    raise Hold('Desktop preferences kept changing during verification')


def check_preference_pins(home, roots, verified):
    """Apply the same pin and ambiguity checks before deletion and UI handoff."""
    roots = {value.lower() for value in roots}
    identity = desktop_pin_identity(home)
    path = home / '.codex-global-state.json'
    if _file(path) is not None:
        data = json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=_unique_fields)
        if not isinstance(data, dict):
            raise Hold('unsupported Desktop preferences')
        for group in (data, data.get('electron-persisted-atom-state', {})):
            if not isinstance(group, dict):
                raise Hold('unsupported Desktop pin preferences')
            if 'pinned-thread-ids' not in group:
                continue
            _check_list(group['pinned-thread-ids'], roots)
            verified = True
    if identity is not None:
        verified = _sqlite_pins(home / '.codex-global-state.sqlite', roots) or verified
    if desktop_pin_identity(home) != identity:
        raise Hold('Desktop preferences changed during verification')
    if not verified:
        raise Hold('no supported local pin state could be verified')


def _locks(home, thread_id, paths):
    writer = home / 'thread-writer-locks' / f'{thread_id}.lock'
    return [writer, *dict.fromkeys(lock for path in paths for lock in (
        path.with_name(path.name + '.lock'), path.with_suffix('.lock')))]


def _owners(paths):
    if os.name != 'nt':
        return {'status': 'unsupported_platform'}
    import ctypes as ct
    from ctypes import wintypes as wt

    class Process(ct.Structure):
        _fields_ = [('pid', wt.DWORD), ('started', wt.FILETIME)]

    class Info(ct.Structure):
        _fields_ = [('process', Process), ('app', wt.WCHAR * 256), ('service', wt.WCHAR * 64),
                    ('type', ct.c_int), ('status', wt.ULONG), ('session', wt.DWORD),
                    ('restartable', wt.BOOL)]

    try:
        rm = ct.WinDLL('rstrtmgr')
        handle, key = wt.DWORD(), ct.create_unicode_buffer(33)
        error = rm.RmStartSession(ct.byref(handle), 0, key)
        if error:
            return {'status': 'unavailable', 'winerror': error}
        try:
            names = (ct.c_wchar_p * len(paths))(*map(str, paths))
            error = rm.RmRegisterResources(handle, len(names), names, 0, None, 0, None)
            if error:
                return {'status': 'unavailable', 'winerror': error}
            needed, count, reasons = wt.UINT(), wt.UINT(), wt.DWORD()
            error = rm.RmGetList(handle, ct.byref(needed), ct.byref(count), None, ct.byref(reasons))
            if error == 0:
                return {'status': 'no_owner_reported', 'pids': []}
            for attempt in range(3):
                if error != 234 or not needed.value:
                    return {'status': 'unavailable', 'winerror': error}
                count.value = needed.value + 2
                rows = (Info * count.value)()
                error = rm.RmGetList(handle, ct.byref(needed), ct.byref(count), rows, ct.byref(reasons))
                if error == 0:
                    break
            else:
                return {'status': 'unavailable', 'winerror': error}
            pids = sorted({row.process.pid for row in rows[:count.value]})
            return {'status': 'owner_reported' if pids else 'no_owner_reported', 'pids': pids}
        finally:
            rm.RmEndSession(handle)
    except (OSError, AttributeError):
        return {'status': 'unavailable'}


def _withdraw_intent(intent):
    try:
        intent.unlink(missing_ok=True)
    except OSError:
        # A sharing violation can leave the old grant readable on the next finish.
        _save(intent.with_suffix('.cancelled'), True)
        raise


def _mark_reappearance(intent):
    revoked = intent.with_suffix('.revoked')
    try:
        intent.replace(revoked)
    except OSError:
        # The grant may be missing or locked. Persist the observation independently.
        _save(revoked, True)


def _remaining_resources(resources, proof, intent, *, require_absent=False):
    remaining = []
    for path in resources:
        if (require_absent or proof.get('confirmed_absent')) and str(path) in proof['paths']:
            try:
                path.lstat()
            except FileNotFoundError:
                if path.resolve() == path:
                    continue
            _mark_reappearance(intent)
            raise Hold(f'rollout path reappeared or changed after verified cleanup: {path}')
        if _file(path) is not None:
            remaining.append(path)
    return remaining


def _absent_source(state, thread_id, tree, inspect_resources, result, intent):
    with _read_db(state) as db:
        if _row(db, thread_id) is not None:
            _mark_reappearance(intent)
            raise Hold('source reappeared during orphan verification')
        if _check_edges(db, thread_id, tree, False):
            raise Hold('thread source or spawn edges still present')
        # An absent row cannot be pinned in a supported state pin column.
        pins = {col['name']: False for col in db.execute('PRAGMA table_info(threads)')
                if col['name'] in PIN_KEYS}
    remaining = inspect_resources()
    if remaining:
        result['lock_owners'] = _owners(remaining)
        raise Hold(f'state row gone but rollout or writer lock remains: {remaining}')
    return pins


def _repair_catalog(path, home, workspace, thread_id, proof, result, check_absent, guard, sidebar_targets=()):
    info = _file(path)
    if info is None or info.st_nlink != 1:
        raise Hold('Desktop database is missing or linked')
    with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=1)) as db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA trusted_schema=OFF')
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('BEGIN IMMEDIATE')
        # Keep the all-host collision check and deletion under the same writer lock.
        for uid in sidebar_targets:
            matches = db.execute(
                "SELECT host_id, thread_id FROM main.local_thread_catalog "
                "WHERE thread_id = ? COLLATE NOCASE OR instr(lower(display_title), ?)",
                (uid, f'[ct:{uid}]'))
            if any(tuple(match) != ('local', uid) for match in matches):
                raise Hold('conflicting Desktop catalog identity during sidebar repair')
        row = _catalog_row(db, thread_id, workspace, proof)
        if row:
            _catalog_write_guard(db, thread_id)
            pins = check_absent()
            _check_pins(home, thread_id, pins, row, guard)
            changed = db.execute("DELETE FROM main.local_thread_catalog WHERE host_id COLLATE BINARY='local' "
                                 "AND thread_id COLLATE BINARY=? AND cwd COLLATE BINARY=?", (thread_id, row['cwd']))
            if changed.rowcount != 1 or db.total_changes != 1:
                raise Hold('Desktop catalog repair did not change exactly one row')
            pins = check_absent()
            _check_pins(home, thread_id, pins, row, guard)
        db.commit()
    with _read_db(path) as db:
        if _catalog_row(db, thread_id, workspace, proof):
            raise Hold('local Desktop catalog row present after repair')
    check_absent()
    result['catalog'].update(present=False, repaired=bool(row))


def _verify(state, home, workspace, thread_id, tree, started, ended, result, intent, *,
            desktop_catalog, record_flag, guard, allow_unused=False, repair=False, allow_marker_wait=False, expected_row=None, recovering=False,
            sidebar_targets=(), expected_marker=None, marker_history=None):
    if result.pop('existing_lock_markers', None):
        result.pop('lock_owners', None)
    proof = tree[thread_id]
    paths = [Path(path) for path in proof['paths']]
    try:
        if not paths or paths != _paths(home, paths[0], _uuid(thread_id)):
            raise Hold('snapshot does not identify the rollout paths for this UUID')
    except Hold:
        if proof.get('confirmed_absent') or (recovering and _file(intent) is not None):
            _mark_reappearance(intent)
        raise
    if proof.get('confirmed_absent'):
        # Observe a returning rollout even if a later catalog or edge check fails.
        _remaining_resources(paths, proof, intent)
    locks = _locks(home, thread_id, paths)
    resources = paths + locks
    result.update(paths=list(map(str, paths)), writer_lock_paths=list(map(str, locks)))
    with _read_db(state) as db:
        row = _row(db, thread_id)
        if expected_row is not None:
            # Keep the newly published intent only for this verified dispatch.
            if row != expected_row:
                raise Hold('source state changed before dispatch')
        else:
            cancelled = intent.with_suffix('.cancelled')
            if _file(cancelled) is not None:
                # Retire the stale grant before allowing a fresh, verified dispatch.
                intent.unlink(missing_ok=True)
                cancelled.unlink()
            revoked = intent.with_suffix('.revoked')
            if _file(revoked) is not None:
                record_flag(proof, 'uncertain_dispatch')
            if recovering and row is None and _file(intent) is not None:
                # A missing first absence checkpoint cannot make a returning
                # transcript safe to ignore. A lock alone can still be retried.
                _remaining_resources(paths, proof, intent, require_absent=True)
            if row is not None or proof.get('uncertain_dispatch'):
                if recovering and row is not None and not proof.get('confirmed_absent') and _file(intent) is not None:
                    _mark_reappearance(intent)
                    record_flag(proof, 'uncertain_dispatch')
                _withdraw_intent(intent)
        _check_edges(db, thread_id, tree, row is not None)
    evidence = proof['evidence']
    unused = 'unused' in evidence
    if unused and (not allow_unused or proof['parent'] is not None or len(tree) != 1
                   or 'terminal' in evidence or proof.get('title_source') != 'state'
                   or not _tagged(thread_id, evidence['unused']) or evidence['unused'] != proof.get('title')):
        raise Hold('invalid unused Desktop root evidence')
    if row is not None:
        if proof.get('confirmed_absent'):
            raise Hold('source row reappeared after verified cleanup')
        if proof.get('uncertain_dispatch'):
            raise Hold('live source follows an unconfirmed deletion attempt')
        if _source(home, workspace, thread_id, proof['parent'], row, paths, started, ended,
                   frozen=True, allow_unused=unused) != evidence:
            raise Hold('rollout evidence differs from the sealed snapshot')
        if _title(row) != proof.get('title'):
            raise Hold('thread title differs from the recorded title')
        if proof.get('title'):
            # A matching live source can establish title provenance for an older receipt.
            proof['title_source'] = 'state'
    else:
        if unused:
            if _file(intent) is None or json.loads(intent.read_text(encoding='utf-8')) != evidence['sha256']:
                raise Hold('unused root disappeared without a matching deletion attempt')
        else:
            terminal = evidence['terminal']
            if (terminal['event'] not in ('task_complete', 'turn_aborted') or not terminal['turn_id']
                    or not started <= terminal['at'] <= ended):
                raise Hold('missing sealed ownership evidence for the absent source')
        if (not re.fullmatch('[0-9a-f]{64}', evidence['sha256'])
                or not started <= evidence['created'] <= ended):
            raise Hold('missing sealed ownership evidence for the absent source')
    path = desktop_catalog()
    catalog_row = {}
    catalog_pins = {}
    if path is None:
        result['catalog'] = {'status': 'not_applicable'}
    else:
        with _read_db(path) as db:
            catalog_row = _catalog_row(db, thread_id, workspace, proof)
            repaired = result.get('catalog', {}).get('repaired', False)
            result['catalog'] = {'database': str(path), 'uuid_column': 'thread_id', 'host_id': 'local',
                                 'present': bool(catalog_row)}
            if repaired and not catalog_row:
                result['catalog']['repaired'] = True
            if row is None and catalog_row:
                _catalog_write_guard(db, thread_id)
            if row is None and not catalog_row:
                # A missing row can only establish unpinned if the schema supports a pin field.
                catalog_pins = dict.fromkeys(_catalog_columns(db, 'local_thread_catalog').keys() & set(PIN_KEYS), False)
    if row is None:
        def inspect_resources():
            rollouts = _remaining_resources(paths, proof, intent,
                                           require_absent=recovering and _file(intent) is not None)
            if not rollouts:
                # A later marker or pin check cannot undo the observed disappearance.
                record_flag(proof, 'confirmed_absent')
            return rollouts + _remaining_resources(locks, proof, intent)

        def check_absent():
            return _absent_source(state, thread_id, tree, inspect_resources, result, intent)

        pins = check_absent()
        _check_pins(home, thread_id, pins, catalog_row or catalog_pins, guard)
        if catalog_row:
            if _file(intent) is None or json.loads(intent.read_text(encoding='utf-8')) != evidence['sha256']:
                raise Hold('orphan repair needs a verified deletion attempt for this transcript')
            if repair:
                _repair_catalog(path, home, workspace, thread_id, proof, result, check_absent, guard, sidebar_targets)
        return None
    _check_pins(home, thread_id, row, catalog_row, guard)
    observed = {p: info for p in resources if (info := _file(p)) is not None}
    existing = list(observed)
    if [p for p in existing if p in paths] != [_absolute(row['rollout_path'])]:
        raise Hold('verified rollout moved or disappeared during live inspection')
    markers = [p for p in existing if p in locks]
    if marker_history is not None and markers:
        # Bind the first observation before the owner probe or any wait. A
        # replacement permanently disqualifies recovery during this finish.
        identity = _marker_identity(observed[locks[0]]) if markers == locks[:1] else None
        if marker_history.setdefault(thread_id, identity) != identity:
            marker_history[thread_id] = None
    owners = _owners(existing)
    if markers:
        result['existing_lock_markers'] = list(map(str, markers))
    result['lock_owners'] = owners
    if owners['status'] == 'owner_reported' or owners.get('pids'):
        raise Hold('rollout or writer lock has a verified owner')
    if owners['status'] != 'no_owner_reported' and not (
            os.name != 'nt' and owners['status'] == 'unsupported_platform'):
        raise Hold('could not verify Windows lock owners for this target')
    if expected_marker is not None:
        if markers != [expected_marker] or owners != {'status': 'no_owner_reported', 'pids': []}:
            raise Hold('unverified native leaf writer marker')
        return row
    if markers:
        if allow_marker_wait:
            raise LingeringWriterMarker(f'writer lock marker remains for {thread_id}')
        raise Hold('writer lock remains after the deletion attempt')
    return row


def revoke_returned_sources(directory, thread_ids):
    """Invalidate old deletion intents when a sidebar snapshot sees live state."""
    for thread_id in thread_ids:
        _mark_reappearance(directory / f'delete-{_uuid(thread_id)}.json')


def recheck_deleted_target(directory, binding, targets, thread_id, *, repair=False, pin_identity=None):
    """Revalidate a confirmed deletion without a dispatch path during UI handoff."""
    home = Path(binding['home'])
    tree = targets[thread_id]
    proof = tree[thread_id]
    intent = directory / f'delete-{_uuid(thread_id)}.json'
    if (proof.get('confirmed_absent') is not True or proof.get('uncertain_dispatch')
            or _file(intent.with_suffix('.cancelled')) or _file(intent.with_suffix('.revoked'))):
        raise Hold('invalid deletion evidence for sidebar verification')

    def confirm_only(existing, key):
        if key != 'confirmed_absent' or existing.get(key) is not True:
            raise Hold('unconfirmed deletion evidence for sidebar verification')

    def guard():
        # Sidebar verification never creates a new cleanup authorization.
        if desktop_pin_identity(home) != pin_identity:
            raise Hold('Desktop preference database changed during sidebar verification')

    result = {}
    guard()
    _verify(home / 'state_5.sqlite', home, Path(binding['workspace']), thread_id, tree,
            binding['started'], binding['ended'], result, intent,
            desktop_catalog=lambda: home / 'sqlite' / 'codex.db', record_flag=confirm_only, guard=guard,
            allow_unused=thread_id in binding['roots'], repair=repair, sidebar_targets=targets)
    return result['catalog']


def _confirm_unused(executable, workspace, thread_id, title):
    try:
        from peer_rpc import PeerRPC

        with PeerRPC(workspace, codex=executable, team_members=True, inherit_permissions=True,
                     register_v1_roots=False, deadline=time.monotonic() + 15) as rpc:
            thread = rpc._request('thread/read', {'threadId': thread_id, 'includeTurns': True})['thread']
            page = rpc._request('thread/turns/list', {'threadId': thread_id, 'limit': 1})
        if (thread['id'] == thread_id and _absolute(thread['cwd']) == workspace
                and thread['name'] == title and _tagged(thread_id, title)
                and thread['parentThreadId'] is None and thread['status']['type'] == 'notLoaded'
                and thread['turns'] == [] and page['data'] == [] and page['nextCursor'] is None):
            return
    except Exception as error:
        raise Hold(f'cannot confirm unused Desktop root: {error}') from error
    raise Hold('host does not confirm an unused Desktop root')


def _windows_leaf_recovery():
    return os.name == 'nt'


def _confirm_idle_leaf(executable, workspace, thread_id, parent, turn_id):
    def completed(turns):
        if not isinstance(turns, list) or not turns or len(turns) > 100:
            raise Hold('missing or oversized turn history')
        ids = [_uuid(turn['id']) for turn in turns if turn['status'] == 'completed']
        if len(set(ids)) != len(turns):
            raise Hold('incomplete or duplicate turns')
        return ids

    try:
        from peer_rpc import PeerRPC

        with PeerRPC(workspace, codex=executable, team_members=True, inherit_permissions=True,
                     register_v1_roots=False, deadline=time.monotonic() + 15) as rpc:
            thread = rpc._request('thread/read', {'threadId': thread_id, 'includeTurns': True})['thread']
            page = rpc._request('thread/turns/list', {'threadId': thread_id, 'limit': 100})
        history = completed(thread['turns'])
        if (thread['id'] == thread_id and thread['parentThreadId'] == parent
                and _absolute(thread['cwd']) == workspace and thread['ephemeral'] is False
                and thread['status']['type'] == 'notLoaded' and history[-1] == turn_id
                and page['nextCursor'] is None and completed(page['data']) == history[::-1]):
            return
    except Exception as error:
        raise Hold(f'cannot confirm idle native leaf: {error}') from error
    raise Hold('host does not confirm the sealed native leaf history')


def _marker_identity(info):
    if (info is None or info.st_size or info.st_nlink != 1 or not info.st_ino
            or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        return None
    return info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns


def _delete_cli(workspace, env):
    def outside_workspace(path):
        return path != workspace and workspace not in path.parents

    explicit = env.get('COORDINATE_CODEX_BIN')
    if explicit:
        candidates = [_absolute(explicit)]
    else:
        # Use the launching environment's absolute PATH entries, outside the fixture.
        folders = (p.resolve() for p in map(Path, os.get_exec_path(env)) if p.is_absolute())
        candidates = [folder / name for folder in folders if outside_workspace(folder)
                      for name in (('codex.exe', 'codex.cmd', 'codex.bat') if os.name == 'nt' else ('codex',))]
    for candidate in candidates:
        executable = candidate.resolve()
        if outside_workspace(executable) and executable.is_file() and os.access(executable, os.X_OK):
            return executable
    raise Hold('Codex CLI unavailable outside the fixture; check the launching PATH or COORDINATE_CODEX_BIN')


def _delete_leaf(state, home, workspace, thread_id, tree, results, intent, *, verify, cli_only, guard, desktop_catalog):
    result = results[thread_id]
    with _read_db(state) as db:
        present = _row(db, thread_id) is not None
        if present:
            _withdraw_intent(intent)
    env = dict(os.environ, CODEX_HOME=str(home))
    if cli_only:
        env['CODEX_SQLITE_HOME'] = str(home)
    executable = _delete_cli(workspace, env) if present else None

    def verify_node(node, expected=None):
        try:
            row = verify(tree, node, repair=node == thread_id and expected is None,
                         allow_marker_wait=True, expected_row=expected)
            if row is None and node != thread_id:
                raise Hold('ancestor is missing immediately before deletion')
            return row
        except LingeringWriterMarker:
            raise
        except CHECK_ERRORS as error:
            if node == thread_id:
                raise
            results[node]['reason'] = str(error)
            raise Hold(f'ancestor {node} failed verification: {error}') from error

    row = verify_node(thread_id)
    if row is None:
        return
    if executable is None:
        raise Hold('source appeared during orphan verification')
    paths = [Path(path) for path in result['paths'] + result['writer_lock_paths']]
    command = [str(executable), 'delete', '--force', thread_id]
    # Recheck each owner whose activity could invalidate this leaf's handoff.
    checked = {thread_id: row}
    parent = tree[thread_id]['parent']
    while parent is not None:
        checked[parent] = verify_node(parent)
        parent = tree[parent]['parent']
    # Publishing the intent can block while the user or a writer changes the tree.
    try:
        evidence = tree[thread_id]['evidence']
        if 'unused' in evidence:
            if _absolute(os.environ.get('CODEX_HOME') or Path.home() / '.codex') != home:
                raise Hold('peer home differs from the bound Desktop home')
            _confirm_unused(executable, workspace, thread_id, evidence['unused'])
        _save(intent, evidence['sha256'])
        for node, expected in reversed(checked.items()):
            verify_node(node, expected)
        # Lock-owner probes and preference reads can both block. Recheck
        # each pin source first, then the live rows and edges at dispatch.
        catalog = desktop_catalog()
        local = {node: {} for node in checked}
        if catalog is not None:
            with _read_db(catalog) as db:
                for node in checked:
                    local[node] = _catalog_row(db, node, workspace, tree[node])
        verified = True
        for node, row in checked.items():
            # Even when a previous node lacks evidence, inspect every veto.
            verified &= _local_unpinned(row, local[node])
        guard()
        check_preference_pins(home, checked, verified)
        guard()
        with _read_db(state) as db:
            for node, expected in checked.items():
                if _row(db, node) != expected:
                    raise Hold(f'state changed immediately before deletion: {node}')
                children = _check_edges(db, node, tree, True)
                if node == thread_id and children:
                    raise Hold('thread still has children immediately before deletion')
    except BaseException:
        _withdraw_intent(intent)
        raise
    # Once dispatch is authorized it may have already deleted the source on interruption.
    try:
        process = subprocess.run(command, cwd=executable.parent, env=env, shell=False, timeout=30,
                                 stdin=subprocess.DEVNULL, capture_output=True)
        result['cli_exit_code'] = process.returncode
        failed = process.returncode != 0
        if failed:
            diagnostic = (process.stderr or b'') + (process.stdout or b'')
            result['cli_reported_lock'] = bool(re.search(
                rb'\block(?:ed|ing)?\b|sharing violation|in use|os error 32', diagnostic, re.IGNORECASE))
    except KeyboardInterrupt:
        # A cancelled launch alone must not authorize a later, unrelated disappearance.
        try:
            with _read_db(state) as db:
                absent = _row(db, thread_id) is None
        except CHECK_ERRORS:
            absent = False
        if not absent:
            _mark_reappearance(intent)
        raise
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        if isinstance(error, (OSError, ValueError)):
            # A launch or I/O error does not establish that the CLI ran.
            _withdraw_intent(intent)
        failed = True
        result['cli_error'] = str(error)
    if failed:
        remaining = [path for path in paths if _file(path) is not None]
        result['lock_owners'] = _owners(remaining) if remaining else {'status': 'no_resource_remains'}
    # An exit of zero or an interrupted process may have removed the original.
    # A surviving grant and live row then preclude a second dispatch.
    check_grant = not failed or 'cli_error' in result
    if verify(tree, thread_id, repair=not failed, recovering=check_grant) is not None:
        raise Hold('CLI left the exact state row present')
    if failed:
        raise Hold('CLI delete failed after source removal')


def clean_registered(home: Path, workspace: Path, roots: list[str], started: float,
                     ended: float, directory: Path, *, cli_only=False, desktop=False, pin_identity=None) -> dict:
    """Clean a sealed run and return exact per-target status plus an argv for retry."""
    results = {root: {'status': 'pending'} for root in roots}
    response = {'status': 'pending', 'results': results}
    try:
        home, workspace, directory = map(_absolute, (home, workspace, directory))
        if not 0 <= started <= ended <= time.time():
            raise Hold('invalid sealed test interval')
        roots = list(dict.fromkeys(_uuid(root) for root in roots))
        response['retry_argv'] = [sys.executable, str(Path(__file__).resolve().with_name('test_cleanup.py')),
                                  'finish', '--run-dir', str(directory)]
        if not roots:
            response['status'] = 'complete'
            return response
        sqlite_home = os.environ.get('CODEX_SQLITE_HOME')
        if not cli_only and sqlite_home and _absolute(sqlite_home) != home:
            raise Hold('CLI SQLite home differs from the bound home')
        allow_unused = desktop is True and cli_only is False
        state = home / 'state_5.sqlite'
        store = directory / 'session-store.json'
        binding = {'home': str(home), 'workspace': str(workspace), 'roots': roots,
                   'started': started, 'ended': ended}
        if cli_only:
            if home != directory / 'cli-home':
                raise Hold('CLI-only cleanup needs the private home allocated for this run')
            binding['cli_only'] = True
        fresh = _file(store) is None
        if fresh:
            saved = {'version': 1, 'binding': binding, 'trees': {r: {} for r in roots},
                     'errors': {r: (r, 'no complete ownership graph recorded', None, None) for r in roots}}
            _save(store, saved)
        else:
            saved = json.loads(store.read_text(encoding='utf-8'))
            if saved['version'] != 1 or saved['binding'] != binding:
                raise Hold('retry does not match the frozen run binding')

        def desktop_catalog():
            path = home / 'sqlite' / 'codex.db'
            if not cli_only or saved.get('desktop_catalog_observed'):
                return path
            # Once seen (even if unreadable), the catalog stays required on retry.
            try:
                for name in ('codex.db', 'codex.db-wal', 'codex.db-shm', 'codex.db-journal'):
                    try:
                        path.with_name(name).lstat()
                    except FileNotFoundError:
                        continue
                    break
                else:
                    if path.parent.resolve() != path.parent:
                        raise Hold('linked Desktop catalog directory in the private CLI home')
                    return None
            except (OSError, RuntimeError, Hold):
                saved['desktop_catalog_observed'] = True
                _save(store, saved)
                raise
            saved['desktop_catalog_observed'] = True
            _save(store, saved)
            return path

        guard = _pin_guard(home, store, saved, pin_identity)
        catalog_error = None
        try:
            guard()
            desktop_catalog()
        except CHECK_ERRORS as error:
            catalog_error = error

        if fresh:
            for root in roots:
                def freeze_edges(parents):
                    saved['errors'][root] = (root, 'awaiting transcript verification', None, parents)
                    _save(store, saved)

                try:
                    tree, error = _capture(state, home, workspace, root, started, ended,
                                           freeze_edges=freeze_edges, desktop=allow_unused)
                except CHECK_ERRORS as exc:
                    tree = {}
                    error = (root, str(exc), None, saved['errors'][root][3])
                saved['trees'][root] = tree
                if error:
                    saved['errors'][root] = error
                else:
                    del saved['errors'][root]
                _save(store, saved)
        if catalog_error:
            raise catalog_error
        marker_timeout, marker_limit = (18.0, 38) if desktop and not cli_only else (6.0, 14)
        marker_deadline = None
        marker_retries = 0

        def wait_for_marker():
            nonlocal marker_deadline, marker_retries
            now = time.monotonic()
            if marker_deadline is None:
                marker_deadline = now + marker_timeout
            remaining = marker_deadline - now
            if remaining <= 0 or marker_retries >= marker_limit:
                return False
            time.sleep(min(0.125 * 2 ** marker_retries, 0.5, remaining))
            marker_retries += 1
            return True

        def record_flag(proof, key):
            if not proof.get(key):
                proof[key] = True
                try:
                    _save(store, saved)
                except CHECK_ERRORS as error:
                    raise _CheckpointError(f'could not checkpoint session evidence: {error}') from error

        def verify(tree, thread_id, **options):
            intent = directory / f'delete-{_uuid(thread_id)}.json'
            return _verify(state, home, workspace, thread_id, tree, started, ended, results[thread_id],
                           intent, desktop_catalog=desktop_catalog, record_flag=record_flag, guard=guard,
                           allow_unused=allow_unused and thread_id in roots, **options)

        deferred = {}
        marker_history = {}

        def preflight(root, tree, *, initial=False, candidate=None):
            thread_id = root
            while True:
                try:
                    if root not in tree:
                        raise Hold('snapshot is missing its registered root')
                    marker = None
                    for thread_id in tree:
                        try:
                            verify(tree, thread_id, allow_marker_wait=True, recovering=not fresh,
                                   marker_history=marker_history if allow_unused else None)
                        except LingeringWriterMarker as error:
                            # Check for other blockers before spending the shared wait budget.
                            marker = marker or (thread_id, error)
                    if marker is None:
                        return True
                    if wait_for_marker():
                        continue
                    thread_id, error = marker
                    if candidate == thread_id:
                        archive_leaf(root, tree, candidate)
                        candidate = None
                        continue
                    if initial and desktop and not cli_only:
                        deferred[root] = tree
                    raise error
                except CHECK_ERRORS as error:
                    results[thread_id].update(status='pending', reason=str(error))
                    if thread_id != root:
                        results[root]['reason'] = f'whole-tree preflight failed at {thread_id}'
                    return False

        def archive_leaf(root, tree, leaf):
            proof = tree[leaf]
            terminal = proof['evidence']['terminal']
            original = Path(proof['paths'][0])
            archive = (home / 'archived_sessions').resolve() / original.name
            marker = home / 'thread-writer-locks' / f'{leaf}.lock'
            if (not _tagged(root, tree[root].get('title')) or leaf == root or proof['parent'] not in tree
                    or any(item['parent'] == leaf for item in tree.values())
                    or terminal['event'] != 'task_complete' or 'archive_attempted' in proof
                    or (home / 'sessions').resolve() not in original.parents or archive == original
                    or results[leaf]['existing_lock_markers'] != [str(marker)]):
                raise Hold('not a unique live native leaf under a tagged test root')
            identity = marker_history.get(leaf)
            if identity is None or _marker_identity(_file(marker)) != identity:
                raise Hold('writer marker changed or was invalid during the wait')
            env = dict(os.environ, CODEX_HOME=str(home))
            executable = _delete_cli(workspace, env)

            def inspect():
                if _absolute(os.environ.get('CODEX_HOME') or Path.home() / '.codex') != home:
                    raise Hold('peer home differs from the bound Desktop home')
                rows = {}
                for node in sorted(tree, key=lambda node: node == leaf):
                    row = verify(tree, node, expected_marker=marker if node == leaf else None)
                    if row is None:
                        raise Hold('archive requires the complete live tree')
                    rows[node] = row
                if (_absolute(rows[leaf]['rollout_path']) != original
                        or rows[leaf].get('archived', 0) != 0 or rows[leaf].get('archived_at') is not None):
                    raise Hold('leaf is already archived')
                return rows

            rows = inspect()
            _confirm_idle_leaf(executable, workspace, leaf, proof['parent'], terminal['turn_id'])
            if inspect() != rows or _marker_identity(_file(marker)) != identity:
                raise Hold('tree or marker changed during host verification')
            # The caller holds the finish lock. An interrupted dispatch stays pending on retry.
            record_flag(proof, 'archive_attempted')
            if inspect() != rows:
                raise Hold('state changed while checkpointing archive')
            with _read_db(desktop_catalog()) as catalog:
                for node, row in rows.items():
                    _check_pins(home, node, row, _catalog_row(catalog, node, workspace, tree[node]), guard)
            with _read_db(state) as db:
                for node, row in rows.items():
                    if _row(db, node) != row:
                        raise Hold('state changed before archive')
                    _check_edges(db, node, tree, True)
            if _marker_identity(_file(marker)) != identity:
                raise Hold('writer marker changed before archive')
            try:
                process = subprocess.run([str(executable), 'archive', leaf], cwd=executable.parent,
                                         env=env, shell=False, timeout=30, stdin=subprocess.DEVNULL,
                                         capture_output=True)
            except subprocess.SubprocessError as error:
                raise Hold(f'archive failed: {error}') from error
            results[leaf]['archive_exit_code'] = process.returncode
            if process.returncode != 0:
                raise Hold('CLI archive failed')
            for node in tree:
                row = verify(tree, node)
                if row is None or (node == leaf and _absolute(row['rollout_path']) != archive):
                    raise Hold('archive did not preserve the tree and move the sealed rollout')
            record_flag(proof, 'archive_verified')

        ready = {}
        previous = saved.get('last_result', {}).get('results', {})
        for root in roots:
            tree = saved['trees'][root]
            for thread_id, proof in tree.items():
                if previous.get(thread_id, {}).get('status') == 'complete':
                    proof['confirmed_absent'] = True
                results[thread_id] = {'status': 'pending', 'parent': proof['parent']}
            if root in saved['errors']:
                failed_id, _, *details = saved['errors'][root]
                # File sharing errors after graph capture can be retried. A partial edge scan
                # never proves that the root had no siblings/descendants at handoff.
                expected = details[1] if len(details) == 2 else None
                if isinstance(expected, dict) and failed_id in expected:
                    recovered, failure = _capture(state, home, workspace, root, started, ended,
                                                  desktop=allow_unused)
                    parents = {node: proof['parent'] for node, proof in recovered.items()}
                    if failure is None and parents == expected:
                        tree = saved['trees'][root] = {**recovered, **tree}
                        del saved['errors'][root]
                        for node, proof in recovered.items():
                            results[node] = {'status': 'pending', 'parent': proof['parent']}
                        _save(store, saved)
            if root in saved['errors']:
                thread_id, reason = saved['errors'][root][:2]
                results[root]['reason'] = f'ownership snapshot incomplete at {thread_id}'
                results.setdefault(thread_id, {'status': 'pending'})['reason'] = reason
                continue
            if any(p.get('archive_attempted') and not p.get('archive_verified') for p in tree.values()):
                results[root]['reason'] = 'prior archive attempt lacks verified completion'
                continue
            if preflight(root, tree, initial=True):
                ready[root] = tree

        # Commit the scoped Desktop checks before the first external deletion.
        saved['preflight'] = deepcopy(results)
        _save(store, saved)

        def delete_tree(root, tree):
            remaining = list(tree)
            while remaining:
                thread_id = remaining[-1]
                result = results[thread_id]
                try:
                    if any(results[child]['status'] != 'complete' for child in tree
                           if tree[child]['parent'] == thread_id):
                        raise Hold('a frozen child still has pending cleanup')
                    intent = directory / f'delete-{_uuid(thread_id)}.json'
                    _delete_leaf(state, home, workspace, thread_id, tree, results, intent,
                                 verify=verify, cli_only=cli_only, guard=guard, desktop_catalog=desktop_catalog)
                    result['status'] = 'complete'
                except LingeringWriterMarker as error:
                    # Only the leaf and ancestor checks before dispatch can request another pass.
                    if not wait_for_marker():
                        result['reason'] = str(error)
                        break
                    if not preflight(root, tree):
                        break
                    continue
                except CHECK_ERRORS as error:
                    result.setdefault('reason', str(error))
                remaining.pop()

        for root, tree in ready.items():
            delete_tree(root, tree)

        # A writer can release its own marker while another root is deleted.
        # Reconsider only marker-only preflight holds, once, without a new wait
        # budget. A failed deletion, an owner or a pin is never a retry trigger.
        released = any(row.get('cli_exit_code') == 0 and row['status'] == 'complete'
                       for row in results.values())
        for root, tree in deferred.items():
            marked = [node for node in tree if results[node].get('existing_lock_markers')]
            recover = (allow_unused and _windows_leaf_recovery() and len(marker_history) == 1
                       and all(row['status'] == 'complete' for node, row in results.items() if node not in tree)
                       and len(marked) == 1 and marked[0] != root)
            if not released and not recover:
                continue
            for node in tree:
                results[node].pop('reason', None)
            if preflight(root, tree, candidate=marked[0] if recover else None):
                ready[root] = tree
                saved['preflight'].update({node: deepcopy(results[node]) for node in tree})
                _save(store, saved)
                delete_tree(root, tree)

        # A rescan can race even the first confirmation checkpoint. Never
        # launch another deletion during this last projection check.
        for tree in ready.values():
            for thread_id, proof in tree.items():
                result = results[thread_id]
                if result['status'] != 'complete':
                    continue
                try:
                    if not proof.get('confirmed_absent'):
                        raise Hold('missing confirmation of source removal')
                    verify(tree, thread_id, repair=True)
                except CHECK_ERRORS as error:
                    result.update(status='pending', reason=str(error))

        response['status'] = 'complete' if all(r['status'] == 'complete' for r in results.values()) else 'pending'
        saved['last_result'] = response
        _save(store, saved)
    except CHECK_ERRORS + (_CheckpointError,) as error:
        response.update(status='pending', reason=str(error))
    return response
