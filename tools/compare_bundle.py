"""Compare the complete serial and two-worker Python ZIP suite on the same host."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch

from check_upgrade import MAIN, V2, bundled_tests, release


def main():
    expected = None
    for parallel in (False, True, True, False):
        with TemporaryDirectory(prefix="suite-") as tmp:
            home = Path(tmp).resolve()
            output = home / "result"
            source, _ = release(MAIN / "dist" / V2 / "dsh-codex-task.zip", home, True)
            start = time.perf_counter()
            with patch.dict(os.environ, GITHUB_OUTPUT=str(output)):
                bundled_tests(source, home, parallel=parallel)
            elapsed = time.perf_counter() - start
            line, = output.read_text(encoding="utf-8").splitlines()
            report = json.loads(line.split("=", 1)[1])
            if expected is not None and report != expected:
                raise ValueError("Different test results across runs")
            expected = report
            print(f"Full suite parallel={parallel} Python and Node {elapsed:.3f}s", flush=True)


if __name__ == "__main__":
    main()
