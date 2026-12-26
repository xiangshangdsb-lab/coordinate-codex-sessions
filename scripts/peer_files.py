"""Bounded, read-only access to ordinary text files in one designated workspace."""

from contextlib import ExitStack, contextmanager
import codecs
import ctypes
import errno
from hashlib import sha256
import json
import os
from pathlib import Path, PureWindowsPath
import stat
try:
    from ntpath import isreserved as windows_reserved
except ImportError:  # Python before 3.13
    def windows_reserved(name):
        return PureWindowsPath(name).is_reserved()


def identity(info):
    if info is None:
        return None
    if not info.st_ino:
        raise ValueError("The filesystem does not expose a stable file identity")
    return [info.st_dev, info.st_ino]


def linked(info):
    return (stat.S_ISLNK(info.st_mode)
            or bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT))


if os.name == "nt":
    from ctypes import wintypes
    import msvcrt

    _kernel = ctypes.WinDLL("kernel32.dll", use_last_error=True)
    _create_file = _kernel.CreateFileW
    _create_file.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                             ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    _create_file.restype = wintypes.HANDLE
    _close_handle = _kernel.CloseHandle
    _close_handle.argtypes = (wintypes.HANDLE,)
    _close_handle.restype = wintypes.BOOL
    _set_file_information = _kernel.SetFileInformationByHandle
    _set_file_information.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    _set_file_information.restype = wintypes.BOOL

    def _windows_handle(path, access, *, share=3):
        # Open the reparse point itself, and hold directory entries against
        # rename/deletion while resolving and operating on their descendants.
        handle = _create_file(str(path), access, share, None, 3, 0x02200000, None)
        if handle == ctypes.c_void_p(-1).value:
            code = ctypes.get_last_error()
            if code in (2, 3):
                raise FileNotFoundError(str(path))
            raise ctypes.WinError(code)
        return handle

    @contextmanager
    def _windows_fd(path, access):
        handle = _windows_handle(path, access)
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_BINARY | os.O_RDONLY)
        except BaseException:
            _close_handle(handle)
            raise
        try:
            yield handle, fd
        finally:
            os.close(fd)

    class _RenameInfo(ctypes.Structure):
        _fields_ = [("replace", wintypes.BOOL), ("root", wintypes.HANDLE),
                    ("length", wintypes.DWORD), ("name", ctypes.c_wchar * 1)]

    def _windows_rename(handle, path):
        name = str(path).encode("utf-16-le")
        size = _RenameInfo.name.offset + len(name) + ctypes.sizeof(ctypes.c_wchar)
        buffer = ctypes.create_string_buffer(max(size, ctypes.sizeof(_RenameInfo)))
        info = _RenameInfo.from_buffer(buffer)
        info.length = len(name)
        ctypes.memmove(ctypes.addressof(buffer) + _RenameInfo.name.offset, name, len(name))
        if not _set_file_information(handle, 3, buffer, size):
            raise ctypes.WinError(ctypes.get_last_error())
else:
    _libc = ctypes.CDLL(None, use_errno=True)
    _renameat2 = getattr(_libc, "renameat2", None)
    _renameatx = getattr(_libc, "renameatx_np", None)
    for _rename in (_renameat2, _renameatx):
        if _rename is not None:
            _rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int,
                                ctypes.c_char_p, ctypes.c_uint)

    def _unix_rename(directory, src, dest):
        rename = _renameat2 or _renameatx
        if rename is None:
            raise OSError(errno.ENOTSUP, "The filesystem has no exclusive rename support")
        # Linux RENAME_NOREPLACE, Darwin RENAME_EXCL.
        if rename(directory, os.fsencode(src), directory, os.fsencode(dest), 1 if _renameat2 else 4):
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code), dest)


class WorkspaceDirectory:
    """One open parent used for lookups and mutations, independent of its pathname."""

    def __init__(self, path, fd, names):
        self.path, self.fd, self.names = path, fd, names

    def info(self, name):
        if self.fd is False:
            return None
        try:
            return ((self.path / name).lstat() if self.fd is None
                    else os.stat(name, dir_fd=self.fd, follow_symlinks=False))
        except FileNotFoundError:
            return None

    def regular(self, name, *, links=(1,)):
        info = self.info(name)
        if info is not None:
            if linked(info) or not stat.S_ISREG(info.st_mode):
                raise ValueError(f"Expected an ordinary unlinked file at {name!r}")
            if info.st_nlink not in links:
                raise ValueError(f"Unexpected hard link at {name!r}")
        return info

    def read(self, name, limit, *, links=(1,)):
        before = self.regular(name, links=links)
        if before is None:
            return None, None
        if self.fd is None:
            handle = _windows_handle(self.path / name, 0x80000000)
            try:
                fd = msvcrt.open_osfhandle(handle, os.O_BINARY | os.O_RDONLY)
            except BaseException:
                _close_handle(handle)
                raise
        else:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.fd)
        with os.fdopen(fd, "rb") as stream:
            opened = os.fstat(fd)
            if (identity(opened) != identity(before) or linked(opened)
                    or not stat.S_ISREG(opened.st_mode) or opened.st_nlink not in links):
                raise ValueError(f"File identity changed before reading {name!r}")
            data = stream.read(limit + 1)
            after = os.fstat(fd)
            visible = self.regular(name, links=links)
            if (identity(visible) != identity(opened) or after.st_size != opened.st_size
                    or after.st_mtime_ns != opened.st_mtime_ns or after.st_ctime_ns != opened.st_ctime_ns):
                raise ValueError(f"File changed while reading {name!r}")
        if len(data) > limit:
            raise ValueError(f"File exceeds the {limit} byte text-reader limit: {name!r}")
        return data, before

    def listing(self):
        if self.fd is False:
            raise ValueError("Path must be a directory")
        return sorted(os.listdir(self.path if self.fd is None else self.fd),
                      key=lambda name: (name.casefold(), name))

    def create(self, name):
        if self.fd is None:
            return (self.path / name).open("xb")
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o666, dir_fd=self.fd)
        return os.fdopen(fd, "wb")

    def unlink(self, name):
        if self.fd is None:
            (self.path / name).unlink()
        else:
            os.unlink(name, dir_fd=self.fd)

    def remove(self, name, expected):
        if self.fd is None:
            with _windows_fd(self.path / name, 0x10080) as (handle, fd):
                if identity(os.fstat(fd)) != expected:
                    raise ValueError(f"File identity changed before removal: {name!r}")
                delete = ctypes.c_ubyte(1)
                if not _set_file_information(handle, 4, ctypes.byref(delete), ctypes.sizeof(delete)):
                    raise ctypes.WinError(ctypes.get_last_error())
            return
        if identity(self.info(name)) != expected:
            raise ValueError(f"File identity changed before removal: {name!r}")
        self.unlink(name)

    def set_mode(self, fd, mode):
        # Windows chmod only changes the read-only attribute. The transaction
        # rejects read-only preimages and creates a writable stage by default.
        if self.fd is not None:
            os.fchmod(fd, mode)

    def link(self, src, dest, expected):
        if self.fd is None:
            with _windows_fd(self.path / src, 0x80) as (_, fd):
                if identity(os.fstat(fd)) != expected:
                    raise ValueError(f"File identity changed before linking: {src!r}")
                os.link(self.path / src, self.path / dest, follow_symlinks=False)
        else:
            if identity(self.info(src)) != expected:
                raise ValueError(f"File identity changed before linking: {src!r}")
            os.link(src, dest, src_dir_fd=self.fd, dst_dir_fd=self.fd, follow_symlinks=False)

    def rename(self, src, dest, expected):
        if self.fd is None:
            with _windows_fd(self.path / src, 0x10080) as (handle, fd):
                if identity(os.fstat(fd)) != expected:
                    raise ValueError(f"File identity changed before renaming: {src!r}")
                _windows_rename(handle, self.path / dest)
        else:
            if identity(self.info(src)) != expected:
                raise ValueError(f"File identity changed before renaming: {src!r}")
            _unix_rename(self.fd, src, dest)
            observed = self.info(dest)
            if identity(observed) != expected:
                if observed is not None:
                    try:
                        _unix_rename(self.fd, dest, src)
                    except OSError as error:
                        raise ValueError(f"Concurrent replacement retained at {self.path / dest}") from error
                raise ValueError(f"File identity changed while renaming: {src!r}")


class Workspace:
    def __init__(self, cwd):
        self.path = Path(cwd).resolve(strict=True)
        self.root = None
        with self.directory(()) as directory:
            self.root = directory.names["."]

    @contextmanager
    def directory(self, parts, *, expected=None, create=None):
        """Open ancestors without following links, including above the workspace root."""
        expected = expected or {}
        path = Path(self.path.anchor)
        parents = self.path.parts[1:]
        names = {}
        fd = None
        with ExitStack() as pinned:
            for index, part in enumerate((None, *parents, *parts)):
                key = "/".join(parts[:index - len(parents)]) or "."
                inside = index >= len(parents)
                created = False
                if part is not None:
                    path /= part
                if fd is False:
                    names[key] = None
                    continue
                try:
                    current = self._open_directory(pinned, path, fd, part)
                except FileNotFoundError:
                    if not inside or key == "." or (key in expected and expected[key] is not None):
                        raise ValueError(f"Workspace directory identity changed at {path}") from None
                    if create is None:
                        names[key] = None
                        fd = False
                        continue
                    if fd is None:
                        path.mkdir()
                    else:
                        os.mkdir(part, dir_fd=fd)
                    current = self._open_directory(pinned, path, fd, part)
                    create(key, current[1])
                    created = True
                fd, observed = current
                if inside:
                    original = self.root if key == "." and self.root is not None else observed
                    if observed != original or (key in expected and observed != expected[key]
                                               and expected[key] is not None):
                        raise ValueError(f"Workspace directory identity changed at {path}")
                    if key in expected and expected[key] is None and not created:
                        raise ValueError(f"Workspace directory appeared after binding: {path}")
                    names[key] = observed
            yield WorkspaceDirectory(path, fd, names)

    @staticmethod
    def _open_directory(pinned, path, fd, part):
        if os.name == "nt":
            handle = _windows_handle(path, 0x80)
            pinned.callback(_close_handle, handle)
            info = path.lstat()
            current = None
        else:
            current = os.open(path if part is None else part,
                              os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            pinned.callback(os.close, current)
            info = os.fstat(current)
        if linked(info) or not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"Linked path or invalid workspace directory: {path}")
        return current, identity(info)


def bind_workspace(cwd):
    return Workspace(cwd)


_PAGE_SIZES = {"workspace_read": 16000, "workspace_list": 150}


def tool(name, description, unit):
    description += f" Use {unit} limit and next_offset. Defaults to a full page from 0."
    return {"type": "function", "name": name, "description": description, "inputSchema": {
        "type": "object", "additionalProperties": False,
        "properties": {"path": {"type": "string", "description": "Project-relative path (. for root)."},
                       "offset": {"type": "integer", "minimum": 0},
                       "limit": {"type": "integer", "minimum": 1, "maximum": _PAGE_SIZES[name]}},
        "required": ["path"]}}


SPEC = [
    tool("workspace_read", "Read text and full file SHA-256.", "character"),
    tool("workspace_list", "List directory names and types.", "entry"),
]


def _text_page(data, offset, limit):
    encoding = "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    decoder = codecs.getincrementaldecoder(encoding)()
    parts, total, binary = [], 0, False
    chunk_size = 64 * 1024
    try:
        for start in range(0, max(1, len(data)), chunk_size):
            text = decoder.decode(data[start:start + chunk_size], final=start + chunk_size >= len(data))
            # Decode every byte, even after the requested page, so invalid or
            # binary tails cannot make a partial file appear to be valid text.
            binary |= "\0" in text
            left, right = max(0, offset - total), max(0, offset + limit - total)
            if left < len(text) and right > left:
                parts.append(text[left:right])
            total += len(text)
    except UnicodeError as error:
        raise ValueError("File requires a different reader or text encoding") from error
    if binary:
        raise ValueError("File contains binary data")
    return "".join(parts), total


def handle(name, arguments, cwd):
    if name not in _PAGE_SIZES or not isinstance(arguments, dict):
        raise ValueError("Unsupported workspace operation")
    raw = arguments.get("path")
    offset = arguments.get("offset", 0)
    if type(offset) is not int or offset < 0:
        raise ValueError("Offset must be a nonnegative integer")
    maximum = _PAGE_SIZES[name]
    page_size = arguments.get("limit", maximum)
    if type(page_size) is not int or not 1 <= page_size <= maximum:
        raise ValueError(f"Limit must be an integer from 1 to {maximum}")
    if not isinstance(raw, str) or not raw or "\0" in raw:
        raise ValueError("Specify a project-relative path")
    windows = PureWindowsPath(raw)
    if windows.anchor or ":" in raw or ".." in windows.parts or any(
        windows_reserved(part) or part.endswith((" ", ".")) for part in windows.parts
    ):
        raise ValueError("Specify a path inside this project")
    workspace = cwd if isinstance(cwd, Workspace) else bind_workspace(cwd)
    parts = windows.parts
    result = {"path": "/".join(parts) or ".", "offset": offset}
    if name == "workspace_list":
        with workspace.directory(parts) as directory:
            entries = directory.listing()
            result["entries"] = []
            page = entries[offset:offset + page_size]
            for item in page:
                info = directory.info(item)
                if info is not None:
                    kind = "link" if linked(info) else "directory" if stat.S_ISDIR(info.st_mode) else "file"
                    result["entries"].append({"name": item, "type": kind})
        end = offset + len(page)
        total = len(entries)
    else:
        if not parts:
            raise ValueError("Path must be an ordinary text file")
        limit = 8 * 1024 * 1024
        with workspace.directory(parts[:-1]) as directory:
            data, _ = directory.read(parts[-1], limit)
        if data is None:
            raise ValueError("Path must be an ordinary text file")
        result["text"], total = _text_page(data, offset, page_size)
        result["sha256"] = sha256(data).hexdigest()
        end = offset + len(result["text"])
    result["next_offset"] = end if end < total else None
    return json.dumps(result, ensure_ascii=False, separators=(",", ":"))
