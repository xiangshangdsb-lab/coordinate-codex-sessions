"""Bounded, read-only access to ordinary text files in one designated workspace."""

from hashlib import sha256
import json
from pathlib import Path, PureWindowsPath
try:
    from ntpath import isreserved as windows_reserved
except ImportError:  # Python before 3.13
    def windows_reserved(name):
        return PureWindowsPath(name).is_reserved()


def tool(name, description, offset_description):
    return {"type": "function", "name": name, "description": description, "inputSchema": {
        "type": "object", "additionalProperties": False,
        "properties": {"path": {"type": "string", "description": "Path relative to the project root. Use . for root."},
                       "offset": {"type": "integer", "minimum": 0, "description": offset_description}},
        "required": ["path"]}}


SPEC = [
    tool("workspace_read", "Read a project text file. Returns its text, content hash and next character offset.",
         "Character offset from a previous read. Defaults to zero."),
    tool("workspace_list", "List entries in one project directory. Returns a page of names and types.",
         "Entry offset from a previous listing. Defaults to zero."),
]


def handle(name, arguments, cwd):
    if name not in {"workspace_read", "workspace_list"} or not isinstance(arguments, dict):
        raise ValueError("Unsupported workspace operation")
    raw = arguments.get("path")
    offset = arguments.get("offset", 0)
    if type(offset) is not int or offset < 0:
        raise ValueError("Offset must be a nonnegative integer")
    if not isinstance(raw, str) or not raw or "\0" in raw:
        raise ValueError("Specify a project-relative path")
    windows = PureWindowsPath(raw)
    if windows.anchor or ":" in raw or ".." in windows.parts or any(
        windows_reserved(part) for part in windows.parts
    ):
        raise ValueError("Specify a path inside this project")
    root = Path(cwd).resolve(strict=True)
    try:
        path = (root / raw).resolve(strict=True)
        relative = path.relative_to(root)
    except (ValueError, OSError, RuntimeError) as error:
        raise ValueError("Path is missing or outside this project") from error
    result = {"path": relative.as_posix(), "offset": offset}
    if name == "workspace_list":
        if not path.is_dir():
            raise ValueError("Path must be a directory")
        entries = sorted(path.iterdir(), key=lambda item: (item.name.casefold(), item.name))
        result["entries"] = [{"name": p.name, "type": "link" if p.is_symlink() else
                              ("directory" if p.is_dir() else "file")} for p in entries[offset:offset + 150]]
        end = offset + len(result["entries"])
        total = len(entries)
    else:
        if not path.is_file():
            raise ValueError("Path must be an ordinary text file")
        limit = 8 * 1024 * 1024
        if path.stat().st_size > limit:
            raise ValueError("File exceeds the 8 MiB text-reader limit")
        with path.open("rb") as stream:
            data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError("File exceeds the 8 MiB text-reader limit")
        encoding = "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
        try:
            contents = data.decode(encoding)
        except UnicodeError as error:
            raise ValueError("File requires a different reader or text encoding") from error
        if "\0" in contents:
            raise ValueError("File contains binary data")
        result["text"] = contents[offset:offset + 16000]
        result["sha256"] = sha256(data).hexdigest()
        end, total = offset + len(result["text"]), len(contents)
    result["next_offset"] = end if end < total else None
    return json.dumps(result, ensure_ascii=False)
