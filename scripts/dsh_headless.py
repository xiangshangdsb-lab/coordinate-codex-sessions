"""Verify delegated Codex work in DeepSeek Harness. Requires codex_delegate, even for a single file."""

import argparse
import ctypes
import hashlib
import json
import os
from pathlib import Path
from queue import Empty, Full, Queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from uuid import UUID

from auto import load, write_json
from dsh_bridge import status as bridge_status
from dsh_check import RECEIPT_PREFIX


def command(executable, install, account, env):
    patches = [install / "integrations/dsh/native.yml"]
    if account:
        patches.append(install / "references/dsh-account.yml")
    for path in patches:
        if not path.is_file():
            raise ValueError("Install the DSH integration first. Missing: " + str(path))
    if os.name == "nt" and Path(executable).suffix.lower() in {".cmd", ".bat"}:
        # cmd needs to start the vendor's batch shim. Interpolate paths through
        # quoted environment variables, and send all task text through stdin.
        env["COORD_DSH_BIN"] = str(executable)
        tokens = ['"%COORD_DSH_BIN%"', "--profile headless"]
        for i, path in enumerate(patches):
            key = f"COORD_DSH_PATCH_{i}"
            env[key] = str(path)
            tokens.extend(["--patch", f'"%{key}%"'])
        shell = os.path.join(os.environ["SystemRoot"], "System32", "cmd.exe")
        return f'"{shell}" /d /v:off /s /c "' + " ".join(tokens) + ' --json -"'
    args = [executable, "--profile", "headless"]
    for path in patches:
        args += ["--patch", str(path)]
    return args + ["--json", "-"]


def check_argv(command_text, tool, verifier):
    """Recognize a direct invocation with literal arguments, without shell composition."""
    if verifier is None:
        return None
    command_text = command_text.strip(" \t")
    if tool == "pwsh" and command_text.startswith("& "):
        command_text = command_text[2:]
    token = r"(?:[a-zA-Z0-9_./:+-]+|'[^'‘’\r\n]*')"
    if not re.fullmatch(token + rf"(?:[ \t]+{token})+", command_text):
        return None
    arguments = [part[1:-1] if part.startswith("'") else part for part in re.findall(token, command_text)]
    if (len(arguments) < 6 or not re.fullmatch(r"(?:python(?:3(?:\.\d+)?)?|py)(?:\.exe)?",
                                               arguments[0], flags=re.IGNORECASE)
            or arguments[1:5] != ["-X", "utf8", str(verifier), "--"]):
        return None
    return arguments[5:]


def check_receipt(output, arguments, project):
    lines = [s for s in output.splitlines() if s.startswith(RECEIPT_PREFIX)]
    if len(lines) != 1:
        return None
    try:
        value = json.loads(lines[0][len(RECEIPT_PREFIX):])
    except ValueError:
        return None
    if isinstance(value, dict) and value.get("argv") == arguments and value.get("workspace") == str(project):
        return value
    return None


def collect(stream, observation, *, verifier=None, project=None):
    pending = {}
    applied = set()
    writes = set()
    revision = 0

    def invalidate_checks():
        # The run IDs alone cannot distinguish two versions separated by a
        # native edit. Drop earlier checks, including any still in flight.
        nonlocal revision
        revision += 1
        observation["project_checks"] = []
        observation["unverified_checks"] = []

    try:
        for line in stream:
            try:
                event = json.loads(line)
            except (UnicodeError, ValueError):
                continue  # Some DSH providers also print startup diagnostics.
            if not isinstance(event, dict):
                continue
            kind = event.get("type")
            if kind == "session":
                observation["session_id"] = event.get("sessionId")
            elif kind == "tool_call":
                tool = str(event.get("tool") or "")
                counts = observation["tool_calls"]
                counts[tool] = counts.get(tool, 0) + 1
                if tool in {"edit", "write"}:
                    writes.add(event.get("callId"))
                    invalidate_checks()
                elif tool in {"codex_delegate", "pwsh", "bash"}:
                    details = event.get("input") or {}
                    command_text = str(details.get("command", ""))
                    arguments = check_argv(command_text, tool, verifier) if tool != "codex_delegate" else None
                    attempted = tool != "codex_delegate" and any(tag in command_text for tag in
                                                                ("dsh_check.py", "DSH_CHECK_EXIT="))
                    pending[event.get("callId")] = (tool, arguments, str(details.get("description", ""))[:160],
                                                    sorted(applied), attempted, revision,
                                                    event.get("truncated", False) is not False)
            elif kind == "tool_result":
                call_id = event.get("callId")
                if call_id in writes:
                    writes.remove(call_id)
                    invalidate_checks()
                    continue
                tool, arguments, summary, coverage, attempted, started, partial = pending.pop(
                    call_id, (None, None, "", [], False, None, False))
                partial = partial or event.get("truncated", False) is not False
                output = event.get("result")
                if tool == "codex_delegate" and not partial and isinstance(output, str):
                    try:
                        receipt = json.loads(output)
                    except ValueError:
                        continue
                    if (isinstance(receipt, dict) and receipt.get("status") == "applied"
                            and receipt.get("run_id") and receipt["run_id"] not in applied):
                        applied.add(receipt["run_id"])
                        invalidate_checks()
                    continue
                if started != revision or writes:
                    continue
                receipt = None
                if not partial and coverage and arguments and isinstance(output, str) and project is not None:
                    receipt = check_receipt(output, arguments, project)
                if receipt and receipt.get("verification") == "process_exit" and type(receipt.get("exit")) is int:
                    observation.setdefault("project_checks", []).append(
                        {"description": summary, "exit": receipt["exit"], "after_runs": coverage,
                         "tool_status": event.get("status")})
                elif coverage and attempted:
                    record = {"description": summary, "after_runs": coverage}
                    if partial:
                        record["reason"] = "DSH truncated the check command or its result"
                    elif receipt and receipt.get("verification") == "unverified":
                        record["reason"] = receipt.get("reason")
                        record["wrapper_exit"] = receipt.get("wrapper_exit")
                    observation.setdefault("unverified_checks", []).append(record)
            elif kind == "status" and event.get("phase") == "turn_end":
                reason = event.get("reason") or {}
                observation["turn_end"] = reason.get("kind")
                observation["error_code"] = (reason.get("error") or {}).get("code")
            elif kind == "final":
                observation["answer"] = event.get("text")
    finally:
        for _tool, _arguments, summary, coverage, attempted, started, _partial in pending.values():
            if coverage and attempted and started == revision:
                observation.setdefault("unverified_checks", []).append({"description": summary, "after_runs": coverage})


class DSHTimeout(TimeoutError):
    pass


def remaining(deadline, activity):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise DSHTimeout(f"DSH timed out while {activity}")
    return seconds


def read_goal(deadline):
    """Bound the caller's input pipe as well as the DSH child process."""
    stream = sys.stdin.buffer
    replies = Queue(maxsize=1)

    def read():
        try:
            try:
                descriptor = stream.fileno()
            except (AttributeError, OSError):
                data = stream.read()  # In-memory input supplied by an embedding caller.
            else:
                # A blocked read must not hold sys.stdin's buffered lock at CLI shutdown.
                with os.fdopen(os.dup(descriptor), "rb", buffering=0) as pipe:
                    data = pipe.read()
            replies.put(data.decode("utf-8-sig"))
        except Exception as error:
            replies.put(error)

    threading.Thread(target=read, daemon=True).start()
    try:
        response = replies.get(timeout=remaining(deadline, "reading the goal from stdin"))
    except Empty as error:
        raise DSHTimeout("DSH timed out while reading the goal from stdin") from error
    if isinstance(response, Exception):
        raise response
    return response


class WindowsJob:
    """Keep the batch shim's descendants identifiable even if the shim exits early."""

    def __init__(self):
        from ctypes.wintypes import BOOL, HANDLE, LPCWSTR, LPVOID, UINT

        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        for name, arguments, result in (
            ("CreateJobObjectW", (LPVOID, LPCWSTR), HANDLE),
            ("AssignProcessToJobObject", (HANDLE, HANDLE), BOOL),
            ("TerminateJobObject", (HANDLE, UINT), BOOL),
            ("CloseHandle", (HANDLE,), BOOL),
        ):
            api = getattr(self.kernel, name)
            api.argtypes, api.restype = arguments, result
        self.resume = ctypes.WinDLL("ntdll").NtResumeProcess
        self.resume.argtypes, self.resume.restype = (HANDLE,), ctypes.c_long
        self.handle = self.kernel.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())

    def start(self, process):
        # Popen owns the process handle and closes the primary thread handle.
        # Resume only after assigning the suspended process to the job.
        if not self.kernel.AssignProcessToJobObject(self.handle, int(process._handle)):
            raise ctypes.WinError(ctypes.get_last_error())
        status = self.resume(int(process._handle))
        if status < 0:
            raise OSError(f"Could not resume the DSH process (NTSTATUS 0x{status & 0xffffffff:08x})")

    def close(self, *, terminate):
        try:
            if terminate and not self.kernel.TerminateJobObject(self.handle, 1):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            self.kernel.CloseHandle(self.handle)


def stdout_lines(stream, deadline, finished):
    # Backpressure keeps a verbose host from buffering its whole transcript
    # while collect() parses an earlier event. Individual events remain intact.
    messages = Queue(maxsize=64)
    stopped = threading.Event()

    def enqueue(message):
        while not stopped.is_set():
            try:
                messages.put(message, timeout=0.05)
                return True
            except Full:
                if finished.is_set():
                    return False
        return False

    def read():
        try:
            with stream:
                for line in stream:
                    if finished.is_set() or not enqueue(line):
                        break
        except OSError as error:
            enqueue(error)
        finally:
            enqueue(None)

    threading.Thread(target=read, daemon=True).start()
    try:
        while True:
            try:
                message = messages.get(timeout=remaining(deadline, "reading its output"))
            except Empty as error:
                raise DSHTimeout("DSH timed out while reading its output") from error
            if message is None:
                return
            if isinstance(message, OSError):
                raise message
            yield message
    finally:
        # A caller can close the generator or time out with a full queue.
        # Release the reader instead of leaving it blocked on a queue write.
        stopped.set()


def invoke(executable, install, project, runs, prompt, account, timeout, *, deadline=None):
    deadline = time.monotonic() + timeout if deadline is None else deadline
    env = dict(os.environ, COORDINATE_RUNS_ROOT=str(runs))
    observation = {"tool_calls": {}, "provider": "account" if account else "profile"}
    process = None
    job = None
    finished = threading.Event()
    write_errors = []
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    def send_prompt():
        try:
            with process.stdin:
                process.stdin.write(prompt.encode("utf-8"))
        except BrokenPipeError:
            pass
        except OSError as error:
            write_errors.append(error)

    completed = False
    try:
        launch = command(executable, install, account, env)
        remaining(deadline, "starting the process")
        if os.name == "nt":
            job = WindowsJob()
            flags |= 0x00000004  # CREATE_SUSPENDED avoids escaping the job at spawn.
        process = subprocess.Popen(launch, cwd=project, env=env, stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   start_new_session=os.name != "nt", creationflags=flags)
        if job is not None:
            try:
                job.start(process)
            except OSError:
                process.kill()  # Assignment might have failed before the job owned it.
                process.stdin.close()
                process.stdout.close()
                raise
        writer = threading.Thread(target=send_prompt, daemon=True)
        writer.start()
        collect(stdout_lines(process.stdout, deadline, finished), observation,
                verifier=(install / "scripts/dsh_check.py").resolve(), project=project)
        try:
            observation["exit"] = process.wait(timeout=remaining(deadline, "waiting for the process"))
        except subprocess.TimeoutExpired as error:
            raise DSHTimeout("DSH timed out while waiting for the process") from error
        writer.join(remaining(deadline, "sending input"))
        if writer.is_alive():
            raise DSHTimeout("DSH timed out while sending or closing its input")
        if write_errors:
            raise write_errors[0]
        completed = True
    except DSHTimeout as error:
        observation.update(timed_out=True, error=str(error))
    except OSError as error:
        observation["error"] = str(error)
    finally:
        finished.set()
        try:
            if job is not None:
                job.close(terminate=not completed)
            elif process is not None and not completed:
                # A descendant can still own a pipe even when the root has exited.
                os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError as error:
            observation["cleanup_error"] = str(error)
            if process is not None and process.poll() is None:
                try:
                    process.kill()
                except OSError as kill_error:
                    observation["cleanup_error"] += f". Could not terminate the DSH process: {kill_error}"
        if process is not None and "exit" not in observation:
            seconds = max(0, deadline - time.monotonic())
            try:
                observation["exit"] = process.wait(timeout=seconds)
            except subprocess.TimeoutExpired:
                observation["process_exit_unconfirmed"] = True
                # Reap asynchronously without extending the caller's deadline.
                threading.Thread(target=process.wait, daemon=True).start()
    return observation


def inspect_runs(runs, project, session):
    if not isinstance(session, str) or not session:
        raise ValueError("Missing DSH session identifier")
    scope = runs / hashlib.sha256(session.encode("utf-8")).hexdigest()[:24]
    if not scope.is_dir():
        raise ValueError("DSH finished without a Codex worker receipt")
    found = []
    for directory in sorted(scope.iterdir()):
        if not directory.is_dir():
            continue
        item = bridge_status(project, directory)
        if Path(item["workspace"]) != project or item["run_id"] != directory.name:
            raise ValueError("Worker receipt belongs to another run or workspace")
        if item["status"] not in {"completed", "applied"}:
            raise ValueError(f"Worker run {directory.name}: {item['status']} {item.get('error', '')}")
        workers = item["workers"]
        ids = {str(UUID(w["thread_id"])) for w in workers}
        if not 2 <= len(ids) == len(workers) <= 8:
            raise ValueError("Missing distinct independent Codex session IDs")
        if item["mode"] == "edit":
            for worker in workers:
                if (worker["reviewer_thread_id"] not in ids
                        or worker["thread_id"] == worker["reviewer_thread_id"]
                        or item["evidence"][worker["task"]]["approved"] is not True):
                    raise ValueError("An independent review is missing")
        found.append({"run_id": directory.name, "status": item["status"], "workers": workers,
                      "receipt_file": str(directory / "receipt.json")})
    if not found:
        raise ValueError("DSH finished without a Codex worker receipt")
    return found


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--goal", required=True, help="Task text; use - to read UTF-8 stdin")
    parser.add_argument("--workspace", type=Path, default=Path.cwd())
    parser.add_argument("--account", action="store_true", help="Use an existing signed-in DeepSeek account")
    parser.add_argument("--timeout", type=int, default=2400, help="Total time for the DSH session in seconds")
    parser.add_argument("--runs-root", type=Path, help="Parent directory for private per-invocation evidence")
    args = parser.parse_args()
    deadline = time.monotonic() + args.timeout
    record = None
    result = {"status": "failed"}
    try:
        project = args.workspace.resolve(strict=True)
        if not project.is_dir() or args.timeout < 1:
            raise ValueError("Supply a project directory and positive timeout")
        install = Path(os.environ.get("DSH_HOME") or Path.home() / ".dsh") / "skills/coordinate-codex-sessions"
        home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        base = (args.runs_root or home / "coordination-runs").resolve()
        base.mkdir(parents=True, exist_ok=True)
        record = Path(tempfile.mkdtemp(prefix="dsh-", dir=base))
        runs = record / "waves"
        runs.mkdir()
        result.update(workspace=str(project), record_dir=str(record), status="running")
        write_json(record / "session.json", result)
        print(str(record), file=sys.stderr, flush=True)
        goal = read_goal(deadline) if args.goal == "-" else args.goal
        if not goal.strip():
            raise ValueError("Supply a nonempty goal")
        remaining(deadline, "preparing the DSH invocation")
        executable = shutil.which("dsh")
        if not executable:
            raise ValueError("DSH executable was not found")
        prompt = "/dsh-codex-task " + goal.strip()
        observation = invoke(executable, install, project, runs, prompt, args.account, args.timeout, deadline=deadline)
        if (not args.account and not observation.get("error") and not observation.get("cleanup_error")
                and time.monotonic() < deadline and observation.get("error_code") == "MISSING_CREDENTIAL"
                and not observation["tool_calls"] and not any(runs.iterdir())):
            result["profile_attempt"] = observation
            observation = invoke(executable, install, project, runs, prompt, True, args.timeout, deadline=deadline)
        result.update(observation)
        if observation.get("error") or observation.get("cleanup_error"):
            raise ValueError(observation.get("error") or observation["cleanup_error"])
        if (observation.get("exit") != 0 or observation.get("turn_end") != "completed"
                or not observation.get("answer")):
            raise ValueError("DSH did not complete its turn: " + str(observation.get("error_code") or observation.get("exit")))
        if not observation["tool_calls"].get("codex_delegate"):
            raise ValueError("DSH did not call codex_delegate")
        result["waves"] = inspect_runs(runs, project, observation.get("session_id"))
        result["status"] = "delegation_verified"
        if any(wave["status"] == "applied" for wave in result["waves"]):
            applied = {w["run_id"] for w in result["waves"] if w["status"] == "applied"}
            checks = [c for c in result.get("project_checks", []) if applied <= set(c["after_runs"])]
            result["verification"] = "no_project_test_exit_recorded"
            unknown = [c for c in result.get("unverified_checks", []) if applied <= set(c["after_runs"])]
            if any(check["exit"] != 0 or check["tool_status"] != "completed" for check in checks):
                raise ValueError("A recorded project check failed after the edits were applied")
            if checks and not unknown:
                result["verification"] = "recorded_project_checks_passed"
    except DSHTimeout as error:
        result.update(status="failed", timed_out=True, error=str(error))
    except (Exception, KeyboardInterrupt) as error:
        result.update(status="failed", error=str(error) or type(error).__name__)
    if record:
        write_json(record / "session.json", result)
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return int(result["status"] == "failed")


if __name__ == "__main__":
    raise SystemExit(main())
