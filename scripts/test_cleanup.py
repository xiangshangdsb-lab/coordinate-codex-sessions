"""Run a disposable Codex Team V1 test and clean its registered sessions."""

import argparse
from contextlib import closing, contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
import sys
import time
from uuid import UUID

from auto import load, run_lock, write_json
from test_session_store import clean_registered

RUN_ENV = "CODEX_TEAM_TEST_RUN"
TOKEN_ENV = "CODEX_TEAM_TEST_TOKEN"


def _uuid(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ValueError("Expected a canonical Codex thread UUID")
    return value


def _home():
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()


def _cli_home_identity(path):
    if path.resolve(strict=True) != path or not path.is_dir():
        raise ValueError("The private CLI home is missing or linked")
    info = path.stat()
    return [info.st_dev, info.st_ino]


def _private_mkdir(path):
    if os.name != "nt":
        path.mkdir(mode=0o700)
        return

    # Set a private inheritable DACL even when Python ignores mkdir mode.
    import ctypes
    from ctypes import wintypes

    class SecurityAttributes(ctypes.Structure):
        _fields_ = [("length", wintypes.DWORD), ("descriptor", wintypes.LPVOID),
                    ("inherit_handle", wintypes.BOOL)]

    convert = ctypes.WinDLL("advapi32", use_last_error=True).ConvertStringSecurityDescriptorToSecurityDescriptorW
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateDirectoryW
    release = kernel.LocalFree
    convert.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(wintypes.LPVOID),
                        ctypes.POINTER(wintypes.DWORD)]
    create.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(SecurityAttributes)]
    release.argtypes = [wintypes.LPVOID]
    release.restype = wintypes.LPVOID
    descriptor = wintypes.LPVOID()
    if not convert("D:P(A;OICI;FA;;;OW)(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)", 1,
                   ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        attributes = SecurityAttributes(ctypes.sizeof(SecurityAttributes), descriptor, False)
        if not create(str(path), ctypes.byref(attributes)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        release(descriptor)


@contextmanager
def _receipt_lock(directory):
    # A separate lock lets the child register while the launcher owns the run lock.
    with (directory / "receipts.lock").open("r+b") as stream:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def _run_record(directory):
    info = directory.stat()
    if os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise ValueError("The test run directory must be private to its owner")
    run = load(directory / "run.json")
    if (run["version"] != 1 or run["directory"] != str(directory)
            or run["identity"] != [info.st_dev, info.st_ino]):
        raise ValueError("The test run directory does not match its creation record")
    return run


def _verify_target_paths(directory, run):
    # A missing or replaced CLI home blocks cleanup, but cannot invalidate an
    # already sealed test outcome in the original receipt directory.
    home, workspace = Path(run["home"]), Path(run["workspace"])
    if (not home.is_absolute() or not workspace.is_absolute()
            or home.resolve() != home or workspace.resolve() != workspace
            or directory.is_relative_to(workspace)):
        raise ValueError("The test home or workspace no longer matches its recorded path")
    if "cli_home_identity" in run and (
            home != directory / "cli-home" or _cli_home_identity(home) != run["cli_home_identity"]):
        raise ValueError("The private CLI home no longer matches its creation record")


def _run_id(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _receipt_directory(directory):
    path = directory / "receipts"
    if path.resolve(strict=True) != path or not path.is_dir():
        raise ValueError("The test receipt directory changed")
    return path


def _read_receipt(path, run, ended):
    thread_id = _uuid(path.stem)
    if path.suffix != ".json" or path.is_symlink() or not path.is_file():
        raise ValueError(f"Invalid creation receipt for {thread_id}")
    receipt = load(path)
    if (receipt["run_id"] != run["run_id"]
            or receipt["thread_id"] != thread_id
            or not run["started"] <= receipt["registered"] <= ended):
        raise ValueError(f"Invalid creation receipt for {thread_id}")
    return thread_id


def record_created(workspace, thread_id):
    """Record a trusted fresh thread/start or thread.started receipt for this test."""
    marker = os.environ.get(RUN_ENV)
    if not marker:
        return
    directory = Path(marker)
    if not directory.is_absolute() or directory.resolve(strict=True) != directory:
        raise ValueError("The test run path must be absolute and canonical")
    thread_id = _uuid(thread_id)
    run = _run_record(directory)
    _verify_target_paths(directory, run)
    if (run["run_id"] != _run_id(os.environ.get(TOKEN_ENV, ""))
            or Path(workspace).resolve(strict=True) != Path(run["workspace"])
            or _home() != Path(run["home"])):
        raise ValueError("The creation receipt does not belong to this test run")
    if thread_id in run["protected"]:
        raise ValueError("The test coordinator and its ancestors are protected")
    with _receipt_lock(directory):
        if (directory / "seal.json").exists():
            raise ValueError("The test run is already sealed")
        registered = time.time()
        if registered < run["started"]:
            raise ValueError("The creation receipt predates this test run")
        path = _receipt_directory(directory) / f"{thread_id}.json"
        try:
            with path.open("x", encoding="utf-8") as stream:
                json.dump({"run_id": run["run_id"], "thread_id": thread_id,
                           "registered": registered}, stream)
                stream.flush()
                os.fsync(stream.fileno())
        except FileExistsError:
            _read_receipt(path, run, registered)


def _protected_threads(home, coordinator):
    if coordinator is None:
        return []
    state = home / "state_5.sqlite"
    if not state.exists():
        return [coordinator]
    with closing(sqlite3.connect(state.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        rows = db.execute("""
            WITH RECURSIVE lineage(id) AS (
                VALUES (?)
                UNION
                SELECT edge.parent_thread_id
                FROM thread_spawn_edges AS edge JOIN lineage
                  ON edge.child_thread_id = lineage.id
            )
            SELECT id FROM lineage
        """, (coordinator,))
        return sorted(_uuid(thread_id) for (thread_id,) in rows)


def _receipt_roots(directory, run, ended):
    if not math.isfinite(ended) or not run["started"] <= ended:
        raise ValueError("The test run has an invalid end time")
    return sorted(_read_receipt(path, run, ended) for path in _receipt_directory(directory).iterdir())


def _run_command(command, workspace, env):
    try:
        child = subprocess.Popen(command, cwd=workspace, env=env, shell=False)
    except (OSError, ValueError) as exc:
        return {"status": "failed", "exit_code": None, "reason": str(exc)}

    interrupted = False
    while True:
        try:
            code = child.wait()
            break
        except KeyboardInterrupt:
            # The launcher cannot seal while the test process may still be running.
            interrupted = True
    result = {"status": "failed" if code or interrupted else "passed", "exit_code": code}
    if interrupted:
        result["reason"] = "Interrupted while waiting for the test process"
    return result


def _valid_test(test):
    if not isinstance(test, dict) or "exit_code" not in test:
        return False
    code = test["exit_code"]
    if code is not None and type(code) is not int:
        return False
    if test.get("status") == "passed":
        return code == 0
    # Launch failures (None) and interrupted waits (possibly zero) include a reason.
    return test.get("status") == "failed" and (
        code not in (None, 0) or isinstance(test.get("reason"), str))


def _save_result(directory, result):
    receipt_path = directory / "result.json"
    try:
        write_json(receipt_path, result)
    except (OSError, KeyboardInterrupt) as exc:
        result["cleanup"] = {
            **result["cleanup"],
            "status": "pending",
            "result_write_error": f"Could not save {receipt_path}: {str(exc) or type(exc).__name__}",
        }
    except Exception as exc:
        result["cleanup"] = {"status": "pending", "reason": f"Could not save {receipt_path}: {exc}"}
    return result


def _finish(directory, run):
    seal_path = directory / "seal.json"
    receipt_path = directory / "result.json"
    try:
        seal = load(seal_path)
        if seal["run_id"] != run["run_id"]:
            raise ValueError("The seal does not belong to this test run")
        if not _valid_test(seal.get("test")):
            raise ValueError("The seal has no valid test outcome")
    except (OSError, KeyError, TypeError, ValueError) as error:
        # A previous result can attest the test exit, never authorize deletion.
        if receipt_path.is_file():
            prior = load(receipt_path)
            if (isinstance(prior, dict) and prior.get("run_id") == run["run_id"]
                    and prior.get("directory") == str(directory) and _valid_test(prior.get("test"))):
                pending = {**prior, "cleanup": {"status": "pending", "reason": f"Unverified seal: {error}"}}
                return _save_result(directory, pending)
        raise
    result = {"directory": str(directory), **seal}
    try:
        _verify_target_paths(directory, run)
        roots = seal["roots"]
        if roots is None:
            raise ValueError(seal["receipt_error"])
        if roots != _receipt_roots(directory, run, seal["ended"]):
            raise ValueError("The creation receipts differ from the sealed root list")

        cleanup = {"status": "complete", "targets": {}}
        if roots:
            home, workspace = Path(run["home"]), Path(run["workspace"])
            blocked = set(run["protected"]) | set(_protected_threads(home, run["coordinator"]))
            if blocked.intersection(roots):
                raise ValueError("Protected coordinator lineage overlaps the sealed root list")
            options = {"cli_only": True} if "cli_home_identity" in run else {}
            cleanup = clean_registered(home, workspace, roots, run["started"], seal["ended"], directory, **options)
            if not isinstance(cleanup, dict) or cleanup.get("status") not in ("complete", "pending"):
                raise ValueError("Cleanup did not return a verification status")
    except (Exception, KeyboardInterrupt) as exc:
        cleanup = {"status": "pending", "reason": str(exc) or type(exc).__name__}

    result["cleanup"] = cleanup
    return _save_result(directory, result)


def _run(directory, workspace, command, *, cli_only=False):
    workspace = workspace.expanduser().resolve(strict=True)
    requested = directory.expanduser().absolute()
    directory = requested.parent.resolve(strict=True) / requested.name
    if not workspace.is_dir() or directory.is_relative_to(workspace):
        raise ValueError("Use a new run directory outside the test workspace")
    home = directory / "cli-home" if cli_only else _home()
    coordinator = os.environ.get("CODEX_THREAD_ID") or None
    protected = _protected_threads(home, _uuid(coordinator) if coordinator else None)

    _private_mkdir(directory)
    with run_lock(directory):
        (directory / "receipts").mkdir()
        (directory / "receipts.lock").write_bytes(b"0")
        info = directory.stat()
        token = secrets.token_hex(32)
        env = os.environ.copy()
        env.update({RUN_ENV: str(directory), TOKEN_ENV: token})
        if env.get("CODEX_HOME") and not Path(env["CODEX_HOME"]).is_absolute():
            env["CODEX_HOME"] = str(home)
        run = {"version": 1, "directory": str(directory), "identity": [info.st_dev, info.st_ino],
               "run_id": _run_id(token), "home": str(home), "workspace": str(workspace),
               "started": time.time(), "coordinator": coordinator, "protected": protected}
        if cli_only:
            _private_mkdir(home)
            run["cli_home_identity"] = _cli_home_identity(home)
            env.update(CODEX_HOME=str(home), CODEX_SQLITE_HOME=str(home))
        write_json(directory / "run.json", run)
        test = _run_command(command, workspace, env)
        ended = time.time()
        seal = {"run_id": run["run_id"], "ended": ended, "test": test, "roots": None}
        seal_path = directory / "seal.json"
        try:
            with _receipt_lock(directory):
                try:
                    seal["roots"] = _receipt_roots(directory, run, ended)
                except (OSError, TypeError, KeyError, ValueError) as exc:
                    seal["receipt_error"] = str(exc)
                write_json(seal_path, seal)
            return _finish(directory, _run_record(directory))
        except (Exception, KeyboardInterrupt) as exc:
            cleanup = {"status": "pending", "reason": f"Could not seal or verify {seal_path}: {str(exc) or type(exc).__name__}"}
            result = {"directory": str(directory), **seal, "cleanup": cleanup}
            # Preserve the observed outcome only in the original run directory.
            try:
                if _run_record(directory) == run:
                    return _save_result(directory, result)
            except (OSError, KeyError, TypeError, ValueError):
                pass
            return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    run = actions.add_parser("run")
    run.add_argument("--run-dir", required=True, type=Path)
    run.add_argument("--workspace", required=True, type=Path)
    run.add_argument("--cli-only", action="store_true",
                     help="allocate a private Codex home for a trusted test that never launches Desktop")
    run.add_argument("command", nargs=argparse.REMAINDER)
    finish = actions.add_parser("finish")
    finish.add_argument("--run-dir", required=True, type=Path)
    args = parser.parse_args(argv)

    try:
        if args.action == "run":
            if len(args.command) < 2 or args.command[0] != "--":
                run.error("provide the test command after --")
            result = _run(args.run_dir, args.workspace, args.command[1:], cli_only=args.cli_only)
        else:
            directory = args.run_dir.expanduser().resolve(strict=True)
            record = _run_record(directory)
            with run_lock(directory):
                result = _finish(directory, record)
    except (OSError, RuntimeError, sqlite3.Error, TypeError, KeyError, ValueError) as exc:
        print(json.dumps({"directory": str(args.run_dir),
                          "test": {"status": "unverified", "exit_code": None},
                          "cleanup": {"status": "pending", "reason": str(exc)}}), file=sys.stderr)
        return 1

    print(json.dumps(result))
    test = result["test"]
    code = test["exit_code"]
    if code:
        return 128 - code if code < 0 else code
    return int(test["status"] != "passed" or result["cleanup"]["status"] != "complete")


if __name__ == "__main__":
    sys.exit(main())
