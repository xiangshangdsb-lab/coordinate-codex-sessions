"""Run a project check and report which process result can be verified."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys


RECEIPT_PREFIX = "DSH_CHECK_RECEIPT="
SHELLS = frozenset({"ash", "bash", "busybox", "cmd", "csh", "dash", "elvish", "fish", "git-bash", "git-cmd",
                    "ksh", "mksh", "nu", "nushell", "oil", "osh", "powershell", "pwsh", "rc", "sh", "tcsh",
                    "toybox", "wsl", "xonsh", "ysh", "zsh"})
LAUNCHERS = frozenset({"doas", "env", "gmake", "just", "make", "nmake", "nohup", "npm", "npx", "pnpm",
                       "script", "ssh", "stdbuf", "sudo", "time", "timeout", "xargs", "yarn"})
SHELL_SUFFIXES = {".bat", ".cmd", ".ps1", ".sh", ".bash", ".zsh", ".ksh", ".fish"}


def wrapper_name(path):
    name = path.name.lower()
    if name.endswith(".exe"):
        name = name[:-4]
    return name in SHELLS or name in LAUNCHERS or path.suffix.lower() in SHELL_SUFFIXES


def verification_limit(requested, executable):
    try:
        target = Path(executable).resolve(strict=True)
        if any(wrapper_name(path) for path in (Path(requested), Path(executable), target)):
            return "Shell or launcher exit does not establish a test process exit"
        if not target.is_file():
            return "The executable type could not be verified"
        with target.open("rb") as program:
            first_bytes = program.read(2)
            if first_bytes == b"#!":
                # A POSIX executable may be a shell script despite having no extension.
                interpreters = program.readline(256).decode("utf-8", errors="replace").split()
                if interpreters and Path(interpreters[0]).name == "env":
                    interpreters = interpreters[1:]
                else:
                    interpreters = interpreters[:1]
                if any(wrapper_name(Path(word)) for word in interpreters):
                    return "Shell script or interpreter launcher hides the test process exit"
    except OSError:
        return "The executable type could not be verified"
    return None


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) < 2 or argv[0] != "--":
        print("Run dsh_check.py -- EXECUTABLE [ARG ...] from the project workspace.", file=sys.stderr)
        return 2
    command = argv[1:]
    executable = shutil.which(command[0])
    if executable is None or (os.name == "nt" and Path(executable).suffix.lower() in {".bat", ".cmd", ".ps1"}):
        print("Specify the test program directly, such as python or node and its module or script.", file=sys.stderr)
        return 2
    limit = verification_limit(command[0], executable)
    try:
        code = subprocess.run([executable, *command[1:]], check=False).returncode
    except OSError as error:
        print(f"Could not start the project check: {error}", file=sys.stderr)
        return 2
    receipt = {"argv": command, "workspace": str(Path.cwd().resolve())}
    if limit is None:
        receipt.update(verification="process_exit", exit=code)
    else:
        receipt.update(verification="unverified", wrapper_exit=code, reason=limit)
    print("\n" + RECEIPT_PREFIX + json.dumps(receipt, ensure_ascii=True), flush=True)
    return code if code >= 0 else 128 - code


if __name__ == "__main__":
    raise SystemExit(main())
