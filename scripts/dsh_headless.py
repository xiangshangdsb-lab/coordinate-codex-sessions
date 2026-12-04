"""Give a goal to DeepSeek Harness and verify that real Codex workers answered."""

import argparse
import hashlib
import json
import os
from pathlib import Path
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
    with stream:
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
                if tool in {"codex_delegate", "pwsh", "bash"}:
                    details = event.get("input") or {}
                    command_text = str(details.get("command", ""))
                    arguments = check_argv(command_text, tool, verifier) if tool != "codex_delegate" else None
                    attempted = tool != "codex_delegate" and any(tag in command_text for tag in
                                                                ("dsh_check.py", "DSH_CHECK_EXIT="))
                    pending[event.get("callId")] = (tool, arguments, str(details.get("description", ""))[:160],
                                                    sorted(applied), attempted)
            elif kind == "tool_result":
                tool, arguments, summary, coverage, attempted = pending.pop(
                    event.get("callId"), (None, None, "", [], False))
                output = event.get("result")
                if tool == "codex_delegate" and isinstance(output, str):
                    try:
                        receipt = json.loads(output)
                    except ValueError:
                        continue
                    if (isinstance(receipt, dict) and receipt.get("status") == "applied"
                            and receipt.get("run_id") and receipt["run_id"] not in applied):
                        applied.add(receipt["run_id"])
                        observation["project_checks"] = []
                        observation["unverified_checks"] = []
                receipt = None
                if coverage and arguments and isinstance(output, str) and project is not None:
                    receipt = check_receipt(output, arguments, project)
                if receipt and receipt.get("verification") == "process_exit" and type(receipt.get("exit")) is int:
                    observation.setdefault("project_checks", []).append(
                        {"description": summary, "exit": receipt["exit"], "after_runs": coverage,
                         "tool_status": event.get("status")})
                elif coverage and attempted:
                    record = {"description": summary, "after_runs": coverage}
                    if receipt and receipt.get("verification") == "unverified":
                        record["reason"] = receipt.get("reason")
                        record["wrapper_exit"] = receipt.get("wrapper_exit")
                    observation.setdefault("unverified_checks", []).append(record)
            elif kind == "status" and event.get("phase") == "turn_end":
                reason = event.get("reason") or {}
                observation["turn_end"] = reason.get("kind")
                observation["error_code"] = (reason.get("error") or {}).get("code")
            elif kind == "final":
                observation["answer"] = event.get("text")
    for _tool, _arguments, summary, coverage, attempted in pending.values():
        if coverage and attempted:
            observation.setdefault("unverified_checks", []).append({"description": summary, "after_runs": coverage})


def stop(process):
    if process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run([os.path.join(os.environ["SystemRoot"], "System32", "taskkill.exe"),
                        "/PID", str(process.pid), "/T", "/F"], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    process.wait()


def invoke(executable, install, project, runs, prompt, account, timeout):
    env = dict(os.environ, COORDINATE_RUNS_ROOT=str(runs))
    observation = {"tool_calls": {}, "provider": "account" if account else "profile"}
    with subprocess.Popen(command(executable, install, account, env), cwd=project, env=env,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          start_new_session=os.name != "nt",
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as process:
        reader = threading.Thread(target=collect, args=(process.stdout, observation),
                                  kwargs={"verifier": (install / "scripts/dsh_check.py").resolve(), "project": project},
                                  daemon=True)
        reader.start()
        try:
            try:
                process.stdin.write(prompt.encode("utf-8"))
                process.stdin.close()
            except BrokenPipeError:
                pass
            observation["exit"] = process.wait(timeout=timeout)
        finally:
            stop(process)
            reader.join(5)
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
        item = load(directory / "receipt.json")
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
    record = None
    result = {"status": "failed"}
    try:
        project = args.workspace.resolve(strict=True)
        goal = sys.stdin.buffer.read().decode("utf-8-sig") if args.goal == "-" else args.goal
        if not project.is_dir() or not goal.strip() or args.timeout < 1:
            raise ValueError("Supply a project directory, nonempty goal and positive timeout")
        executable = shutil.which("dsh")
        if not executable:
            raise ValueError("DSH executable was not found")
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
        prompt = "/dsh-codex-task " + goal.strip()
        deadline = time.monotonic() + args.timeout
        observation = invoke(executable, install, project, runs, prompt, args.account, args.timeout)
        if (not args.account and observation.get("error_code") == "MISSING_CREDENTIAL"
                and not observation["tool_calls"] and not any(runs.iterdir())):
            observation = invoke(executable, install, project, runs, prompt, True,
                                 max(0, deadline - time.monotonic()))
        result.update(observation)
        if (observation.get("exit") or observation.get("turn_end") != "completed"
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
    except (Exception, KeyboardInterrupt) as error:
        result.update(status="failed", error=str(error) or type(error).__name__)
    if record:
        write_json(record / "session.json", result)
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return int(result["status"] == "failed")


if __name__ == "__main__":
    raise SystemExit(main())
