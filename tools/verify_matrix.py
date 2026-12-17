"""Run verbose unittest discovery or verify coverage across the two CI jobs."""
import argparse
import json
import os
from pathlib import Path
import sys
import unittest


class Results(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.passed = []
        self.active = None
        self.partial = False

    def startTest(self, test):
        self.active = test
        super().startTest(test)

    def stopTest(self, test):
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


def run():
    platform = "windows" if sys.platform == "win32" else sys.platform
    # Only the runner may publish results. Inherited test subprocesses get neither file.
    output = os.environ.pop("GITHUB_OUTPUT", None)
    os.environ.pop("GITHUB_STEP_SUMMARY", None)
    sys.path.insert(0, str(Path.cwd()))
    suite = unittest.defaultTestLoader.discover("tests")
    expected = suite.countTestCases()
    result = unittest.TextTestRunner(verbosity=2, resultclass=Results).run(suite)
    if not result.wasSuccessful() or result.expectedFailures or result.unexpectedSuccesses:
        raise ValueError("Unsuccessful or expected-failure tests")
    if result.partial:
        raise ValueError("Fixture or subtest skips cannot establish coverage")
    if not result.passed:
        raise ValueError("Suite has no passing Python tests")
    report = {"platform": platform, "passed": sorted(result.passed),
              "skipped": sorted(test.id() for test, _ in result.skipped)}
    if len(validate(report, platform)) != result.testsRun or result.testsRun != expected:
        raise ValueError("Incomplete test results")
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
    actions.add_parser("run", help="run the tests in the current working directory")
    actions.add_parser("check", help="compare Windows and Linux reports").add_argument(
        "--bundled", action="store_true", help="label the summary for the DSH ZIP")
    args = parser.parse_args()
    try:
        if args.command == "run":
            run()
        else:
            check(bundled=args.bundled)
    except (OSError, ValueError) as error:
        sys.exit(f"Verification failed: {error}")
