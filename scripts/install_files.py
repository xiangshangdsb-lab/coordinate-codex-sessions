"""Guard install writes against concurrent editors and record interrupted installs."""

from contextlib import contextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
import stat
from uuid import uuid4

from peer_files import linked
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


def link(source, destination, src, dst):
    if src.fd is None:
        os.link(source, destination)
    else:
        os.link(source.name, destination.name, src_dir_fd=src.fd, dst_dir_fd=dst.fd, follow_symlinks=False)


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
        record(log, path=str(path), backup=str(self.backup), stage=str(self.stage), undo=str(self.undo))
        self.written = None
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
                link(self.stage, self.path, private, parent)

    def verify(self):
        with self.directories() as (parent, private):
            if snapshot(self.path, parent) != self.written or snapshot(self.backup, private) != self.old:
                raise ValueError(f"File changed during installation: {self.path}")

    def rollback(self):
        with self.directories() as (parent, private):
            current = snapshot(self.path, parent)
            if self.written is not None and current == self.written:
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
                link(self.backup, self.path, private, parent)

    def clean(self, *, committed=False):
        with self.directories() as (_parent, private):
            if committed and snapshot(self.backup, private) != self.old:
                raise ValueError(f"Original changed after commit and was retained: {self.backup}")
            for item in (self.undo, self.backup, self.stage):
                if private.info(item.name) is not None:
                    expected = self.owned.get(item.name)
                    if expected is None:
                        raise ValueError(f"Unknown installation file retained: {item}")
                    private.remove(item.name, expected)
        self.close()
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
        for change in entries:
            change.clean(committed=True)
    except (OSError, ValueError) as error:
        raise ValueError(f"Installation is committed; inspect {log} for unfinished cleanup. {error}") from error
    finally:
        for change in entries:
            change.close()
    log.unlink()
    pending.rmdir()
