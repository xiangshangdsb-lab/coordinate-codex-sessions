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


def _require(condition):
    if not condition:
        raise Hold('Desktop metadata could not be verified')


def _invalid_number(value):
    raise Hold('Unsupported Desktop metadata number')


def _load(raw):
    _require(isinstance(raw, str))
    return json.loads(raw, object_pairs_hook=_unique_fields, parse_constant=_invalid_number,
                      parse_float=_invalid_number)


def _identity(home, expected):
    _require(desktop_pin_identity(home) == expected)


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


def _filter(data, kind, current, local, targets):
    _require(isinstance(data, dict))
    if kind == 'descriptions':
        _require(all(isinstance(value, str) for value in data.values()))
        hits = targets.intersection(data)
        _require(current or not hits)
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
        if kind == 'migrated_pins':
            for item in ids:
                _uuid(item)
        keep = [item for item in ids if item not in targets]
        if len(keep) != len(ids):
            _require(current and host == local)
            count += len(ids) - len(keep)
            ids[:] = keep
    return count


def _plan(db, home, owner, targets):
    account, fingerprint = _account(db)
    _require(owner == fingerprint)
    if account is None:
        return None
    _require(not db.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' "
                            "OR (type='index' AND tbl_name='settings')").fetchone())
    _require(not db.execute("SELECT 1 FROM sqlite_master AS m, pragma_foreign_key_list(m.name) AS f "
                            "WHERE m.type='table' AND lower(f.[table])='settings'").fetchone())
    updates = []
    membership = False
    for scope, key, raw in db.execute('SELECT scope,key,value FROM settings'):
        _require(all(isinstance(v, str) for v in (scope, key, raw)))
        if key.lower() in ('pinned-thread-ids', 'app-server-pinned-thread-order-v1'):
            _check_list(_load(raw), targets)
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
        count = _filter(data, kind, suffix == account, 'local:' + str(home), targets)
        if count:
            updates.append((kind, count, json.dumps(data, ensure_ascii=False), scope, key, raw))
    _require(membership)
    return updates


def prune_metadata(home, targets, *, identity, owner, verify):
    removed = dict(project_assignments=0, migrated_pins=0, descriptions=0)
    if identity is not None:
        _require(isinstance(identity, list) and len(identity) == 2
                 and all(type(part) is int for part in identity))
    targets = {_uuid(item) for item in targets}

    def guard():
        _require(verify() is not False)
        _identity(home, identity)

    def inspect():
        guard()
        if identity is None:
            _require(owner is None)
            return None
        with closing(_connect(home, identity, 'ro')) as db:
            db.execute('BEGIN')
            plan = _plan(db, home, owner, targets)
            _identity(home, identity)
            return plan

    plan = inspect()
    if plan:
        # A first-observed database identity alone never grants write access.
        _require(owner is not None)
        with closing(_connect(home, identity, 'rw')) as db, db:
            db.execute('BEGIN IMMEDIATE')
            guard()
            _require(_plan(db, home, owner, targets) == plan)
            for kind, count, new, scope, key, old in plan:
                cursor = db.execute('UPDATE settings SET value=? WHERE scope=? AND key=? AND value=?',
                                    (new, scope, key, old))
                _require(cursor.rowcount == 1)
                removed[kind] += count
            _require(db.total_changes == len(plan))
            guard()
        _require(inspect() == [])
    return dict(status='not_applicable' if plan is None else 'checked', removed=removed)
