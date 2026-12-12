"""Validate and install independently reviewed UTF-8 text edits."""

from __future__ import annotations

import base64
import codecs
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import os
import re
import stat
from peer_files import Workspace, bind_workspace, identity, linked, windows_reserved


MAX_BYTES = 2 * 1024 * 1024
PROTECTED = {".git", ".hg", ".svn", ".codex", ".agents", ".ssh", ".gnupg",
             ".aws", ".azure", ".kube", ".npmrc", ".netrc", "_netrc", "agents.md",
             "claude.md", "id_rsa", "id_ed25519"}


# A legacy entry point can set its original journal naming convention while recovering.
file_prefix = ContextVar("codex_transaction_prefix", default=".codex-wave-")
_scope = ContextVar("codex_file_transaction", default=None)


def transaction_file(path, nonce, suffix):
    return path.with_name(f"{file_prefix.get()}{nonce}{suffix}")


def local_name(raw):
    if not isinstance(raw, str) or not raw or len(raw) > 1024 or "\\" in raw:
        raise ValueError("Use relative paths with forward slashes")
    parts = raw.split("/")
    for part in parts:
        name = part.casefold()
        if (not part or part in {".", ".."} or part.endswith((" ", "."))
                or windows_reserved(part)
                or any(ord(c) < 32 or c in ':*?"<>|' for c in part)):
            raise ValueError(f"Invalid workspace path {raw!r}")
        if (name in PROTECTED or name in {".env", file_prefix.get().rstrip("-")}
                or name.startswith((".env.", file_prefix.get()))
                or name.endswith((".pfx", ".key", ".pem", ".p12"))):
            raise ValueError(f"Protected workspace path {raw!r}")
    return raw


def snapshot(root, rel):
    """Read an ordinary workspace file together with its journalable identity."""
    workspace = root if isinstance(root, Workspace) else bind_workspace(root)
    *parents, name = local_name(rel).split("/")
    with workspace.directory(parents) as directory:
        data, info = directory.read(name, MAX_BYTES)
        if info is not None and os.name == "nt":
            canonical = (directory.path / name).resolve().relative_to(workspace.path).as_posix()
            if canonical.casefold() != rel.casefold():
                raise ValueError(f"Use the canonical workspace path {canonical!r}")
        return data, {"dirs": directory.names, "file": identity(info)}


@contextmanager
def transaction_scope(root, journal, save):
    """Share the frozen path bindings and durable ownership of newly created entries."""
    workspace = root if isinstance(root, Workspace) else bind_workspace(root)
    records = journal.get("bindings", {})
    root_identity = journal.get("workspace_identity", workspace.root)
    if workspace.root != root_identity or any(
        row["dirs"]["."] != workspace.root for row in records.values()
    ):
        raise ValueError("Workspace directory identity changed since dispatch")
    native = _scope.set((workspace, journal, save))
    try:
        yield
    finally:
        _scope.reset(native)


@contextmanager
def _bound_parent(root, rel, *, create=False):
    *parents, name = local_name(rel).split("/")
    scope = _scope.get()
    if scope is None:
        workspace, journal, save = bind_workspace(root), {}, lambda: None
    else:
        workspace, journal, save = scope
    binding = journal.get("bindings", {}).get(rel)
    owned_dirs = journal.get("owned_dirs", {})
    expected = dict(binding["dirs"]) if binding else {}
    for key, file_id in owned_dirs.items():
        if key in expected and expected[key] is None:
            expected[key] = file_id

    def record_directory(key, file_id):
        journal.setdefault("owned_dirs", {})[key] = file_id
        save()

    with workspace.directory(parents, expected=expected, create=record_directory if create else None) as directory:
        yield directory, name, binding, journal, save


def baseline_read(root, rel):
    with _bound_parent(root, rel) as (directory, name, binding, _, _save):
        data, info = directory.read(name, MAX_BYTES)
        if binding is not None and identity(info) != binding["file"]:
            raise ValueError(f"File identity changed since dispatch: {rel}")
        return data


def target(root, rel, nonce=None):
    current = root
    parts = local_name(rel).split("/")
    for index, part in enumerate(parts):
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            continue
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError(f"Linked workspace path {rel!r}")
        if index < len(parts) - 1:
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError(f"Expected a directory in {rel!r}")
        elif not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Expected an ordinary file at {rel!r}")
        elif info.st_nlink != 1:
            if nonce is None or info.st_nlink != 2:
                raise ValueError(f"Hard-linked workspace path {rel!r}")
            # An exclusive link to our stage proves ownership until commit.
            siblings = [transaction_file(current, nonce, suffix) for suffix in
                        (".stage", ".original", "-undo.original")]
            if not any(sibling.exists() and not sibling.is_symlink() and current.samefile(sibling)
                       for sibling in siblings):
                raise ValueError(f"Unrecognized hard link at {rel!r}")
    canonical = current.resolve().relative_to(root.resolve()).as_posix()
    if canonical.casefold() != rel.casefold():
        raise ValueError(f"Use the canonical workspace path {canonical!r}")
    return current


def read_bytes(path):
    if not path.parent.is_dir():
        return None
    with bind_workspace(path.parent).directory(()) as directory:
        return directory.read(path.name, MAX_BYTES, links=(1, 2))[0]


def sha(data):
    return None if data is None else hashlib.sha256(data).hexdigest()


def encode(data):
    return None if data is None else base64.b64encode(data).decode("ascii")


def decode(data):
    return None if data is None else base64.b64decode(data, validate=True)


def as_text(data):
    text = (data or b"").decode("utf-8-sig")
    if "\x00" in text:
        raise ValueError("Binary files are unsupported")
    return text


def edited(source, hunks):
    text = as_text(source)
    crlf = "\r\n" in text and "\n" not in text.replace("\r\n", "")
    lf = "\n" in text and "\r" not in text
    for hunk in hunks:
        before, after = hunk["before"], hunk["after"]
        if not isinstance(before, str) or not isinstance(after, str) or "\x00" in before + after:
            raise ValueError("Expected text replacements")
        if crlf:
            before = before.replace("\r\n", "\n").replace("\n", "\r\n")
            after = after.replace("\r\n", "\n").replace("\n", "\r\n")
        elif lf:
            before = before.replace("\r\n", "\n")
            after = after.replace("\r\n", "\n")
        if not before and not text:
            text = after
        else:
            start = text.find(before)
            if not before or start < 0 or text.find(before, start + 1) >= 0:
                raise ValueError("Replacement needs one exact, unique preimage")
            text = text[:start] + after + text[start + len(before):]
    result = text.encode("utf-8")
    if source and source.startswith(codecs.BOM_UTF8):
        result = codecs.BOM_UTF8 + result
    if len(result) > MAX_BYTES:
        raise ValueError("Edited file exceeds the text size limit")
    return result



def _parts(name, nonce):
    if not re.fullmatch(r"[0-9a-f]{32}(?:-undo)?", nonce):
        raise ValueError("Invalid transaction file identifier")
    prefix = file_prefix.get() + nonce
    return name, prefix + ".original", prefix + ".stage", prefix + "-undo.original"


def _entries(directory, names):
    entries = {name: directory.regular(name, links=(1, 2)) for name in names}
    for name, info in entries.items():
        if info is not None and info.st_nlink == 2 and sum(
            identity(other) == identity(info) for other in entries.values()
        ) != 2:
            raise ValueError(f"Unrecognized hard link at {name!r}")
    return entries


def _data(directory, name):
    return directory.read(name, MAX_BYTES, links=(1, 2))[0]


def _same(entries, first, second):
    return entries[first] is not None and identity(entries[first]) == identity(entries[second])


def _remove(directory, name, info):
    if info is not None:
        directory.remove(name, identity(info))


def _owned_backup(directory, backup, info, expected, before, *, legacy):
    if info is None:
        return
    known = expected is not None and identity(info) == expected
    if not known and not (legacy and _data(directory, backup) == before):
        raise ValueError(f"Retained backup with unknown identity: {directory.path / backup}")


def _record(journal, save, nonce, role, info):
    journal.setdefault("auxiliary", {}).setdefault(nonce, {})[role] = identity(info)
    save()


def install_one(root, rel, before, after, nonce):
    """Install one approved candidate through an exclusive, identity-bound stage."""
    with _bound_parent(root, rel, create=True) as (directory, name, binding, journal, save):
        names = _parts(name, nonce)
        name, backup, stage, undo = names
        entries = _entries(directory, names)
        recorded = journal.get("auxiliary", {}).get(nonce, {})
        original = recorded.get("before", binding["file"] if binding else None)
        if entries[undo] is not None:
            raise ValueError(f"Pending rollback for {rel}")
        _owned_backup(directory, backup, entries[backup], original, before, legacy=binding is None)
        if entries[stage] is not None:
            known = identity(entries[stage]) == recorded.get("stage")
            linked_to_result = _same(entries, stage, name)
            if linked_to_result and (known or (binding is None and recorded.get("stage") is None)):
                if _data(directory, name) == after:
                    return
                raise ValueError(f"Subsequent concurrent change in {rel}")
            if not known or not after.startswith(_data(directory, stage)):
                raise ValueError(f"Retained stage with unknown identity or contents: {directory.path / stage}")
            _remove(directory, stage, entries[stage])
        actual = _data(directory, name)
        if (binding is not None and entries[name] is not None
                and identity(entries[name]) != binding["file"]):
            raise ValueError(f"File identity changed since dispatch: {rel}")
        if actual != before and not (actual is None and entries[backup] is not None):
            raise ValueError(f"Changed since dispatch: {rel}")
        if entries[name] is not None and not entries[name].st_mode & 0o222:
            raise ValueError(f"File is read-only: {rel}")
        mode = None
        if before is not None:
            if entries[backup] is None:
                _record(journal, save, nonce, "before", entries[name])
                directory.rename(name, backup, identity(entries[name]))
            elif _same(entries, name, backup):
                _remove(directory, name, entries[name])
            stable = directory.regular(backup)
            expected = identity(entries[name] if entries[backup] is None else entries[backup])
            if identity(stable) != expected or _data(directory, backup) != before:
                if stable is not None and directory.info(name) is None:
                    directory.rename(backup, name, identity(stable))
                raise ValueError(f"Concurrent edit in {rel}; existing contents retained")
            mode = stat.S_IMODE(stable.st_mode)
        try:
            with directory.create(stage) as stream:
                staged = os.fstat(stream.fileno())
                _record(journal, save, nonce, "stage", staged)
                stream.write(after)
                stream.flush()
                if mode is not None:
                    directory.set_mode(stream.fileno(), mode)
                os.fsync(stream.fileno())
            if identity(directory.regular(stage)) != identity(staged):
                raise ValueError(f"Stage identity changed: {rel}")
            directory.link(stage, name, identity(staged))
            if identity(directory.regular(name, links=(2,))) != identity(staged):
                raise ValueError(f"Installed file identity changed: {rel}")
        except (OSError, ValueError):
            # Cold recovery uses the same recorded ownership checks. Preserve a
            # different visible file and the recoverable preimage if one exists.
            if before is not None and directory.info(name) is None:
                stable = directory.regular(backup)
                if identity(stable) == expected:
                    directory.rename(backup, name, expected)
            raise


def _approved_result(directory, entries, name, stage, change, binding, journal):
    rel = change["path"]
    recorded = journal.get("auxiliary", {}).get(change["nonce"], {}).get("stage")
    if (entries[name] is None or _data(directory, name) != decode(change["after"])
            or (recorded is not None and identity(entries[name]) != recorded)
            or (binding is not None and recorded is None)):
        raise ValueError(f"Committed file has since changed: {rel}")
    if entries[stage] is not None and not _same(entries, name, stage):
        raise ValueError(f"Retained stage with unknown identity: {directory.path / stage}")


def verify_after(root, change):
    _verify_and_cleanup(root, change, remove=False)


def cleanup_one(root, change):
    _verify_and_cleanup(root, change, remove=True)


def _verify_and_cleanup(root, change, *, remove):
    # The last detached original may still be open in an editor. Check all
    # backups as well as the visible candidates during the batch preflight.
    with _bound_parent(root, change["path"]) as (directory, name, binding, journal, _save):
        nonce = change["nonce"]
        names = _parts(name, nonce)
        name, backup, stage, undo = names
        entries = _entries(directory, names)
        # A committed wave may already have cleaned these links. Until
        # commit, every completed install must remain reversible.
        if journal.get("phase") == "applying":
            if change["before"] is not None and entries[backup] is None:
                raise ValueError(f"Original backup missing before commit: {change['path']}")
            if entries[stage] is None:
                raise ValueError(f"Missing stage before commit: {change['path']}")
        _approved_result(directory, entries, name, stage, change, binding, journal)
        if entries[undo] is not None:
            raise ValueError(f"Retained rollback entry in committed transaction: {directory.path / undo}")
        before = decode(change["before"])
        original = journal.get("auxiliary", {}).get(nonce, {}).get("before", binding["file"] if binding else None)
        _owned_backup(directory, backup, entries[backup], original, before, legacy=binding is None)
        if entries[backup] is not None and _data(directory, backup) != before:
            raise ValueError(f"Concurrent edits retained in backup {directory.path / backup}")
        if remove:
            _remove(directory, backup, entries[backup])
            _remove(directory, stage, entries[stage])


def rollback_one(root, change):
    rel, nonce = change["path"], change["nonce"]
    before, after = decode(change["before"]), decode(change["after"])
    with _bound_parent(root, rel) as (directory, name, binding, journal, _save):
        names = _parts(name, nonce)
        name, backup, stage, undo = names
        entries = _entries(directory, names)
        recorded = journal.get("auxiliary", {}).get(nonce, {})
        original = recorded.get("before", binding["file"] if binding else None)
        _owned_backup(directory, backup, entries[backup], original, before, legacy=binding is None)
        if (entries[name] is not None and identity(entries[name]) == recorded.get("stage")
                and not _same(entries, name, stage)):
            raise ValueError(f"Installed file retained because its stage is missing or replaced: {rel}")
        linked_stage = _same(entries, name, stage) or _same(entries, stage, undo)
        owned_stage = entries[stage] is not None and (
            identity(entries[stage]) == recorded.get("stage")
            or (binding is None and recorded.get("stage") is None and linked_stage)
        )
        if (before is not None and entries[backup] is None
                and (linked_stage or entries[undo] is not None
                     or (entries[name] is None and recorded.get("before") is not None))):
            raise ValueError(f"Original backup missing during rollback of {rel}; remaining files retained")
        if _same(entries, name, stage) and entries[undo] is None:
            if not owned_stage or _data(directory, name) != after:
                raise ValueError(f"Concurrent edit retained during rollback of {rel}")
            directory.rename(name, undo, identity(entries[name]))
            entries = _entries(directory, names)
        if entries[undo] is not None:
            if not owned_stage or not _same(entries, stage, undo) or _data(directory, undo) != after:
                if entries[name] is None:
                    if recorded.get("stage") == identity(entries[undo]):
                        directory.rename(undo, name, identity(entries[undo]))
                raise ValueError(f"Concurrent edit retained during rollback of {rel}")
            _remove(directory, undo, entries[undo])
        if entries[backup] is not None:
            if directory.info(name) is None:
                if identity(directory.regular(backup)) != identity(entries[backup]):
                    raise ValueError(f"Backup identity changed before restoring {rel}")
                directory.rename(backup, name, identity(entries[backup]))
            elif _same(entries, name, backup):
                _remove(directory, backup, entries[backup])
            else:
                raise ValueError(f"Retained concurrent file and backup at {directory.path / backup}")
        if entries[stage] is not None:
            if not owned_stage or not after.startswith(_data(directory, stage)):
                raise ValueError(f"Retained stage with unknown identity or contents: {directory.path / stage}")
            _remove(directory, stage, entries[stage])
