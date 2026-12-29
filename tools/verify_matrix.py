"""Run verbose unittest discovery or verify coverage across the two CI jobs."""
import argparse
import base64
import json
import os
import re
from pathlib import Path
import sys
import time
import unittest
import zlib


class Results(unittest.TextTestResult):
    def __init__(self, *args, progress=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.progress = progress
        self.passed = []
        self.active = None
        self.partial = False

    def startTest(self, test):
        self.active = test
        if self.progress:
            self.started = time.monotonic()
            self.before = len(self.errors) + len(self.failures)
            name = test.id()
            self.identifier = name if re.fullmatch(r"[a-zA-Z0-9_.]{1,240}", name) else "unknown"
            print("start", self.identifier, round(self.started * 1000), file=self.progress, flush=True)
        super().startTest(test)

    def stopTest(self, test):
        if self.progress:
            ms = round((time.monotonic() - self.started) * 1000)
            if self.before != len(self.errors) + len(self.failures):
                print("failed", self.identifier, file=self.progress)
            print("stop", self.identifier, ms, file=self.progress, flush=True)
        self.active = None
        super().stopTest(test)

    def failure_site(self, err):
        # A cancelled runner may never reach unittest's end-of-suite summary.
        # Save only test locations, not exception values or source lines.
        kind, _, frame = err
        sites = []
        while frame:
            name = Path(frame.tb_frame.f_code.co_filename).name
            if re.fullmatch(r"test_[a-zA-Z0-9_]+\.py", name):
                sites.append(f"{name}:{frame.tb_lineno}")
            frame = frame.tb_next
        if sites:
            if self.progress:
                print("site", sites[-1], file=self.progress, flush=True)
            print(kind.__name__, "at", " -> ".join(sites[-4:]), file=self.stream, flush=True)

    def addError(self, test, err):
        super().addError(test, err)
        self.failure_site(err)

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self.failure_site(err)

    def addSkip(self, test, reason):
        if test is not self.active:
            self.partial = True
        super().addSkip(test, reason)

    def addSuccess(self, test):
        super().addSuccess(test)
        self.passed.append(test.id())


def validate(report, platform):
    if (not isinstance(report, dict) or set(report) != {"platform", "passed", "skipped"}
            or report["platform"] != platform):
        raise ValueError(f"Invalid {platform} report")
    ids = set()
    for key in ("passed", "skipped"):
        if not isinstance(report[key], list):
            raise ValueError(f"Invalid {platform} {key}")
        for name in report[key]:
            if not isinstance(name, str) or not name.isprintable() or not name.strip() or name != name.strip():
                raise ValueError(f"Invalid {platform} test ID")
            if name in ids:
                raise ValueError(f"Duplicate {platform} test ID: {name}")
            ids.add(name)
    if not ids:
        raise ValueError(f"Empty {platform} report")
    return ids


def append(path, text):
    with open(path, "a", encoding="utf-8") as stream:
        print(text, file=stream)


def cases(suite):
    # Flattening an overridden run() can silently drop required suite fixtures.
    if type(suite) is not unittest.TestSuite:
        raise ValueError("Custom test suites cannot be split into bundle groups")
    for item in suite:
        if isinstance(item, unittest.BaseTestSuite):
            yield from cases(item)
        else:
            yield item


BUNDLE_GROUPS = ("main", "research", "receipts", "schedule")


def group_for(name):
    if name.startswith("test_dsh_install."):
        return "shell"
    # Split the synchronous board tests by whole module, keeping the long
    # source, rejection and dispatch cases on different workers.
    if name.startswith(("test_schedule_", "test_research_rejected_evidence.",
                        "test_research_turn_visibility.")):
        return "schedule"
    if name.startswith(("test_delivery_", "test_dispatch_", "test_applied_receipts.",
                        "test_fanin_cost.", "test_stage_delivery.", "test_board_cost.")):
        return "receipts"
    if name.startswith(("test_research_", "test_downgrade_guards.")):
        return "research"
    return "main"


def bundle_order(case):
    # Start the longest source-coverage module opposite DSH child-process
    # waits. A stable sort preserves each module's fixture and case order.
    return not case.id().startswith(("test_dsh_", "test_research_reliability."))


REPO_GROUPS = ("shell", "board", "integration")


def belongs(name, group):
    if group not in REPO_GROUPS:
        return group_for(name) == group
    # Both modules invoke the real offline PowerShell helper, including
    # the copy under a separately installed DSH home. Keep modules intact.
    shell = name.startswith(("test_desktop_protocol.", "test_dsh_install."))
    if group == "shell" or shell:
        return group == "shell" and shell
    # Run the disposable Desktop stores with the board fixtures to balance
    # their SQLite work against the integration worker's subprocess waits.
    board = name.startswith(("test_research_", "test_board_", "test_dispatch_", "test_delivery_",
                             "test_applied_receipts.", "test_schedule_", "test_downgrade_guards.",
                             "test_fanin_cost.", "test_rollback_archives.", "test_begin_contention.",
                             "test_cleanup_store.", "test_desktop_recents.", "test_recents_stability."))
    return group == ("board" if board else "integration")


def read_worker(path, platform, group):
    line, = path.read_text(encoding="utf-8").splitlines()
    key, raw = line.split("=", 1)
    results = json.loads(raw, object_pairs_hook=unique_keys)
    inventory = results.pop("inventory") if group else None
    ids = validate(results, platform)
    if key != platform or not results["passed"]:
        raise ValueError("Incomplete coverage")
    if group:
        if not isinstance(inventory, list) or not all(isinstance(name, str) for name in inventory):
            raise ValueError("Invalid inventory")
        if len(inventory) != len(set(inventory)) or ids != {name for name in inventory if belongs(name, group)}:
            raise ValueError("Incomplete group")
    return results, inventory


def merge_workers(platform, reports):
    workers = iter(reports)
    results, expected = next(workers)
    for other, discovered in workers:
        if discovered != expected:
            raise ValueError("Python coverage inventories differ")
        for key in ("passed", "skipped"):
            results[key].extend(other[key])
    for key in ("passed", "skipped"):
        results[key].sort()
    if validate(results, platform) != set(expected):
        raise ValueError("Incomplete Python coverage")
    return results


# GitHub passes the final inventory through a single process environment
# variable. Worker reports stay plain JSON files, including the full inventory.
MAX_ENV_BYTES = 96 * 1024
MAX_REPORT_BYTES = 4 * 1024 * 1024


def pack_report(raw):
    data = raw.encode("utf-8")
    if len(data) <= MAX_ENV_BYTES:
        return raw
    if len(data) > MAX_REPORT_BYTES:
        raise ValueError("CI coverage report too large")
    encoded = "z1:" + base64.b64encode(zlib.compress(data)).decode("ascii")
    if len(encoded) > MAX_ENV_BYTES:
        raise ValueError("Compressed CI coverage report exceeds the environment budget")
    return encoded


def unpack_report(raw):
    if not raw.startswith("z1:"):
        return raw
    stream = zlib.decompressobj()
    try:
        data = stream.decompress(base64.b64decode(raw[3:], validate=True), MAX_REPORT_BYTES + 1)
    except zlib.error as exc:
        raise ValueError("Invalid compressed CI report") from exc
    if len(data) > MAX_REPORT_BYTES or not stream.eof or stream.unused_data or stream.unconsumed_tail:
        raise ValueError("Invalid length or trailing data in CI report")
    return data.decode("utf-8")


def parallel_repository():
    """Split by whole module, using the same discovery and coverage gates as the ZIP."""
    from concurrent.futures import ThreadPoolExecutor
    import subprocess
    from tempfile import TemporaryDirectory
    from check_upgrade import ci_scratch, isolated_environment

    platform = "windows" if sys.platform == "win32" else sys.platform
    started = time.monotonic()

    scratch = ci_scratch()

    def worker(group):
        # Use short, independent temp roots to preserve Windows path headroom.
        with TemporaryDirectory(prefix="ct-", dir=scratch) as folder:
            root = Path(folder).resolve()
            report = root / "report"
            command = [sys.executable, "-B", str(Path(__file__).resolve()), "run", "--group", group]
            if group == "shell":
                # Run the offline PowerShell protocol in the original job environment,
                # before the disk-heavy workers. Keep its output private until merged.
                output = os.environ.get("GITHUB_OUTPUT")
                try:
                    os.environ["GITHUB_OUTPUT"] = str(report)
                    proc = subprocess.run(command, stdin=subprocess.DEVNULL)
                finally:
                    if output is None:
                        os.environ.pop("GITHUB_OUTPUT", None)
                    else:
                        os.environ["GITHUB_OUTPUT"] = output
            else:
                proc = subprocess.run(command, stdin=subprocess.DEVNULL,
                                      env={**isolated_environment(root), "GITHUB_OUTPUT": str(report)})
            if proc.returncode:
                raise ValueError(f"Repository group {group} failed")
            result = read_worker(report, platform, group)
            print(f"Repository {group} elapsed={time.monotonic()-started:.3f}s", flush=True)
            return result

    shell = worker("shell")
    with ThreadPoolExecutor(max_workers=2) as pool:
        report = merge_workers(platform, [shell, *pool.map(worker, ("board", "integration"))])
    print(f"Repository total elapsed={time.monotonic()-started:.3f}s", flush=True)
    raw = json.dumps(report, separators=(",", ":"))
    if "GITHUB_OUTPUT" in os.environ:
        append(os.environ["GITHUB_OUTPUT"], f"{platform}={pack_report(raw)}")
    else:
        print(raw)


def run(progress=None, group=None):
    platform = "windows" if sys.platform == "win32" else sys.platform
    # Only the runner may publish results. Inherited test subprocesses get neither file.
    output = os.environ.pop("GITHUB_OUTPUT", None)
    os.environ.pop("GITHUB_STEP_SUMMARY", None)
    sys.path.insert(0, str(Path.cwd()))
    suite = unittest.defaultTestLoader.discover("tests")
    expected = suite.countTestCases()
    if group:
        discovered = list(cases(suite))
        inventory = sorted(case.id() for case in discovered)
        if len(set(inventory)) != expected or len(inventory) != expected:
            raise ValueError("Invalid test discovery")
        selected = (case for case in discovered if belongs(case.id(), group))
        suite = unittest.TestSuite(sorted(selected, key=bundle_order))
        expected = suite.countTestCases()
    if progress:
        print("count", expected, file=progress, flush=True)
        for error in unittest.defaultTestLoader.errors:
            missing = re.search(r"^ModuleNotFoundError: No module named '([a-zA-Z0-9_]+)'$", error, re.M)
            if missing:
                print("missing", missing[1], file=progress, flush=True)

    def resultclass(*args, **kwargs):
        return Results(*args, progress=progress, **kwargs)

    result = unittest.TextTestRunner(verbosity=2, resultclass=resultclass).run(suite)
    if not result.wasSuccessful() or result.expectedFailures or result.unexpectedSuccesses:
        raise ValueError("Unsuccessful or expected-failure tests")
    if result.partial:
        raise ValueError("Fixture or subtest skips cannot establish coverage")
    if not result.passed:
        if progress:
            print("empty", file=progress, flush=True)
        raise ValueError("Suite has no passing Python tests")
    report = {"platform": platform, "passed": sorted(result.passed),
              "skipped": sorted(test.id() for test, _ in result.skipped)}
    if len(validate(report, platform)) != result.testsRun or result.testsRun != expected:
        raise ValueError("Incomplete test results")
    if group:
        # A single worker's result is deliberately not a valid matrix report.
        report["inventory"] = inventory
    raw = json.dumps(report, separators=(",", ":"))
    if output is None:
        print(raw)
    else:
        append(output, f"{platform}={raw}")


def unique_keys(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate JSON keys")
    return obj


def read_result(path, platform):
    """Read one fresh GITHUB_OUTPUT file without a Windows environment round trip."""
    with path.open("rb") as stream:
        data = stream.read(MAX_REPORT_BYTES + 1)
    if len(data) > MAX_REPORT_BYTES:
        raise ValueError(f"Oversized {platform} results file")
    lines = data.decode("utf-8-sig").splitlines()
    if len(lines) != 1 or not lines[0].startswith(platform + "="):
        raise ValueError(f"Expected one {platform} result in {path}")
    return lines[0].split("=", 1)[1]


def check(*, bundled=False, reports=None):
    lines = ["## DSH ZIP Python test results" if bundled else "## Repository Python test results", ""]
    inventories = {}
    passed = {}
    for index, platform in enumerate(("windows", "linux")):
        raw = (os.environ.get(platform.upper() + "_RESULTS", "") if reports is None
               else read_result(reports[index], platform))
        report = json.loads(unpack_report(raw), object_pairs_hook=unique_keys)
        inventories[platform] = validate(report, platform)
        passed[platform] = set(report["passed"])
        lines.append(f"- {platform.capitalize()} ran {len(passed[platform])} passing tests and skipped {len(report['skipped'])}.")
    discovered = inventories["windows"] | inventories["linux"]
    covered = passed["windows"] | passed["linux"]
    uncovered = discovered - covered
    lines.insert(1, f"**{len(covered)}/{len(discovered)}** distinct tests passed on at least one system"
                    f" ({len(uncovered)} uncovered).")
    problems = not all(passed.values())
    if problems:
        lines.append("- At least one system had no passing tests.")
    for platform, other in (("windows", "linux"), ("linux", "windows")):
        missing = inventories[other] - inventories[platform]
        problems |= bool(missing)
        for name in sorted(missing):
            lines.append(f"- `{name}` was missing on {platform.capitalize()}.")
        for name in sorted(passed[platform] - passed[other]):
            lines.append(f"- `{name}` passed only on {platform.capitalize()}.")
    for name in sorted(uncovered):
        lines.append(f"- `{name}` has no passing result.")
    summary = "\n".join(lines)
    print(summary)
    if "GITHUB_STEP_SUMMARY" in os.environ:
        append(os.environ["GITHUB_STEP_SUMMARY"], summary)
    if problems or uncovered:
        raise ValueError("Matrix coverage failed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="command", required=True)
    runner = actions.add_parser("run", help="run the tests in the current working directory")
    runner.add_argument("--progress", type=Path, help="exclusive, temporary timing file for the bundle verifier")
    runner.add_argument("--group", choices=(*BUNDLE_GROUPS, *REPO_GROUPS), help="isolated test worker")
    runner.add_argument("--parallel", action="store_true", help="run the offline shell cases before the parallel repository groups")
    compare = actions.add_parser("check", help="compare Windows and Linux reports")
    compare.add_argument("--bundled", action="store_true", help="label the summary for the DSH ZIP")
    compare.add_argument("--reports", type=Path, nargs=2, metavar=("WINDOWS", "LINUX"),
                         help="Read two single-run GITHUB_OUTPUT files instead of environment variables")
    args = parser.parse_args()
    try:
        if args.command == "run":
            in_ci = os.environ.get("GITHUB_ACTIONS") == "true" and Path.cwd().resolve() == Path(__file__).resolve().parents[1]
            if not args.group and not args.progress and (args.parallel or in_ci):
                parallel_repository()
            elif args.progress is None:
                run(group=args.group)
            else:
                with args.progress.open("x", encoding="utf-8") as progress:
                    run(progress, group=args.group)
        else:
            check(bundled=args.bundled, reports=args.reports)
    except (OSError, ValueError) as error:
        sys.exit(f"Verification failed: {error}")
