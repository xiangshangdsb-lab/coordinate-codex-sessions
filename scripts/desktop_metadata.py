"""Guarded Desktop history cleanup for the sealed test launcher."""

from contextlib import closing
from hashlib import sha256
import json
import re
import sqlite3

from test_session_store import (CHECK_ERRORS, Hold, _check_list, _unique_fields,
                                _uuid, desktop_pin_identity)


_OWNER = 'electron-renderer-content-owner'
_PROJECT = 'electron-owner-value:app-server-projects-migration-by-host:'
_PINS = 'electron-owner-value:app-server-migrated-pinned-thread-ids-by-host:'
_ATOMS = 'electron-owner-atoms:'
_SCHEMA = ('createtablesettings(scopetextnotnull,keytextnotnull,'
           'valuetextnotnull,primarykey(scope,key))withoutrowid')


class MetadataHold(Hold):
    """Use fixed diagnostics only. Preference keys and values stay private."""


def _require(condition, reason='Unsupported Desktop metadata format'):
    if not condition:
        raise MetadataHold(reason)


def _invalid_number(value):
    raise MetadataHold('Unsupported Desktop metadata number')


def _load(raw):
    _require(isinstance(raw, str))
    return json.loads(raw, object_pairs_hook=_unique_fields, parse_constant=_invalid_number,
                      parse_float=_invalid_number)


def _identity(home, expected):
    _require(desktop_pin_identity(home) == expected, 'Desktop settings identity changed')


def _connect(home, identity, mode):
    _identity(home, identity)
    path = home / '.codex-global-state.sqlite'
    return sqlite3.connect(path.as_uri() + '?mode=' + mode, uri=True, timeout=1)


def _account(db):
    db.execute('PRAGMA trusted_schema=OFF')
    version, = db.execute('PRAGMA user_version').fetchone()
    row = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='settings'").fetchone()
    _require(row and ''.join(row[0].lower().split()) == _SCHEMA)
    row = db.execute("SELECT value FROM settings WHERE scope='global' AND key=?", (_OWNER,)).fetchone()
    if version == 0 and not row:
        for scope, key in db.execute('SELECT scope,key FROM settings'):
            _require(not scope.startswith(_ATOMS) and not key.startswith(_PINS))
            if key.startswith(_PROJECT):
                _require(not re.fullmatch('[a-f0-9]{64}', key[len(_PROJECT):]))
        return None, None
    _require(version == 1 and row)
    account = _load(row[0])
    _require(isinstance(account, str) and re.fullmatch('[a-f0-9]{64}', account))
    return account, sha256(account.encode('ascii')).hexdigest()


def capture_owner(home, identity):
    try:
        if identity is not None:
            with closing(_connect(home, identity, 'ro')) as db:
                db.execute('BEGIN')
                _, fingerprint = _account(db)
                _identity(home, identity)
                return fingerprint
    except CHECK_ERRORS:
        pass
    return None


def _serialize(raw, data):
    # Round-trip the source style before editing. Retained members must not
    # silently acquire new whitespace, ordering, numeric spelling or escapes.
    for separators in ((',', ':'), (', ', ': ')):
        for ascii_only in (False, True):
            options = dict(ensure_ascii=ascii_only, separators=separators, allow_nan=False)
            if json.dumps(data, **options) == raw:
                return options
    raise MetadataHold('Unrecognized Desktop history encoding')


def _filter(data, kind, current, local, select):
    _require(isinstance(data, dict))
    if kind == 'descriptions':
        _require(all(isinstance(value, str) for value in data.values()))
        for key in data:
            _uuid(key)
        hits = [key for key, value in data.items() if select(kind, key, value, current)]
        for key in hits:
            del data[key]
        return len(hits)

    count = 0
    for host, entry in data.items():
        ids = entry
        if kind == 'project_assignments':
            _require(isinstance(entry, dict) and type(entry.get('version')) is int
                     and entry['version'] == 1 and entry.get('projectsMigrated') is True
                     and entry.get('threadAssignmentsMigrated') is False)
            ids = entry.get('pendingThreadAssignmentIds')
        _require(isinstance(ids, list) and all(isinstance(item, str) for item in ids))
        for item in ids:
            _uuid(item)
        keep = [item for item in ids if not select(kind, item, None, current and host == local)]
        if len(keep) != len(ids):
            _require(current and host == local, 'History conflicts with another host or account')
            count += len(ids) - len(keep)
            ids[:] = keep
    return count


def _plan(db, home, owner, targets, cache, prior):
    account, fingerprint = _account(db)
    _require(owner == fingerprint, 'Missing or changed Desktop account binding')
    if account is None:
        return None
    _require(not db.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' "
                            "OR (type='index' AND tbl_name='settings')").fetchone())
    _require(not db.execute("SELECT 1 FROM sqlite_master AS m, pragma_foreign_key_list(m.name) AS f "
                            "WHERE m.type='table' AND lower(f.[table])='settings'").fetchone())
    updates = []
    entries = []
    foreign = set()
    pins = []
    membership = False

    def select(kind, uid, value, local):
        if not local:
            foreign.add(uid)
            return False
        if uid in targets or (cache is not None and cache.matches(kind, uid, value) is True):
            entries.append((kind, uid, value))
            return True
        return False

    # Limit the read to the three supported history fields and active pins.
    query = """SELECT scope,key,value FROM main.settings
               WHERE key COLLATE NOCASE IN ('pinned-thread-ids','app-server-pinned-thread-order-v1')
                  OR (scope='global' AND (key GLOB ? OR key GLOB ?))
                  OR (scope GLOB ? AND key='thread-descriptions-v1')"""
    for scope, key, raw in db.execute(query, (_PROJECT + '*', _PINS + '*', _ATOMS + '*')):
        _require(all(isinstance(v, str) for v in (scope, key, raw)))
        if key.lower() in ('pinned-thread-ids', 'app-server-pinned-thread-order-v1'):
            pins.append(_load(raw))
            membership |= scope == 'global' and key == 'pinned-thread-ids'
            continue
        if scope == 'global' and key.startswith(_PROJECT):
            kind, suffix = 'project_assignments', key[len(_PROJECT):]
        elif scope == 'global' and key.startswith(_PINS):
            kind, suffix = 'migrated_pins', key[len(_PINS):]
        elif scope.startswith(_ATOMS) and key == 'thread-descriptions-v1':
            kind, suffix = 'descriptions', scope[len(_ATOMS):]
        else:
            continue
        _require(re.fullmatch('[a-f0-9]{64}', suffix))
        data = _load(raw)
        count = _filter(data, kind, suffix == account, 'local:' + str(home), select)
        if count:
            options = _serialize(raw, _load(raw))
            updates.append((kind, count, json.dumps(data, **options), scope, key, raw))
    _require(membership, 'No verified global pin membership')
    # Keep checking the original candidates even after their local fields disappear.
    protected = targets.union(prior, (uid for _, uid, _ in entries))
    _require(foreign.isdisjoint(protected), 'History conflicts with another host or account')
    for ids in pins:
        _check_list(ids, protected)
    return updates, entries


def prune_metadata(home, targets, *, identity, owner, verify, cache=None, verify_replay=None):
    removed = dict(project_assignments=0, migrated_pins=0, descriptions=0)
    replayed = removed.copy()
    prior = frozenset()
    if cache is not None:
        _require(identity is not None and owner is not None and callable(verify_replay))
    if identity is not None:
        _require(isinstance(identity, list) and len(identity) == 2
                 and all(type(part) is int for part in identity))
    targets = {_uuid(item) for item in targets}

    def guard():
        _require(verify() is not False, 'Deletion evidence changed')
        if prior:
            _require(verify_replay(prior) is not False, 'Desktop replay evidence changed')
        _identity(home, identity)

    def inspect():
        guard()
        if identity is None:
            _require(owner is None)
            return None
        with closing(_connect(home, identity, 'ro')) as db:
            db.execute('BEGIN')
            version = db.execute('PRAGMA data_version').fetchone()[0]
            plan = _plan(db, home, owner, targets, cache, prior)
            db.rollback()
            _require(version == db.execute('PRAGMA data_version').fetchone()[0],
                     'Concurrent Desktop settings change')
            _identity(home, identity)
            return plan

    plan = inspect()
    if plan is not None and plan[0]:
        updates, entries = plan
        prior = frozenset(uid for _, uid, _ in entries if uid not in targets)
        if prior:
            guard()
        # A first-observed database identity alone never grants write access.
        _require(owner is not None)
        with closing(_connect(home, identity, 'rw')) as db, db:
            db.execute('PRAGMA trusted_schema=OFF')
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('BEGIN IMMEDIATE')
            guard()
            _require(_plan(db, home, owner, targets, cache, prior) == plan,
                     'Desktop history changed before update')
            for kind, count, new, scope, key, old in updates:
                cursor = db.execute('UPDATE settings SET value=? WHERE scope=? AND key=? AND value=?',
                                    (new, scope, key, old))
                _require(cursor.rowcount == 1, 'Concurrent Desktop history update')
            _require(db.total_changes == len(updates))
            guard()
        _require(inspect() == ([], []), 'Desktop history returned after commit')
        current = []
        for kind, uid, value in entries:
            if uid in targets:
                removed[kind] += 1
                current.append((kind, uid, value))
            else:
                replayed[kind] += 1
        if cache is not None and current:
            cache.remember(current)
    return dict(status='not_applicable' if plan is None else 'checked', removed=removed,
                replayed=replayed)
