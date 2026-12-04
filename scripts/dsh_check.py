"""Run one project acceptance command directly and print its actual process result."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys


RECEIPT_PREFIX = "DSH_CHECK_RECEIPT="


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
    try:
        code = subprocess.run([executable, *command[1:]], check=False).returncode
    except OSError as error:
        print(f"Could not start the project check: {error}", file=sys.stderr)
        return 2
    receipt = {"argv": command, "workspace": str(Path.cwd().resolve()), "exit": code}
    print("\n" + RECEIPT_PREFIX + json.dumps(receipt, ensure_ascii=True), flush=True)
    return code if code >= 0 else 128 - code


if __name__ == "__main__":
    raise SystemExit(main())
