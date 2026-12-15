"""Validate and install independently reviewed UTF-8 text edits."""

from __future__ import annotations

import base64
import codecs
import errno
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
import hashlib
import os
import re
import stat
import sys
from file_transaction import publication_pending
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
    if not known and not (legacy and expected is None and _data(directory, backup) == before):
        raise ValueError(f"Retained backup with unknown identity: {directory.path / backup}")


def _legacy_restored(directory, entries, names, original, before):
    name, backup, stage, undo = names
    if entries[backup] is not None or entries[undo] is not None:
        return False
    if before is None:
        return entries[name] is None and entries[stage] is None
    if original is not None:
        return identity(entries[name]) == original
    return _data(directory, name) == before


def _local_linux_link_errors(fd):
    # CIFS can translate a lost hard-link result into EOPNOTSUPP, and NFS
    # can return an error after linking. Query the pinned parent, since its
    # pathname may now resolve to a different mount.
    try:
        with open(f"/proc/self/fdinfo/{fd}", "rb") as info:
            mount_id = next((line.partition(b":")[2].strip() for line in info
                             if line.startswith(b"mnt_id:")), None)
        if mount_id:
            with open("/proc/self/mountinfo", "rb") as mounts:
                for line in mounts:
                    if line.partition(b" ")[0] == mount_id:
                        fstype = line.partition(b" - ")[2].partition(b" ")[0]
                        return fstype in {
                            b"ext2", b"ext3", b"ext4", b"xfs", b"btrfs", b"f2fs",
                            b"tmpfs", b"ramfs", b"msdos", b"vfat", b"exfat", b"ntfs3",
                        }
    except OSError:
        pass
    return False


@contextmanager
def guard_removal(directory, name, expected, *, pin_name=False, preserved=False):
    """Exclude writers from the final content check through removal of an owned name."""
    path = directory.path / name
    excluded = os.name == "nt"
    if os.name == "nt":
        import msvcrt
        from peer_files import _close_handle, _windows_handle

        try:
            handle = _windows_handle(path, 0x80000000, share=1 if pin_name else 5)
        except OSError as exc:
            raise ValueError(f"Could not exclude writers; file retained: {path}") from exc
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        except BaseException:
            _close_handle(handle)
            raise
    elif sys.platform.startswith("linux"):
        import fcntl
        import signal

        leases = (all(hasattr(fcntl, key) for key in ("F_SETSIG", "F_SETLEASE", "F_GETLEASE"))
                  and signal.getsignal(signal.SIGURG) in (signal.SIG_DFL, signal.SIG_IGN))
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory.fd)
    else:
        leases = False
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory.fd)
    with os.fdopen(fd, "rb"):
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != tuple(expected):
            raise ValueError(f"File identity changed before cleanup: {path}")
        if os.name != "nt" and not leases and not preserved:
            raise ValueError(f"Writer exclusion unavailable; file retained: {path}")
        if os.name != "nt" and leases:
            # Configure only this open file description. A read lease fails
            # if an editor still has the previously visible inode open for writing.
            try:
                fcntl.fcntl(fd, fcntl.F_SETSIG, signal.SIGURG)
                fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_RDLCK)
            except OSError as exc:
                # The caller must keep the inode named if exclusion is unavailable.
                if not preserved or exc.errno not in (errno.ENOTSUP, errno.ENOSYS, errno.EINVAL, errno.ENOTTY):
                    raise ValueError(f"Could not exclude writers; file retained: {path}") from exc
            else:
                if fcntl.fcntl(fd, fcntl.F_GETLEASE) != fcntl.F_RDLCK:
                    raise ValueError(f"Read lease unavailable; file retained: {path}")
                excluded = True
        yield excluded


def move_original(source, name, destination, target, expected):
    """Move a verified entry without replacing its destination."""
    if identity(source.info(name)) != list(expected):
        raise ValueError(f"Source changed before transfer: {source.path / name}")
    if source.fd is None:
        from peer_files import _windows_fd, _windows_rename

        with _windows_fd(source.path / name, 0x10080) as (handle, fd):
            if identity(os.fstat(fd)) != list(expected):
                raise ValueError(f"Source changed before transfer: {source.path / name}")
            _windows_rename(handle, destination.path / target)
    else:
        import ctypes
        from peer_files import _renameat2, _renameatx

        rename = _renameat2 or _renameatx
        if rename is None:
            raise OSError(errno.ENOTSUP, "Exclusive rename unavailable")
        if rename(source.fd, os.fsencode(name), destination.fd, os.fsencode(target), 1 if _renameat2 else 4):
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code), str(destination.path / target))
    if identity(destination.info(target)) != list(expected):
        raise ValueError(f"Original changed during transfer: {destination.path / target}")


def remove_unleased_stage(parent, name, private, stage, held, expected):
    """Remove only private aliases. Never vacate or recreate the public name."""
    anchor = stage + ".keep"
    private.link(stage, anchor, expected)
    private.remove(stage, expected)
    if identity(parent.info(name)) != expected or identity(private.info(anchor)) != expected:
        raise ValueError(f"Publication changed; inspect {private.path / anchor}")
    fd = os.open(anchor, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=private.fd)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or identity(info) != expected or info.st_nlink != 2
                or identity(parent.info(name)) != expected):
            raise ValueError(f"Unexpected alias; inspect {private.path / anchor}")
        try:
            private.remove(anchor, expected)
        finally:
            # A second save can replace the visible name in the unlink syscall.
            # Keep the open description through the check so its observed bytes
            # remain recoverable. Never overwrite an editor's file or a prior copy.
            if os.fstat(fd).st_nlink == 0:
                import shutil

                flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW
                copy = os.open(held, flags, 0o600, dir_fd=parent.fd)
                with os.fdopen(copy, "wb") as saved:
                    shutil.copyfileobj(source, saved, 1024 * 1024)
                    saved.flush()
                    os.fsync(saved.fileno())
                raise ValueError(f"Concurrent removal; recovery copy retained at {parent.path / held}")


def _resume_retirement(directory, name, stage, held, expected):
    # Only private names are eligible for recovery. The user may have moved
    # the published candidate (or saved and then deleted a replacement).
    if directory.info(held) is not None:
        raise ValueError(f"Unresolved recovery copy: {directory.path / held}")
    anchor = stage + ".keep"
    if directory.info(anchor) is None:
        return
    if identity(directory.info(name)) != expected or identity(directory.info(anchor)) != expected:
        raise ValueError(f"Publication changed; inspect {directory.path / anchor}")
    if directory.info(stage) is None:
        move_original(directory, anchor, directory, stage, expected)
    elif identity(directory.info(stage)) == expected:
        directory.remove(anchor, expected)
    else:
        raise ValueError(f"Unknown stage retained at {directory.path / stage}")


def _link_refused(directory, exc):
    # Windows also maps some device errors to EACCES. Use the native result.
    winerror = getattr(exc, "winerror", None)
    if winerror is not None:
        return winerror in (
            1, 50, 120,           # Unsupported function or request.
            5, 19, 32, 33, 1314,  # Access, protection, sharing, locking or privilege.
            17, 1142,             # Cross-device link or link limit.
            39, 112,              # Disk full. An occupied name proves an external change.
        )
    if os.name == "nt":
        # The native link call supplies winerror. Handle cleanup can raise
        # a bare CRT error after successful publication.
        return exc.errno in (errno.ENOTSUP, errno.ENOSYS)
    if exc.errno not in (errno.ENOTSUP, errno.ENOSYS, errno.EPERM, errno.EACCES,
                         errno.EXDEV, errno.EMLINK, errno.ENOSPC,
                         errno.EDQUOT, errno.EROFS):
        return False
    return not sys.platform.startswith("linux") or _local_linux_link_errors(directory.fd)


def install_one(root, rel, before, after, nonce):
    """Install one approved candidate through an exclusive, identity-bound stage."""
    with _bound_parent(root, rel, create=True) as (directory, name, binding, journal, save):
        names = _parts(name, nonce)
        name, backup, stage, undo = names
        entries = _entries(directory, names)
        recorded = journal.setdefault("auxiliary", {}).setdefault(nonce, {})
        original = recorded.get("before", binding["file"] if binding else None)
        if entries[undo] is not None or recorded.get("publication") == "withdrawn":
            raise ValueError(f"Pending rollback for {rel}")
        _owned_backup(directory, backup, entries[backup], original, before, legacy=binding is None)
        linked_to_result = _same(entries, stage, name)
        if publication_pending(recorded, legacy_evidence=entries[stage] is not None) != linked_to_result:
            raise ValueError(f"Publication cannot be verified against its stage: {rel}")
        if entries[stage] is not None:
            known = identity(entries[stage]) == recorded.get("stage")
            if linked_to_result and (known or (binding is None and recorded.get("stage") is None)):
                if before is not None and entries[backup] is None:
                    raise ValueError(f"Original backup missing before commit: {rel}")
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
                recorded["before"] = identity(entries[name])
                save()
                directory.rename(name, backup, identity(entries[name]))
            elif _same(entries, name, backup):
                _remove(directory, name, entries[name])
            stable = directory.regular(backup)
            expected = identity(entries[name] if entries[backup] is None else entries[backup])
            if identity(stable) != expected or _data(directory, backup) != before:
                if stable is not None and identity(stable) == expected and directory.info(name) is None:
                    directory.rename(backup, name, identity(stable))
                raise ValueError(f"Concurrent edit in {rel}; existing contents retained")
            recorded["before"] = expected
            mode = stat.S_IMODE(stable.st_mode)
        can_restore = True
        try:
            with directory.create(stage) as stream:
                staged = os.fstat(stream.fileno())
                recorded.update(stage=identity(staged), publication="writing")
                save()
                stream.write(after)
                stream.flush()
                if mode is not None:
                    directory.set_mode(stream.fileno(), mode)
                os.fsync(stream.fileno())
            if identity(directory.regular(stage)) != identity(staged):
                raise ValueError(f"Stage identity changed: {rel}")
            # Once this intent is durable, an absent link is ambiguous even
            # if the process stopped inside link() itself.
            recorded["publication"] = "publishing"
            try:
                save()
            except (OSError, ValueError):
                # No link call has started. Do not persist a false publication
                # when the outer transaction records its rollback.
                recorded["publication"] = "writing"
                raise
            can_restore = False
            try:
                directory.link(stage, name, identity(staged))
            except OSError as exc:
                if _link_refused(directory, exc):
                    recorded["publication"] = "writing"
                    journal.update(phase="rolling_back", error=str(exc))
                    save()
                    can_restore = True
                raise
            if identity(directory.regular(name, links=(2,))) != identity(staged):
                raise ValueError(f"Installed file identity changed: {rel}")
        except (OSError, ValueError):
            # Cold recovery uses the same recorded ownership checks. Preserve a
            # different visible file and the recoverable preimage if one exists.
            if before is not None and can_restore and directory.info(name) is None:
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


def verify_after(root, change, *, pins=None):
    _verify_and_cleanup(root, change, remove=False, pins=pins)


def cleanup_one(root, change, *, receipt=None):
    _verify_and_cleanup(root, change, remove=True, receipt=receipt)


def _verify_and_cleanup(root, change, *, remove, receipt=None, pins=None):
    # The last detached original may still be open in an editor. Check all
    # backups as well as the visible candidates during the batch preflight.
    with _bound_parent(root, change["path"]) as (directory, name, binding, journal, save), ExitStack() as guards:
        nonce = change["nonce"]
        names = _parts(name, nonce)
        name, backup, stage, undo = names
        record = journal.get("auxiliary", {}).get(nonce, {})
        held = stage + ".held"
        if journal.get("phase") == "committed" and "retiring_stage" in record:
            if record["retiring_stage"] != record.get("stage"):
                raise ValueError(f"Cleanup identity differs from approved stage: {change['path']}")
            _resume_retirement(directory, name, stage, held, record["retiring_stage"])
        entries = _entries(directory, names)
        # A committed wave may already have cleaned these links. Until
        # commit, every completed install must remain reversible.
        if journal.get("phase") == "applying":
            if change["before"] is not None and entries[backup] is None:
                raise ValueError(f"Original backup missing before commit: {change['path']}")
            if entries[stage] is None:
                raise ValueError(f"Missing stage before commit: {change['path']}")
        if pins is not None and os.name == "nt" and entries[name] is not None:
            pins.enter_context(guard_removal(directory, name, identity(entries[name]), pin_name=True))
        writers_excluded = True
        if remove and entries[backup] is not None:
            guards.enter_context(guard_removal(directory, backup, identity(entries[backup]), preserved=True))
        if remove and entries[stage] is not None:
            writers_excluded = guards.enter_context(guard_removal(
                directory, stage, identity(entries[stage]), preserved=True))
        _approved_result(directory, entries, name, stage, change, binding, journal)
        if entries[undo] is not None:
            raise ValueError(f"Retained rollback entry in committed transaction: {directory.path / undo}")
        before = decode(change["before"])
        original = journal.get("auxiliary", {}).get(nonce, {}).get("before", binding["file"] if binding else None)
        _owned_backup(directory, backup, entries[backup], original, before, legacy=binding is None)
        if entries[backup] is not None and _data(directory, backup) != before:
            raise ValueError(f"Concurrent edits retained in backup {directory.path / backup}")
        if remove:
            if os.name == "nt":
                with guard_removal(directory, name, identity(entries[name]), pin_name=True):
                    _remove(directory, backup, entries[backup])
                    _remove(directory, stage, entries[stage])
            else:
                # A Linux read lease excludes writers but permits replacement of
                # the visible name. Keep the actual original with the run receipt.
                if receipt is not None and before is not None:
                    record = journal.setdefault("auxiliary", {}).setdefault(nonce, {})
                    with bind_workspace(receipt).directory(()) as archive:
                        if entries[backup] is not None:
                            file_id = identity(entries[backup])
                            local = file_id[0] == archive.names["."][0]
                            destination = (archive.path if local else directory.path) / backup
                            if record.get("recovery_original") != str(destination) or record.get("before") != file_id:
                                record.update(before=file_id, recovery_original=str(destination))
                                save()
                            if local:
                                move_original(directory, backup, archive, backup, file_id)
                        elif record.get("recovery_original"):
                            if identity(archive.info(backup)) != original or _data(archive, backup) != before:
                                raise ValueError(f"Recorded recovery original changed: {backup}")
                if writers_excluded:
                    _remove(directory, stage, entries[stage])
                else:
                    file_id = identity(entries[stage])
                    record = journal.setdefault("auxiliary", {}).setdefault(nonce, {})
                    if directory.info(held) is not None or directory.info(stage + ".keep") is not None:
                        raise ValueError(f"Unexpected cleanup files for {directory.path / stage}")
                    if record.get("retiring_stage") != file_id:
                        record.setdefault("stage", file_id)
                        record["retiring_stage"] = file_id
                        save()
                    remove_unleased_stage(directory, name, directory, stage, held, file_id)
                if "retiring_stage" in record:
                    del record["retiring_stage"]
                    save()


def rollback_one(root, change, *, installed=False):
    rel, nonce = change["path"], change["nonce"]
    before, after = decode(change["before"]), decode(change["after"])
    with _bound_parent(root, rel) as (directory, name, binding, journal, save):
        names = _parts(name, nonce)
        name, backup, stage, undo = names
        entries = _entries(directory, names)
        recorded = journal.setdefault("auxiliary", {}).setdefault(nonce, {})
        original = recorded.get("before", binding["file"] if binding else None)
        _owned_backup(directory, backup, entries[backup], original, before, legacy=binding is None)
        if (entries[name] is not None and identity(entries[name]) == recorded.get("stage")
                and not _same(entries, name, stage)):
            raise ValueError(f"Installed file retained because its stage is missing or replaced: {rel}")
        linked_stage = _same(entries, name, stage) or _same(entries, stage, undo)
        possible_publication = publication_pending(recorded, legacy_evidence=installed or entries[stage] is not None)
        if linked_stage and not possible_publication and not (
                recorded.get("publication") == "withdrawn" and _same(entries, stage, undo)):
            raise ValueError(f"Unexpected link to a transaction stage during rollback: {rel}")
        if possible_publication and not linked_stage:
            if "publication" in recorded or not _legacy_restored(directory, entries, names, original, before):
                raise ValueError(f"Cannot verify who removed the published file during rollback: {rel}")
        owned_stage = entries[stage] is not None and (
            identity(entries[stage]) == recorded.get("stage")
            or (binding is None and recorded.get("stage") is None and linked_stage)
        )
        if entries[stage] is not None and not owned_stage:
            raise ValueError(f"Retained stage with unknown identity: {directory.path / stage}")
        if (before is not None and entries[backup] is None
                and (linked_stage or entries[undo] is not None
                     or (entries[name] is None and recorded.get("before") is not None))):
            raise ValueError(f"Original backup missing during rollback of {rel}; remaining files retained")
        if _same(entries, name, stage) and entries[undo] is None:
            if not owned_stage or _data(directory, name) != after:
                raise ValueError(f"Concurrent edit retained during rollback of {rel}")
            directory.rename(name, undo, identity(entries[name]))
            moved = _entries(directory, names)
            if (not _same(moved, stage, undo) or identity(moved[undo]) != identity(entries[name])
                    or identity(moved[backup]) != identity(entries[backup])):
                raise ValueError(f"Transaction files changed during rollback of {rel}")
            entries = moved
        if entries[undo] is not None:
            if not owned_stage or not _same(entries, stage, undo) or _data(directory, undo) != after:
                if (entries[name] is None and _same(entries, stage, undo)
                        and recorded.get("stage") == identity(entries[undo])):
                    # Returning the edited inode makes its visible name subject to deletion again.
                    recorded["publication"] = "publishing"
                    save()
                    directory.rename(undo, name, identity(entries[undo]))
                raise ValueError(f"Concurrent edit retained during rollback of {rel}")
            # The rename actually took place. Preserve that evidence across
            # removal of undo and restoration of the detached original.
            recorded.update(stage=identity(entries[undo]), publication="withdrawn")
            save()
            _remove(directory, undo, entries[undo])
        if entries[backup] is not None:
            if directory.info(name) is None:
                if recorded.get("publication") == "withdrawn" and _data(directory, stage) != after:
                    raise ValueError(f"Rollback stage missing or changed before restoring {rel}")
                if identity(directory.regular(backup)) != identity(entries[backup]):
                    raise ValueError(f"Backup identity changed before restoring {rel}")
                directory.rename(backup, name, identity(entries[backup]))
            elif _same(entries, name, backup):
                _remove(directory, backup, entries[backup])
            else:
                raise ValueError(f"Retained concurrent file and backup at {directory.path / backup}")
        if entries[stage] is not None:
            guard = nullcontext()
            if possible_publication or recorded.get("publication") == "withdrawn":
                guard = guard_removal(directory, stage, identity(entries[stage]))
            with guard:
                data = _data(directory, stage)
                if data != after and not (recorded.get("publication") == "writing"
                                          and data is not None and after.startswith(data)):
                    raise ValueError(f"Retained stage with unexpected contents during rollback of {rel}: {directory.path / stage}")
                _remove(directory, stage, entries[stage])
