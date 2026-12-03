"""Validate and install independently reviewed UTF-8 text edits."""

from __future__ import annotations

import base64
import codecs
from contextvars import ContextVar
import hashlib
import os
import re
import stat
from peer_files import windows_reserved


MAX_BYTES = 2 * 1024 * 1024
PROTECTED = {".git", ".hg", ".svn", ".codex", ".agents", ".ssh", ".gnupg",
             ".aws", ".azure", ".kube", ".npmrc", ".netrc", "_netrc", "agents.md",
             "claude.md", "id_rsa", "id_ed25519"}


# A legacy entry point can set its original journal naming convention while recovering.
file_prefix = ContextVar("codex_transaction_prefix", default=".codex-wave-")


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
    try:
        with path.open("rb") as stream:
            data = stream.read(MAX_BYTES + 1)
    except FileNotFoundError:
        return None
    if len(data) > MAX_BYTES:
        raise ValueError(f"Text file exceeds {MAX_BYTES} bytes: {path.name}")
    return data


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
    for hunk in hunks:
        before, after = hunk["before"], hunk["after"]
        if not isinstance(before, str) or not isinstance(after, str) or "\x00" in before + after:
            raise ValueError("Expected text replacements")
        if crlf:
            before = before.replace("\r\n", "\n").replace("\n", "\r\n")
            after = after.replace("\r\n", "\n").replace("\n", "\r\n")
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


def restore_name(backup, dest):
    """Link exclusively so an unrelated concurrent create wins."""
    if os.name == "nt":
        os.rename(backup, dest)
        return
    os.link(backup, dest)
    backup.unlink()


def install_one(root, rel, before, after, nonce):
    """Keep the detached preimage recoverable across a process or system interruption."""
    if not re.fullmatch(r"[0-9a-f]{32}(?:-undo)?", nonce):
        raise ValueError("Invalid transaction file identifier")
    path = target(root, rel, nonce)
    backup = transaction_file(path, nonce, ".original")
    stage = transaction_file(path, nonce, ".stage")
    if stage.is_symlink() or backup.is_symlink():
        raise ValueError(f"Unexpected linked transaction file for {rel}")
    if stage.exists() and path.exists() and stage.samefile(path):
        if read_bytes(path) == after:
            return
        raise ValueError(f"Subsequent concurrent change in {rel}")
    # The nonce is unique per changed file. A backup left by our previous run
    # may be the only copy of an edit made immediately before our rename.
    if backup.exists() and read_bytes(backup) != before:
        if not path.exists():
            restore_name(backup, path)
        raise ValueError(f"Concurrent edit in {rel}; existing contents retained")
    actual = read_bytes(path)
    if actual != before and not (actual is None and backup.exists()):
        raise ValueError(f"Changed since dispatch: {rel}")
    if before is not None and path.exists() and not path.stat().st_mode & 0o222:
        raise ValueError(f"File is read-only: {rel}")
    if stage.exists():
        # An interruption while filling the private stage can leave a partial file.
        stage.unlink()
    path.parent.mkdir(parents=True, exist_ok=True)
    path = target(root, rel)
    mode = None
    if before is not None:
        if not backup.exists():
            os.rename(path, backup)
        if read_bytes(backup) != before:
            if not path.exists():
                restore_name(backup, path)
            raise ValueError(f"Concurrent edit in {rel}; existing contents retained")
        mode = stat.S_IMODE(backup.stat().st_mode)
    try:
        with stage.open("xb") as stream:
            stream.write(after)
            stream.flush()
            os.fsync(stream.fileno())
        if mode is not None:
            os.chmod(stage, mode)
        # Destination must still be absent; never replace a concurrent writer.
        os.link(stage, path)
    except BaseException:
        if backup.exists() and not path.exists():
            restore_name(backup, path)
        raise


def rollback_one(root, change):
    rel = change["path"]
    path = target(root, rel, change["nonce"])
    after = decode(change["after"])
    backup = transaction_file(path, change["nonce"], ".original")
    stage = transaction_file(path, change["nonce"], ".stage")
    undo = transaction_file(path, change["nonce"], "-undo.original")
    # The stage supplies inode identity. Even a same-content file created by
    # another writer must never be deleted on rollback.
    if (stage.exists() and path.exists() and stage.samefile(path)
            and read_bytes(path) == after and not undo.exists()):
        os.rename(path, undo)
    if undo.exists():
        if not (stage.exists() and stage.samefile(undo) and read_bytes(undo) == after):
            if not path.exists():
                restore_name(undo, path)
            raise ValueError(f"Concurrent edit retained during rollback of {rel}")
        undo.unlink()
    if stage.exists():
        if (read_bytes(stage) != after and (not path.exists() or not stage.samefile(path))):
            raise ValueError(f"Retained modified stage at {stage}")
        stage.unlink()
    if backup.exists():
        if not path.exists():
            restore_name(backup, path)
        elif path.samefile(backup):
            backup.unlink()
        else:
            raise ValueError(f"Retained concurrent file and backup at {backup}")
