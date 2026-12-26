"""Run verbose unittest discovery or verify coverage across the two CI jobs."""
import argparse
import json
import os
import re
from pathlib import Path
import sys
import time
import unittest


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


def group_for(name):
    # Keep tests that launch child processes in the original worker.
    return "research" if name.startswith("test_research_") else "main"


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
        suite = unittest.TestSuite(case for case in discovered if group_for(case.id()) == group)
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


def check(*, bundled=False):
    lines = ["## DSH ZIP Python test results" if bundled else "## Repository Python test results", ""]
    inventories = {}
    passed = {}
    for platform in ("windows", "linux"):
        raw = os.environ.get(platform.upper() + "_RESULTS", "")
        report = json.loads(raw, object_pairs_hook=unique_keys)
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
    runner.add_argument("--group", choices=("main", "research"), help="isolated ZIP worker")
    actions.add_parser("check", help="compare Windows and Linux reports").add_argument(
        "--bundled", action="store_true", help="label the summary for the DSH ZIP")
    args = parser.parse_args()
    try:
        if args.command == "run":
            if args.progress is None:
                run(group=args.group)
            else:
                with args.progress.open("x", encoding="utf-8") as progress:
                    run(progress, group=args.group)
        else:
            check(bundled=args.bundled)
    except (OSError, ValueError) as error:
        sys.exit(f"Verification failed: {error}")
