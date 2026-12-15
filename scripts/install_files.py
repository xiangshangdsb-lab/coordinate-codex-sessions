"""Guard install writes against concurrent editors and record interrupted installs."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import json
import os
from pathlib import Path
import stat
from uuid import uuid4

from develop_files import _link_refused, guard_removal, move_original, remove_unleased_stage
from peer_files import bind_workspace, linked
if os.name == "nt":
    from peer_files import _close_handle, _windows_handle


@dataclass(frozen=True)
class FileSnapshot:
    identity: tuple[int, int]
    mode: int
    data: bytes


def identity(info):
    return info.st_dev, info.st_ino


def snapshot(path, directory=None):
    try:
        info = path.lstat() if directory is None else directory.info(path.name)
    except FileNotFoundError:
        return None
    if info is None:
        return None
    if not stat.S_ISREG(info.st_mode) or linked(info):
        raise ValueError(f"Expected an ordinary installation file: {path}")
    flags = (os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
             | getattr(os, "O_NONBLOCK", 0))
    fd = directory.fd if directory is not None else None
    with os.fdopen(os.open(path if fd is None else path.name, flags, dir_fd=fd), "rb") as handle:
        opened = os.fstat(handle.fileno())
        if identity(opened) != identity(info):
            raise ValueError(f"File changed during installation: {path}")
        data = handle.read()
        read = os.fstat(handle.fileno())
    current = path.lstat() if directory is None else directory.info(path.name)
    if (current is None or identity(current) != identity(opened) or not stat.S_ISREG(current.st_mode) or linked(current)
            or (read.st_mtime_ns, read.st_size) != (opened.st_mtime_ns, opened.st_size)):
        raise ValueError(f"File changed during installation: {path}")
    return FileSnapshot(identity(opened), stat.S_IMODE(opened.st_mode), data)


def ensure_ready(pending):
    try:
        pending.lstat()
    except FileNotFoundError:
        return
    raise ValueError(f"Installation may be active or interrupted. Inspect {pending / 'operations.jsonl'} "
                     "and its recorded backups before retrying.")


def preflight(workspace, path):
    parts = path.relative_to(workspace.path).parts
    with workspace.directory(parts[:-1]) as directory:
        return snapshot(path, directory)


def record(log, **event):
    with log.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(event, ensure_ascii=False) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def move(source, destination, src, dst):
    if src.fd is None:
        os.rename(source, destination)
    else:
        os.rename(source.name, destination.name, src_dir_fd=src.fd, dst_dir_fd=dst.fd)


_publication = ContextVar("installer_publication", default=None)


def link(source, destination, src, dst):
    change = _publication.get()
    if change is not None:
        change.may_be_published = True
    try:
        if src.fd is None:
            os.link(source, destination)
        else:
            os.link(source.name, destination.name, src_dir_fd=src.fd, dst_dir_fd=dst.fd, follow_symlinks=False)
    except OSError as error:
        if change is not None and _link_refused(src, error):
            change.may_be_published = False
        raise


class Change:
    def __init__(self, workspace, path, old, data, log):
        self.workspace = workspace
        self.path = path
        self.old = old
        self.data = data
        self.parts = path.relative_to(workspace.path).parts[:-1]
        with workspace.directory(self.parts, create=lambda *_: None) as parent:
            self.private = parent.path / (".coordinate-install-" + uuid4().hex)
            if parent.fd is None:
                self.private.mkdir(mode=0o700)
            else:
                os.mkdir(self.private.name, mode=0o700, dir_fd=parent.fd)
            self.parents = parent.names
            self.private_identity = [*identity(parent.info(self.private.name))]
        self.stage = self.private / "new"
        self.backup = self.private / "original"
        self.undo = self.private / "unpublished"
        self.retained = log.parent / (self.private.name + ".original")
        self.held = self.private.with_name(self.private.name + ".held")
        record(log, path=str(path), backup=str(self.backup), stage=str(self.stage), undo=str(self.undo),
               retained=self.retained.name, stage_anchor=str(self.stage) + ".keep", held=str(self.held))
        self.written = None
        self.may_be_published = False
        self.backup_handle = None
        self.owned = {}

    @contextmanager
    def directories(self):
        leaf = (*self.parts, self.private.name)
        allowed = {**self.parents, "/".join(leaf): self.private_identity}
        with self.workspace.directory(self.parts, expected=self.parents) as parent:
            with self.workspace.directory(leaf, expected=allowed) as private:
                yield parent, private

    def close(self):
        if self.backup_handle is not None:
            _close_handle(self.backup_handle)
            self.backup_handle = None

    def publish(self):
        with self.directories() as (parent, private):
            if self.data is not None:
                with private.create(self.stage.name) as stream:
                    self.owned[self.stage.name] = list(identity(os.fstat(stream.fileno())))
                    stream.write(self.data)
                    stream.flush()
                    os.fsync(stream.fileno())
                    if self.old is not None and os.name != "nt":
                        os.fchmod(stream.fileno(), self.old.mode)
                if self.old is not None and os.name == "nt":
                    self.stage.chmod(self.old.mode)
                self.written = snapshot(self.stage, private)
            if snapshot(self.path, parent) != self.old:
                raise ValueError(f"File changed during installation: {self.path}")
            if self.old is not None:
                self.owned[self.backup.name] = list(self.old.identity)
                move(self.path, self.backup, parent, private)
                if os.name == "nt":
                    # Exclude open writers while retaining our ability to restore or clean.
                    self.backup_handle = _windows_handle(self.backup, 0x80000000, share=5)
                if snapshot(self.backup, private) != self.old:
                    raise ValueError(f"File changed during installation: {self.path}")
            if self.written is not None:
                # Publish only to a vacant name. A concurrent create wins.
                token = _publication.set(self)
                try:
                    link(self.stage, self.path, private, parent)
                finally:
                    _publication.reset(token)

    def verify(self):
        with self.directories() as (parent, private):
            if snapshot(self.path, parent) != self.written or snapshot(self.backup, private) != self.old:
                raise ValueError(f"File changed during installation: {self.path}")

    def rollback(self):
        with self.directories() as (parent, private):
            current = snapshot(self.path, parent)
            if self.may_be_published:
                if current != self.written:
                    raise ValueError(f"Cannot verify destination during rollback: {self.path}")
                self.owned[self.undo.name] = list(self.written.identity)
                move(self.path, self.undo, parent, private)
                if snapshot(self.undo, private) != self.written:
                    link(self.undo, self.path, private, parent)
                    raise ValueError(f"Concurrent edit was retained: {self.path}")
                current = None
            backup = snapshot(self.backup, private)
            if backup is not None:
                if current is not None:
                    raise ValueError(f"Concurrent file and original backup retained: {self.path}")
                if self.owned.get(self.backup.name) != list(backup.identity):
                    raise ValueError(f"Unknown original file retained: {self.backup}")
                # An existing editor may still be writing to the detached inode.
                # Restore the actual original in one exclusive rename, or keep it.
                with guard_removal(private, self.backup.name, backup.identity, preserved=True):
                    move_original(private, self.backup.name, parent, self.path.name, backup.identity)

    @contextmanager
    def pin_destination(self):
        if os.name == "nt" and self.written is not None:
            with self.workspace.directory(self.parts, expected=self.parents) as parent:
                with guard_removal(parent, self.path.name, self.written.identity, pin_name=True):
                    yield
        else:
            yield

    def verify_destination(self):
        with self.workspace.directory(self.parts, expected=self.parents) as parent:
            if snapshot(self.path, parent) != self.written:
                raise ValueError(f"Destination changed after commit: {self.path}")

    def clean(self, *, committed=False):
        keep_private = False
        with self.directories() as (parent, private), ExitStack() as guards:
            if committed and self.old is not None and self.backup_handle is None:
                guards.enter_context(guard_removal(private, self.backup.name, self.old.identity, preserved=True))
            writers_excluded = True
            if self.may_be_published:
                writers_excluded = guards.enter_context(guard_removal(
                    private, self.stage.name, self.written.identity, preserved=committed))
                if snapshot(self.stage, private) != self.written:
                    raise ValueError(f"Changed installation file retained: {self.stage}")
            if committed and snapshot(self.backup, private) != self.old:
                raise ValueError(f"Original changed after commit and was retained: {self.backup}")
            if committed and snapshot(self.path, parent) != self.written:
                raise ValueError(f"Destination changed after commit: {self.path}")
            for item in (self.undo, self.backup, self.stage):
                if private.info(item.name) is not None:
                    expected = self.owned.get(item.name)
                    if expected is None:
                        raise ValueError(f"Unknown installation file retained: {item}")
                    if item == self.backup and committed and (os.name != "nt" or self.written is None):
                        with bind_workspace(self.retained.parent).directory(()) as archive:
                            if expected[0] == archive.names["."][0]:
                                move_original(private, item.name, archive, self.retained.name, expected)
                            else:
                                # A same-inode backup cannot move across mounts.
                                # The receipt also records its original private name.
                                keep_private = True
                    elif item == self.stage and not writers_excluded:
                        remove_unleased_stage(parent, self.path.name, private, item.name, self.held.name, expected)
                    else:
                        private.remove(item.name, expected)
        self.close()
        if keep_private:
            return
        with self.workspace.directory(self.parts, expected=self.parents) as parent:
            observed = parent.info(self.private.name)
            if observed is None or [*identity(observed)] != self.private_identity:
                raise ValueError(f"Installation directory changed: {self.private}")
            if parent.fd is None:
                self.private.rmdir()
            else:
                os.rmdir(self.private.name, dir_fd=parent.fd)


def commit(workspace, pending, changes):
    if not changes:
        return
    try:
        pending.mkdir(mode=0o700)
    except FileExistsError:
        ensure_ready(pending)
        raise
    log = pending / "operations.jsonl"
    entries = []
    try:
        record(log, status="writing", paths=[str(path) for path, _, _ in changes])
        for path, old, data in changes:
            change = Change(workspace, path, old, data, log)
            entries.append(change)
            change.publish()
        for change in entries:
            change.verify()
        record(log, status="committed")
    except BaseException:
        errors = []
        for change in reversed(entries):
            try:
                change.rollback()
                change.clean()
            except (OSError, ValueError) as error:
                errors.append(str(error))
            finally:
                change.close()
        if errors:
            raise ValueError(f"Installation is interrupted; inspect {log}. " + " | ".join(errors))
        log.unlink(missing_ok=True)
        pending.rmdir()
        raise
    try:
        with ExitStack() as guards:
            ready, errors = [], []
            for change in entries:
                try:
                    guards.enter_context(change.pin_destination())
                    change.verify()
                except (OSError, ValueError) as error:
                    errors.append(str(error))
                else:
                    ready.append(change)
            for change in ready:
                try:
                    change.clean(committed=True)
                except (OSError, ValueError) as error:
                    errors.append(str(error))
            if errors:
                raise ValueError(" | ".join(errors))
            for change in ready:
                change.verify_destination()
            if any(change.old is not None and (os.name != "nt" or change.written is None) for change in entries):
                # Keep the path map and the original inodes together. A fresh
                # pending directory can then be used by the next installation.
                archive = pending.with_name(pending.name + "-recovery-" + uuid4().hex)
                with workspace.directory(pending.relative_to(workspace.path).parts[:-1]) as parent:
                    move_original(parent, pending.name, parent, archive.name, identity(parent.info(pending.name)))
            else:
                log.unlink()
                pending.rmdir()
    except (OSError, ValueError) as error:
        raise ValueError(f"Installation is committed; inspect {log} for unfinished cleanup. {error}") from error
    finally:
        for change in entries:
            change.close()
