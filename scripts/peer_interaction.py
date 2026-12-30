"""Relay Codex server requests and acknowledge verified results for an owned run."""

import argparse
import errno
import json
import os
from pathlib import Path
import sys
from threading import Lock
from uuid import UUID, uuid4


MCP = "mcpServer/elicitation/request"
USER_INPUT = "item/tool/requestUserInput"
PERMISSIONS = "item/permissions/requestApproval"
COMMAND = "item/commandExecution/requestApproval"
FILE_CHANGE = "item/fileChange/requestApproval"
LEGACY = {"execCommandApproval", "applyPatchApproval"}
SUPPORTED = {MCP, USER_INPUT, PERMISSIONS, COMMAND, FILE_CHANGE, *LEGACY}
MAX_JSON = 256 * 1024


def _external_notifier():
    """Leave host lifecycle handlers and unrecognized configurations alone."""
    try:
        import tomllib

        home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
        config = home / "config.toml"
        if not home.is_absolute() or not config.is_file():
            return False
        with config.open("rb") as stream:
            command = tomllib.load(stream).get("notify")
    except (ImportError, OSError, ValueError, RecursionError):
        return False
    if not isinstance(command, list) or not command or not all(isinstance(arg, str) for arg in command):
        return False
    # Computer Use receives turn-ended for cleanup. It can wrap another notifier.
    program = command[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
    return bool(program and not program.startswith(("codex-computer-use", "skycomputeruseclient"))
                and "turn-ended" not in command)


class MemberNotifications:
    def __init__(self, managed):
        self.enabled = managed and os.environ.get("CODEX_TEAM_KEEP_NOTIFICATIONS") != "1"
        self.revisions = {}
        self.verified = {}
        self.finals = {}
        self.pending = {}
        self.status = {}

    def options(self):
        # The override applies only to this private worker process.
        return ("-c", "notify=[]") if self.enabled and _external_notifier() else ()

    def observe(self, params, active):
        root = params.get("threadId")
        if (not self.enabled or not isinstance(root, str) or root not in active
                or root == os.environ.get("CODEX_THREAD_ID")):
            return
        state = params.get("readState")
        if not isinstance(state, dict):
            return
        position, revision = state.get("firstUnread"), state.get("revision")
        if (not isinstance(position, dict) or position.get("type") != "turn"
                or not isinstance(position.get("turnId"), str)
                or not isinstance(revision, str) or not revision.strip()):
            return
        # Never adopt a newer revision to retry an older result. The server
        # rejects a stale revision if a user mark or another turn intervenes.
        key = (root, position["turnId"])
        self.revisions.setdefault(key, revision)
        return key

    def note_final(self, key, item):
        """A conflicting explicit final disqualifies this turn even before permission verification."""
        if (not self.enabled or not isinstance(item, dict) or item.get("type") != "agentMessage"
                or item.get("phase") != "final_answer"):
            return
        text = item.get("text")
        if (not isinstance(text, str) or not text.strip()
                or (item.get("threadId", key[0]), item.get("turnId", key[1])) != key
                or self.finals.setdefault(key, text) != text):
            self.finals[key] = None
            self.verified.pop(key, None)

    def clear_batch(self):
        self.finals.clear()
        self.verified.clear()
        self.revisions.clear()

    def take(self, key):
        revision = self.revisions.pop(key, None)
        if revision is not None:
            return {"threadId": key[0], "expectedRevision": revision, "operation": {"type": "read"}}

    def accept(self, message):
        request = message.get("id")
        if "method" in message or type(request) is not int or request not in self.pending:
            return False
        key = self.pending.pop(request)
        result = message.get("result")
        state = result.get("readState") if isinstance(result, dict) else None
        confirmed = ("error" not in message and isinstance(state, dict)
                     and isinstance(state.get("revision"), str) and bool(state["revision"].strip())
                     and "firstUnread" in state and state["firstUnread"] is None)
        self.status[key] = "read" if confirmed else "unconfirmed"
        return True


if os.name == "nt":
    import ctypes
    from ctypes import wintypes
    import msvcrt

    class _Overlapped(ctypes.Structure):
        _fields_ = [("internal", ctypes.c_size_t), ("internal_high", ctypes.c_size_t),
                    ("offset", wintypes.DWORD), ("offset_high", wintypes.DWORD),
                    ("event", wintypes.HANDLE)]

    _kernel = ctypes.WinDLL("kernel32.dll", use_last_error=True)
    _lock_file = _kernel.LockFileEx
    _lock_file.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
                          wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_Overlapped))
    _lock_file.restype = wintypes.BOOL


def _lock_owner(stream, *, shared=False):
    stream.seek(0)
    if os.name == "nt":
        # msvcrt's read-lock flag is also exclusive. Use a real shared lock
        # for probes so concurrent readers cannot impersonate a live owner.
        overlapped = _Overlapped()
        if not _lock_file(msvcrt.get_osfhandle(stream.fileno()), 1 if shared else 3,
                          0, 1, 0, ctypes.byref(overlapped)):
            error = ctypes.get_last_error()
            if error == 33:  # ERROR_LOCK_VIOLATION
                return False
            raise ctypes.WinError(error)
    else:
        import fcntl
        try:
            fcntl.flock(stream, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        except OSError as error:
            if error.errno in (errno.EACCES, errno.EAGAIN):
                return False
            raise
    return True


class RequestOwner:
    """One transport's lifetime, including requests still being published."""

    def __init__(self, directory):
        self.directory = directory
        self.token = uuid4().hex
        self._guard = Lock()
        self._closed = False
        self._stream = None

    @property
    def closed(self):
        with self._guard:
            return self._closed

    def acquire(self):
        with self._guard:
            if self._closed:
                raise ValueError("The peer interaction owner is no longer active")
            if self._stream is not None:
                return
        # The caller bounds this I/O. Never hold the handoff guard while
        # opening or writing a file, so close can abandon a slow acquisition.
        path = self.directory / f".{self.token}.owner.lock"
        stream = os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600), "r+b", buffering=0)
        try:
            stream.write(b"0")
            if not _lock_owner(stream):
                raise ValueError("The peer interaction owner lock is already held")
            with self._guard:
                if self._closed:
                    raise ValueError("The peer interaction owner is no longer active")
                self._stream = stream
                stream = None
        finally:
            if stream is not None:
                stream.close()

    def close(self):
        with self._guard:
            self._closed = True
            stream, self._stream = self._stream, None
        if stream is not None:
            stream.close()
        # Keep the lock path: replacing or unlinking it could split ownership
        # across inodes. An unlocked file also survives an abrupt process exit.


def _owner_active(directory, record):
    if "_owner" not in record:
        return True  # Requests written by older coordinators remain usable.
    owner = record["_owner"]
    if not isinstance(owner, str) or UUID(owner).hex != owner:
        raise ValueError("Invalid peer interaction owner")
    try:
        stream = (directory / f".{owner}.owner.lock").open("rb")
    except FileNotFoundError:
        return False
    with stream:
        return not _lock_owner(stream, shared=True)


def same_json(left, right):
    """Match nested protocol values without Python's True == 1 coercion."""
    return json.dumps(left, sort_keys=True, allow_nan=False) == json.dumps(right, sort_keys=True, allow_nan=False)


def _validate(method, params, response):
    if not isinstance(response, dict):
        raise ValueError("A peer response must be a JSON object")
    if method == MCP:
        action = response.get("action")
        if (response.keys() - {"action", "content", "_meta"}
                or action not in ("accept", "decline", "cancel")
                or (action != "accept" and response.get("content") is not None)
                or (action == "accept" and params.get("mode") != "url"
                    and not isinstance(response.get("content"), dict))):
            raise ValueError("Expected an elicitation action and, for accepted forms, structured content")
    elif method == USER_INPUT:
        answers = response.get("answers")
        questions = {question["id"] for question in params.get("questions", [])}
        if (set(response) != {"answers"} or not isinstance(answers, dict)
                or set(answers) - questions or any(
                    not isinstance(answer, dict) or set(answer) != {"answers"}
                    or not isinstance(answer["answers"], list)
                    or any(not isinstance(text, str) for text in answer["answers"])
                    for answer in answers.values())):
            raise ValueError("Provide answers keyed by the IDs of the offered questions")
    elif method == PERMISSIONS:
        granted = response.get("permissions")
        requested = params.get("permissions", {})
        if (response.keys() - {"permissions", "scope", "strictAutoReview"}
                or response.get("scope", "turn") not in ("turn", "session")
                or ("strictAutoReview" in response and not isinstance(response["strictAutoReview"], bool))
                or not isinstance(granted, dict)
                or not isinstance(requested, dict)
                or any(key not in requested or not same_json(requested[key], value)
                       for key, value in granted.items())):
            raise ValueError("Permission grants must be drawn from the server request and use an offered scope")
    elif method in {COMMAND, FILE_CHANGE, *LEGACY}:
        decision = response.get("decision")
        modern = ("accept", "acceptForSession", "decline", "cancel")
        legacy = ("approved", "approved_for_session", "abort")
        choices = params.get("availableDecisions")
        if choices is not None:
            allowed = isinstance(choices, list) and (
                any(same_json(decision, choice) for choice in choices) or (not choices and decision == "cancel"))
        elif method in LEGACY:
            allowed = decision in legacy or (
                isinstance(decision, dict) and set(decision) == {"denied"}
                and isinstance(decision["denied"], dict)
                and isinstance(decision["denied"].get("rejection"), str))
        else:
            allowed = decision in modern
        if set(response) != {"decision"} or not allowed:
            raise ValueError("Choose a decision offered by the approval request")
    else:
        raise ValueError("This request type cannot be answered through the coordinator")


def canceled(method):
    if method == MCP:
        return {"action": "cancel", "content": None}
    if method == USER_INPUT:
        return {"answers": {}}
    if method == PERMISSIONS:
        return {"permissions": {}, "scope": "turn"}
    return {"decision": "abort" if method in LEGACY else "cancel"}


def _decode_json(data):
    try:
        return json.loads(data)
    except RecursionError as exc:
        raise ValueError("Peer interaction JSON is nested too deeply") from exc


def _read(path):
    try:
        stream = path.open("rb")
    except PermissionError:
        # Windows can deny an open racing with deletion. Treat it as missing
        # only when a fresh lookup confirms that the path has disappeared.
        try:
            path.stat()
        except FileNotFoundError:
            raise
        except OSError:
            pass
        raise
    with stream:
        data = stream.read(MAX_JSON + 1)
    if len(data) > MAX_JSON:
        raise ValueError("Peer interaction exceeds 256 KiB")
    return _decode_json(data)


def _publish(path, value):
    data = json.dumps(value, ensure_ascii=False).encode("utf-8")
    if len(data) > MAX_JSON:
        raise ValueError("Peer interaction exceeds 256 KiB")
    temporary = path.with_name("." + uuid4().hex + ".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        # Link without replacing an answer already submitted by the coordinator.
        os.link(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def publish_request(directory, message, *, owner=None):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    ticket = uuid4().hex
    record = {
        "id": ticket, "method": message["method"], "params": message["params"],
    }
    if owner is not None:
        if owner.directory != directory:
            raise ValueError("The peer interaction owner belongs to another directory")
        owner.acquire()
        record["_owner"] = owner.token
    try:
        _publish(directory / f"{ticket}.request.json", record)
    finally:
        if owner is not None and owner.closed:
            try:
                retire(directory, ticket)
            except OSError:
                pass  # An inactive owner keeps a late request unanswerable.
    return ticket


def pending_requests(directory):
    requests = []
    for path in sorted(directory.glob("*.request.json")):
        try:
            record = _read(path)
        except FileNotFoundError:
            continue
        if _owner_active(directory, record) and not (directory / f"{record['id']}.response.json").exists():
            requests.append({key: value for key, value in record.items() if key != "_owner"})
    return requests


def respond(directory, ticket, response):
    if not isinstance(ticket, str) or UUID(ticket).hex != ticket:
        raise ValueError("Expected the exact request ID returned by this run")
    request_path = directory / f"{ticket}.request.json"
    response_path = directory / f"{ticket}.response.json"
    request = _read(request_path)
    if not _owner_active(directory, request):
        raise ValueError("The peer interaction owner is no longer active")
    _validate(request["method"], request["params"], response)
    _publish(response_path, response)
    active = _owner_active(directory, request)
    if not request_path.exists() or not active:
        response_path.unlink(missing_ok=True)  # The server resolved it concurrently.
    if not active:
        raise ValueError("The peer interaction owner is no longer active")


def get_response(directory, ticket, message):
    path = directory / f"{ticket}.response.json"
    try:
        response = _read(path)
    except FileNotFoundError:
        return None
    _validate(message["method"], message["params"], response)
    return response


def retire(directory, ticket):
    (directory / f"{ticket}.request.json").unlink(missing_ok=True)
    (directory / f"{ticket}.response.json").unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--respond", help="Reply to this request with a protocol JSON object on stdin")
    args = parser.parse_args()
    directory = args.run_dir.resolve(strict=True) / "interactions"
    try:
        if args.respond:
            answer = sys.stdin.buffer.read(MAX_JSON + 1)
            if len(answer) > MAX_JSON:
                raise ValueError("Peer interaction exceeds 256 KiB")
            respond(directory, args.respond, _decode_json(answer))
            result = {"status": "submitted", "request_id": args.respond}
        else:
            result = {"requests": pending_requests(directory)}
        print(json.dumps(result, ensure_ascii=False))
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
