"""Offline smoke test of release ZIPs. Does not start Codex, DSH or cleanup."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
import json
import os
import re
from pathlib import Path, PurePosixPath
import sqlite3
import statistics
import subprocess
import sys
import threading
import time
from tempfile import TemporaryDirectory, gettempdir
from zipfile import ZipFile

from build_release import DSH_TESTS, V1, V2, package_files
from verify_matrix import BUNDLE_GROUPS, merge_workers, read_worker

BUNDLE_SECONDS = 240
PROGRESS_INTERVAL = 30
HERE = Path(__file__).resolve().parent
MAIN = HERE.parent
EDITIONS = (
    ("codex-team", "v1.6.41", V1),
    ("dsh-codex-task", "v2.2.33", V2),
)
SKILL = "skills/coordinate-codex-sessions"
DESKTOP_FILES = {"scripts/desktop_member.py", "references/desktop-tools.md"}
ARTIFACT_PATHS = "scripts/artifact_paths.py"
DESKTOP_RECEIPTS = "scripts/desktop_receipts.py"
DEVELOP_ROOTS = "scripts/develop_roots.py"
HOST_PROBE = "scripts/host_probe.py"
SCOPED_REVIEW = "scripts/develop_review.py"
PRESSURE = "scripts/launch_pressure.py"
READINESS = "scripts/peer_readiness.py"
NOTES = "\ufeff# 自定义说明  \r\n".encode()
COMMON = {"auto", "board", "notify", "peer_interaction", "test_cleanup"}


def check(condition, message):
    if not condition:
        raise AssertionError(message)


def digest(data):
    return sha256(data).hexdigest()


def files(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def release(path, directory, current):
    name = path.stem
    with ZipFile(path) as package:
        entries = package.namelist()
        check(len(entries) == len(set(entries)), f"duplicate ZIP names in {path}")
        for item in entries:
            check(item.startswith(name + "/") and ".." not in PurePosixPath(item).parts and "\\" not in item,
                  f"unexpected ZIP member {item}")
        if current:
            expected = {f"{name}/{rel}": data for rel, data in package_files(name).items()}
            difference = set(entries) ^ expected.keys()
            check(not difference, f"Unexpected or missing ZIP files: {sorted(difference)}")
            for item, original in expected.items():
                data = package.read(item)
                # Windows checkouts may have automatic newline conversion.
                # Installation verification below always compares the ZIP's exact bytes.
                if os.name == "nt":
                    data = data.replace(b"\r\n", b"\n")
                    original = original.replace(b"\r\n", b"\n")
                check(data == original, f"ZIP differs from checkout: {item}")
        package.extractall(directory)
    source = directory / name
    content = files(source)
    dsh = name == "dsh-codex-task"
    skill_source = "references/dsh-skill.md" if dsh else "SKILL.md"
    check(content["SKILL.md"] == content[skill_source], "wrong DSH SKILL.md in ZIP")
    check(f"name: {name}" in content["SKILL.md"].decode("utf-8").splitlines()[:4], "wrong edition")
    payload = {rel: data for rel, data in content.items()
               if rel == "SKILL.md" or rel.startswith(("scripts/", "references/", "agents/", "integrations/"))}
    print(f"{path.parent.name}/{path.name}: SHA256 {digest(path.read_bytes())} ({len(payload)} payload files)")
    return source, payload


def isolated_environment(home):
    # PowerShell needs PATHEXT to resolve commands such as cmd in the pipeline fixture.
    # Keep OS locations for Windows PowerShell and its offline C# fixture.
    # User and module caches must stay inside the disposable worker root.
    keys = ("PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "LANG", "OS", "SYSTEMDRIVE", "COMSPEC",
            "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "COMMONPROGRAMFILES",
            "COMMONPROGRAMFILES(X86)", "COMMONPROGRAMW6432", "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS")
    environment = {key: os.environ[key] for key in keys if key in os.environ}
    environment.update(HOME=str(home), USERPROFILE=str(home), CODEX_HOME=str(home / "Codex 临时"),
                       DSH_HOME=str(home / "DSH 临时"), TMPDIR=str(home), TEMP=str(home), TMP=str(home),
                       PYTHONNOUSERSITE="1", PYTHONUTF8="1")
    environment.update(APPDATA=str(home / "AppData" / "Roaming"), LOCALAPPDATA=str(home / "AppData" / "Local"))
    if os.name == "nt":
        environment["PSMODULEPATH"] = str(Path(os.environ["SYSTEMROOT"]) / "System32/WindowsPowerShell/v1.0/Modules")
    return environment


def commit_sample(root):
    """Probe the same private on-disk workload. Never tune SQLite's safety settings."""
    samples = []
    with TemporaryDirectory(dir=root) as directory:
        with closing(sqlite3.connect(Path(directory) / "probe.sqlite3")) as db:
            check(db.execute("PRAGMA synchronous").fetchone()[0] == 2, "Expected SQLite FULL")
            check(db.execute("PRAGMA journal_mode").fetchone()[0] == "delete", "Expected SQLite DELETE")
            db.execute("CREATE TABLE samples(n INTEGER PRIMARY KEY, body TEXT)")
            for index in range(8):
                start = time.perf_counter_ns()
                with db:
                    db.execute("INSERT INTO samples VALUES (?,?)", (index, "fixture"))
                samples.append((time.perf_counter_ns() - start) / 1e6)
            check(db.execute("SELECT count(*) FROM samples").fetchone()[0] == 8, "Missing probe write")
    return samples


def ci_scratch():
    """One choice per job, before discovery. Keep the original suite deadlines."""
    env = os.environ
    if (env.get("GITHUB_ACTIONS") != "true" or env.get("RUNNER_OS") != "Windows"
            or env.get("RUNNER_ENVIRONMENT") != "github-hosted"):
        return None
    runner = Path(env.get("RUNNER_TEMP", ""))
    if not runner.is_absolute() or runner.drive.startswith("\\"):
        return None
    default = Path(gettempdir()).resolve()
    runner = runner.resolve(strict=True)
    if runner == default or runner.drive.startswith("\\"):
        return None
    times = {default: [], runner: []}
    for root in (default, runner, runner, default):
        times[root].extend(commit_sample(root))
    use_runner = statistics.median(times[runner]) < statistics.median(times[default])
    for name, root in (("default", default), ("runner", runner)):
        print(f"Scratch FULL/DELETE {name} n={len(times[root])} "
              f"median_ms={statistics.median(times[root]):.3f} max_ms={max(times[root]):.3f}", flush=True)
    print("Scratch selected", "runner" if use_runner else "default", flush=True)
    return runner if use_runner else None


def timing_summary(path):
    # This file is independent of test stdout/stderr and is never coverage evidence.
    expected, active = "?", "discovery"
    active_since = None
    completed = []
    issues = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as stream:
            for line in stream:
                fields = line.split()
                if not line.endswith("\n") or not fields:
                    continue
                if fields[0] == "count" and len(fields) == 2 and re.fullmatch(r"[0-9]{1,9}", fields[1]):
                    expected, active = fields[1], "fixtures"
                    if expected == "0":
                        issues.append("Ran 0 tests")
                elif (len(fields) == 2 and fields[0] == "site"
                      and re.fullmatch(r"test_[a-zA-Z0-9_]{1,150}\.py:[0-9]{1,8}", fields[1])):
                    issues.append(f"site={fields[1]}")
                elif fields == ["empty"]:
                    issues.append("no passing Python tests")
                elif len(fields) >= 2 and re.fullmatch(r"[a-zA-Z0-9_.]{1,240}", fields[1]):
                    if fields[0] == "start" and len(fields) == 3 and re.fullmatch(r"[0-9]{1,16}", fields[2]):
                        active, active_since = fields[1], int(fields[2])
                    elif fields[0] == "stop" and len(fields) == 3 and re.fullmatch(r"\d{1,9}", fields[2]):
                        completed.append((int(fields[2]), fields[1]))
                        active, active_since = "fixtures", None
                    elif fields[0] == "failed":
                        issues.append(f"failed={fields[1]}")
                    elif fields[0] == "missing" and (MAIN / "scripts" / (fields[1] + ".py")).is_file():
                        issues.append(f"No module named '{fields[1]}'")
    except OSError:
        return "progress unavailable"
    slowest = ", ".join(f"{name}={ms}ms" for ms, name in sorted(completed, reverse=True)[:5])
    if active_since is not None:
        # Monotonic timestamps share the same clock across these local processes.
        active += f" active_ms={max(0, round(time.monotonic() * 1000) - active_since)}"
    elif active == "fixtures" and expected == str(len(completed)):
        active = "teardown"
    return " ".join([f"completed={len(completed)}/{expected} active={active} slowest=[{slowest}]", *issues[:5]])


def bundled_tests(source, home, *, parallel=False):
    for rel in DSH_TESTS:
        check((source / rel).is_file(), f"missing bundled test: {rel}")

    def execute(command, *, progress=None, group=None, start=None, **extra):
        started = time.monotonic()
        label = "Python" if progress else "node"
        if group:
            label += f" ({group})"

        def heartbeat():
            while not done.wait(PROGRESS_INTERVAL):
                elapsed = time.monotonic() - started
                print(f"  Bundled {label} running elapsed={elapsed:.1f}s {timing_summary(progress)}", flush=True)

        if progress:
            done = threading.Event()
            observer = threading.Thread(target=heartbeat, daemon=True)
            observer.start()
        try:
            # Each worker has a private home and no captured Python output.
            # One shared deadline covers all workers, including launch skew.
            root = progress.parent if group else home
            timeout = BUNDLE_SECONDS if start is None else max(0, start + BUNDLE_SECONDS - time.monotonic())
            result = subprocess.run(command, cwd=source, env={**isolated_environment(root), **extra},
                                    stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL if progress else subprocess.PIPE,
                                    encoding="utf-8", errors="replace", timeout=timeout)
            if start is not None and time.monotonic() - start > BUNDLE_SECONDS:
                raise subprocess.TimeoutExpired(command, BUNDLE_SECONDS)
        except subprocess.TimeoutExpired:
            raise AssertionError(f"Bundled {label} timed out after {BUNDLE_SECONDS:g}s") from None
        finally:
            if progress:
                done.set()
                observer.join()
            details = timing_summary(progress) if progress else ""
            print(f"  Bundled {label} elapsed={time.monotonic() - started:.3f}s {details}".rstrip(), flush=True)
        check(result.returncode == 0, f"Bundled {label} failed (exit {result.returncode}) {details}")
        return result.stdout

    # -I -S excludes the runner's directory, user paths and installed packages.
    # Publish the ID list only after all test processes have succeeded.
    platform = "windows" if sys.platform == "win32" else sys.platform

    def python_tests(group=None):
        directory = Path(staging)
        if group:
            directory /= group
            directory.mkdir()
        report = directory / "python-results"
        progress = directory / "timing"
        command = [sys.executable, "-I", "-S", "-B", "-X", "utf8", HERE / "verify_matrix.py", "run",
                   "--progress", progress]
        if group:
            command.extend(["--group", group])
        execute(command, progress=progress, group=group, start=start, GITHUB_OUTPUT=str(report))
        try:
            return read_worker(report, platform, group)
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            raise AssertionError("Bundled Python missing or invalid coverage") from None

    with TemporaryDirectory(dir=home) as staging:
        start = time.monotonic() if parallel else None
        if parallel:
            # The installed Desktop helper starts Windows PowerShell. As in
            # the repository job, finish that module before the four write-heavy
            # workers. Keep the same private environment and single deadline.
            shell = python_tests("shell")
            # Wait for all subprocess.run calls to reap their children, even
            # if the first group fails. There is no second timeout budget.
            with ThreadPoolExecutor(max_workers=len(BUNDLE_GROUPS)) as pool:
                try:
                    results = merge_workers(platform, [shell, *pool.map(python_tests, BUNDLE_GROUPS)])
                except ValueError as exc:
                    raise AssertionError("Incomplete bundled Python coverage") from exc
            print(f"  Bundled Python elapsed={time.monotonic() - start:.3f}s total", flush=True)
        else:
            results, _ = python_tests()
    print(f"  Bundled Python passed {len(results['passed'])} tests and skipped {len(results['skipped'])}")
    node = execute(["node", "--test", "--test-reporter=tap", "tests/test_dsh_native.cjs", "tests/test_abort.cjs"])
    summary = re.search(r"^# pass ([1-9]\d*)\s*$", node, re.MULTILINE)
    check(summary, "Bundled Node tests had no passing results")
    print(f"  Bundled Node passed {summary.group(1)} tests")
    if "GITHUB_OUTPUT" in os.environ:
        line = platform + "=" + json.dumps(results, separators=(",", ":"))
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
            print(line, file=stream)


def invoke(home, script, *args, code=0):
    environment = isolated_environment(home)
    process = subprocess.run([sys.executable, "-B", script, *args], env=environment, cwd=home,
                             stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", timeout=30)
    check(process.returncode == code,
          f"{script} {args}: expected {code}, got {process.returncode}\n{process.stdout}\n{process.stderr}")
    return process


def install(home, source, dsh, *args, error=None):
    command = ("install_dsh.py", "--dsh-home", home, "--codex", sys.executable) if dsh else (
        "install_codex.py", "--codex-home", home)
    result = invoke(home, source / "scripts" / command[0], *command[1:], *args, code=1 if error else 0)
    if error:
        check(error in result.stderr, result.stderr)
        return
    response = json.loads(result.stdout)
    check(Path(response["skill"]) == home / SKILL, response)
    if dsh:
        check(Path(response["codex"]) == Path(sys.executable).resolve(), response)
    else:
        check(response["routing"] == ("removed" if "--remove-routing" in args else "installed"), response)


def verify(home, payload, dsh, *, retained_sidebar=None, retained_desktop=None):
    skill = home / SKILL
    installed = files(skill)
    expected = payload.copy()
    if dsh:
        record = json.loads(installed.pop(".dsh-install.json"))
        overlay = installed["integrations/dsh/native.yml"]
        expected["integrations/dsh/native.yml"] = overlay
        profile = (home / "profiles/desktop/cordis.patch.yml").read_bytes()
        check(profile.startswith(NOTES) and profile.endswith(b"...\r\n"), "lost DSH profile notes")
        check(profile.count(overlay.replace(b"\n", b"\r\n")) == 1, "wrong profile overlay")
        check(("codex: " + json.dumps(str(Path(sys.executable).resolve()), ensure_ascii=False)).encode() in overlay,
              "wrong executable in overlay")
        for stem in ("index", "project-routing", "edit-routing"):
            data = payload[f"integrations/dsh/{stem}.cjs"]
            alias = f"integrations/dsh/{stem}.{digest(data)[:16]}.cjs"
            expected[alias] = data
            check(json.dumps(str(skill / alias), ensure_ascii=False).encode() in overlay, f"missing alias {alias}")
    else:
        manifest = json.loads(installed.pop(".codex-v1-install.json"))
        record = manifest["files"]
        guidance = (home / "AGENTS.md").read_bytes()
        check(guidance.startswith(NOTES + b"\r\n\r\n"), "lost V1 guidance")
        block = guidance[len(NOTES) + 4:]
        if block.endswith(b"\r\n"):
            block = block[:-2]
        block = block.replace(b"\r\n", b"\n")
        check(block.count(b"<!-- BEGIN") == block.count(b"<!-- END") == 1, "duplicate routing")
        check(digest(block) == manifest["routing"], "wrong routing hash")
    if retained_desktop is not None:
        markers = (DESKTOP_FILES | {ARTIFACT_PATHS, DESKTOP_RECEIPTS, DEVELOP_ROOTS, HOST_PROBE}).intersection(payload)
        if markers == DESKTOP_FILES | {ARTIFACT_PATHS, DESKTOP_RECEIPTS, DEVELOP_ROOTS, HOST_PROBE}:
            allowed = {READINESS} if PRESSURE in payload else (
                {PRESSURE} if SCOPED_REVIEW in payload else {SCOPED_REVIEW})
        elif markers == DESKTOP_FILES | {ARTIFACT_PATHS, DESKTOP_RECEIPTS, DEVELOP_ROOTS}:
            allowed = {HOST_PROBE}
        elif markers == DESKTOP_FILES | {ARTIFACT_PATHS, DESKTOP_RECEIPTS}:
            allowed = {DEVELOP_ROOTS}
        elif markers == DESKTOP_FILES | {ARTIFACT_PATHS}:
            allowed = {DESKTOP_RECEIPTS}
        elif markers == DESKTOP_FILES:
            allowed = {ARTIFACT_PATHS}
        else:
            check(not markers, "unexpected rollback desktop payload")
            allowed = DESKTOP_FILES
        check(not dsh and retained_desktop.keys() == allowed, "unexpected rollback desktop files")
        for rel, data in retained_desktop.items():
            check(rel not in expected and rel not in record and data and installed.get(rel) == data,
                  f"missing, edited or managed rollback file: {rel}")
            installed.pop(rel)
    if retained_sidebar is not None:
        helper = "scripts/desktop_recents.ps1"
        check(dsh and helper not in expected and helper not in record
              and installed.get(helper) == retained_sidebar and bool(retained_sidebar),
              "Missing, edited or unexpectedly managed rollback sidebar helper")
        # The original installer neither owned nor removed this independently
        # checked file. All other files and the entire manifest must match exactly.
        installed.pop(helper)
    check(installed.keys() == expected.keys(), f"extra / missing files {installed.keys() ^ expected.keys()}")
    check(record.keys() == expected.keys(), f"manifest entries {record.keys() ^ expected.keys()}")
    for rel, data in expected.items():
        check(installed[rel] == data and record[rel] == digest(data), f"mismatch: {rel}")
    return len(record)


def help_checks(home, dsh):
    scripts = home / SKILL / "scripts"
    commands = COMMON | ({"install_dsh", "dsh_work", "dsh_headless", "dsh_bridge", "dsh_check"}
                         if dsh else {"install_codex", "develop", "desktop_member"})
    for cmd in sorted(commands):
        script = scripts / f"{cmd}.py"
        if cmd == "dsh_check":
            # This wrapper accepts only '-- EXECUTABLE ...'. Its help path is usage on stderr.
            proc = invoke(home, script, "--help", code=2)
            check("dsh_check.py -- EXECUTABLE" in proc.stderr, proc.stderr)
        else:
            check("usage:" in invoke(home, script, "--help").stdout.lower(), f"missing help for {script}")
    if not dsh:
        reply = invoke(home, scripts / "develop.py", "--workspace", home, "--probe-host", "--host", "cloud", code=2)
        report = json.loads(reply.stdout)
        check(report["reason"] == "no_managed_root_endpoint" and report["can_dispatch"] is False
              and report["tokens"] is None, "installed capability refusal failed")
        with TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            plan = workspace / "plan.json"
            plan.write_text(json.dumps(dict(goal="mixed", tasks=[
                dict(id="report", goal="combine", files=["out"], read_files=["base"], depends_on=["builder"]),
                dict(id="builder", goal="build", files=["base"])])), encoding="utf-8")
            probe = invoke(home, scripts / "develop.py", "--workspace", workspace, "--check-plan", plan)
            checked = json.loads(probe.stdout)
            check(checked["prompt_version"] == 7 and checked["author_batches"] == [["builder"], ["report"]]
                  and checked["reviewers"] == {"builder": "report", "report": "builder"}
                  and checked["host_checked"] is False and checked["can_dispatch"] is False
                  and list(workspace.iterdir()) == [plan], "installed dependency plan failed")
            plan.write_text(json.dumps(dict(goal="pair", tasks=[
                dict(id=k, goal="same", files=[k], depends_on=[], acceptance=[k], read_files=["plan.json"])
                for k in "abcd"])), encoding="utf-8")
            preview = invoke(home, scripts / "develop.py", "--workspace", workspace, "--check-plan", plan, "--auto-plan")
            schedule = json.loads(preview.stdout)["planning"]
            check(schedule["groups"] == {"a": ["a", "b"], "c": ["c", "d"]}
                  and schedule["reviewers"] == {"a": "c", "c": "a"} and schedule["turns"] == 4
                  and list(workspace.iterdir()) == [plan], "installed automatic planning failed")
            weighted = json.loads(plan.read_text(encoding="utf-8"))
            for row, cost in zip(weighted["tasks"], [2, 7, 1, 8]):
                row["work_units"] = cost
            plan.write_text(json.dumps(weighted), encoding="utf-8")
            preview = invoke(home, scripts / "develop.py", "--workspace", workspace, "--check-plan", plan, "--auto-plan")
            schedule = json.loads(preview.stdout)["planning"]
            check(schedule["groups"] == {"b": ["b", "c"]} and schedule["prompt_version"] == 8
                  and schedule["work_units"] == {"original": 8, "planned": 8}, "installed weighted plan failed")
            weighted["review_scope"] = dict(reuse=True, complete=True, joints=[
                dict(id="total", members=["a","b"], acceptance="Check both files together")])
            plan.write_text(json.dumps(weighted), encoding="utf-8")
            preview = invoke(home, scripts / "develop.py", "--workspace", workspace, "--check-plan", plan, "--auto-plan")
            report = json.loads(preview.stdout)
            check(report["planning"]["prompt_version"] == 9 and report["review_scope"]["reuse"]
                  and report["review_scope"]["witnesses"] == {"total":"c"}
                  and report["review_scope"]["checks"]["b"] == ["b/1","+total"], "installed joint review failed")
        print("  Installed scoped review preflight passed")
        print("  Installed automatic planning passed")
        print("  Installed dependency plan passed (offline preflight)")
    print(f"  {len(commands)} CLI usage checks passed" + (" (dsh_check expected exit 2)" if dsh else ""))


def preserve_edit(home, source, dsh, rel, *, upgrading=False):
    path = home / SKILL / rel
    original = path.read_bytes()
    path.write_bytes(original + b"\n# local edit\n")
    before = files(home)
    install(home, source, dsh, error="Locally edited" if dsh else "Local edits")
    check(before == files(home), f"overwrote edits in {rel} or partially updated {home}")
    if not dsh and not upgrading:
        install(home, home / SKILL, dsh, error="Local edits")
        check(before == files(home), "self-install certified a local edit")
    path.write_bytes(original)


def verify_routing_change(home, before, guidance, *, retain):
    """Account for an explicit routing change separately from an idempotent install."""
    after = files(home)
    expected = {**before, "AGENTS.md": guidance}
    if retain:
        added = after.keys() - before.keys()
        logs = [key for key in added if re.fullmatch(
            r"\.coordinate-v1-install-pending-recovery-[0-9a-f]{32}/operations\.jsonl", key)]
        check(len(logs) == 1, f"missing or ambiguous routing journal: {added}")
        log = logs[0]
        folder = PurePosixPath(log).parent
        if os.name != "nt":
            check((home / folder).stat().st_mode & 0o077 == 0, "routing archive is not private")
        events = [json.loads(row) for row in after[log].splitlines()]
        profile = str(home / "AGENTS.md")
        check(len(events) == 3 and events[0] == {"status": "writing", "paths": [profile]}
              and events[-1] == {"status": "committed"}, "inconsistent routing journal")
        leaf = events[1].get("retained", "")
        check(re.fullmatch(r"\.coordinate-install-[0-9a-f]{32}\.original", leaf), "unknown retained name")
        private = home / leaf[:-len(".original")]
        check(events[1] == {"path": profile, "retained": leaf, "backup": str(private / "original"),
                            "stage": str(private / "new"), "undo": str(private / "unpublished"),
                            "stage_anchor": str(private / "new.keep"), "held": str(home / (private.name + ".held"))},
              "unrelated changes in routing archive")
        expected[log] = after[log]
        expected[str(folder / leaf)] = before["AGENTS.md"]
    check(after == expected, "routing change affected unrelated bytes or lost the original")
    return expected


def check_dispatch_replay(home, folder, step):
    """Read and extend a synthetic checkpoint with each installed V1 edition."""
    invoke(home, "-I", "-c", r"""
from pathlib import Path
from types import SimpleNamespace
import sys
sys.path.insert(0, sys.argv[1])
import develop_checkpoint as cp
folder, step = Path(sys.argv[2]), int(sys.argv[3])
folder.mkdir(exist_ok=True)
text = "branch-\U0001f34e\r\n" * 10000
checkpoint = cp.Checkpoint(folder, {"goal": text}, resume=step > 0)
calls = []
def answer(prompts, timeout, schema):
    calls.append(list(prompts))
    return {key: key for key in prompts}
for index in range(min(step + 1, 2)):
    prompts = {key: text + key + str(index) for key in ("z", "a")}
    if hasattr(cp, "pack_prompts"):
        prompts = cp.pack_prompts(prompts.items())
    result = checkpoint.run(SimpleNamespace(run_turns=answer), prompts, 30, {},
                            stage="review" if index else "author")
    if result != {"z": "z", "a": "a"}:
        raise AssertionError("lost installed reply")
if calls != ([["z", "a"]] if step < 2 else []):
    raise AssertionError("unexpected installed replay")
""", home / SKILL / "scripts", folder, str(step))


def check_group_replay(home, folder, *, resume, version=8):
    """Interrupt a grouped or catalog review, then finish with another installed edition."""
    invoke(home, "-I", "-c", r"""
import json, sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
import develop as dev
folder, resume, version = Path(sys.argv[2]), bool(int(sys.argv[3])), int(sys.argv[4])
root, run, draft = folder / "project", folder / "run", folder / "draft.json"
catalog = version == 10
keys = "abcdefghi" if catalog else "abcd"
authors = keys if catalog else "ac"
cut = 4 if catalog else 1
if not resume:
    root.mkdir(parents=True)
    run.mkdir()
    (root / "rules").write_bytes(b"shared")
    plan = dict(goal="Export", tasks=[
        dict(id=k, goal="same", files=[k], read_files=["rules"], acceptance=[k], depends_on=[]) for k in keys])
    if version == 9:
        plan["review_scope"] = dict(complete=True, reuse=True, joints=[])
    dev.write_json(draft, plan)
sent = []
def proof(name):
    return "checked " + name + (" verified \r\n \U0001f9ed" * 480)
def answer(prompts, timeout, schema):
    review = schema is (dev.SCOPED_REVIEW if version == 9 else dev.REVIEW)
    replies = {}
    for key, prompt in prompts.items():
        body = json.loads(prompt.splitlines()[-1])
        task = body["review_assignment" if review else "your_assignment"]
        sent.append((task["id"], review))
        if catalog:
            digest = body["team_plan"]["catalog_sha256"]
            def read(offset):
                page = json.loads(rpc.review_batch.read({"sha256": digest, "offset": offset}))
                if page["next_offset"] is not None or page["sha256"] != digest:
                    raise AssertionError("unexpected catalog page")
                return json.loads(page["text"])
            rows = read(0)
            entry = read(next(r["offset"] for r in rows if r["id"] == task["id"]))
            if (entry["assignment"] != task or (review and entry["proposal"] != body["proposal"])
                    or (not review and "proposal" in entry) or (key == task["id"]) == review):
                raise AssertionError("incorrect installed catalog assignment or review")
            note = "checked " + task["id"]
        else:
            note = "\n".join(f"[{p['id']}] checked" for p in task["parts"])
        if review:
            note = note.replace("] checked", "] PASS checked")
        edits = [dict(path=k, before="", after="done " + k) for k in task["files"]]
        reply = dict(approved=True, reason=note) if review else dict(outcome="edit", edits=edits, summary=note)
        if review and version == 9:
            reply.update(bounded=True, checks=[
                dict(id=name, status="PASS", evidence=proof(name)) for name in body["review_contract"]["checks"]])
        rpc.dispatch_event(key, "sending", None)
        rpc.dispatch_event(key, "started", "review" if review else "author")
        replies[key] = json.dumps(reply)
        rpc.dispatch_event(key, "verified", replies[key])
        if review and not resume and len(replies) == cut:
            raise KeyboardInterrupt
    return replies
with patch.object(dev, "PeerRPC") as client:
    rpc = client.return_value.__enter__.return_value
    rpc.profiles = rpc.permissions = {}
    rpc.supports_dispatch_events = True
    rpc.dispatch_event = None
    rpc.start_root.side_effect = [] if resume else list(authors)
    rpc.resume_root.side_effect = lambda root, profile: root
    rpc.run_turns.side_effect = answer
    args = SimpleNamespace(plan=draft, resume=resume, auto_plan=not (resume or catalog), timeout=60, codex="unused")
    result = dict(run_dir=str(run))
    try:
        dev.run(args, root, run, result)
    except KeyboardInterrupt:
        expected = [(k, False) for k in authors] + [(k, True) for k in authors[:cut]]
        if resume or sent != expected or dev.load_context(run)["prompt_version"] != version:
            raise
        draft.unlink()
    else:
        if not resume or sent != [(k, True) for k in authors[cut:]] or result["status"] != "applied":
            raise AssertionError("unexpected installed grouped replay")
        if any((root / k).read_bytes() != ("done " + k).encode() for k in keys):
            raise AssertionError("lost grouped edits")
        if version == 9:
            observed = {c["id"]: c["evidence"] for row in result["evidence"].values() for c in row["checks"]}
            if observed != {k+"/1": proof(k+"/1") for k in "abcd"}:
                raise AssertionError("lost long review evidence during installation change")
""", home / SKILL / "scripts", folder, str(int(resume)), str(version))


def check_research_replay(home, folder, *, resume, mixed):
    """Terminate after the review receipt and before its sibling work is sent."""
    invoke(home, "-I", "-c", r"""
import json, os, sys
from pathlib import Path
from uuid import UUID
sys.path.insert(0, sys.argv[1])
import auto, auto_run
folder = Path(sys.argv[2])
resume, mixed = map(int, sys.argv[3:5])
plan = auto.normalize(dict(goal="Check", acceptance="Verify", routes=[
    dict(id=k, question=k, acceptance=k, deliverable=k, assignee="a") for k in ("x", "y")]), folder.parent)
saved = folder / "host.json"
sent = []
class Transport:
    team_members = supports_dispatch_events = supports_mixed_schemas = True
    dispatch_event = None
    roots = set()
    def start_root(self):
        if resume:
            raise AssertionError("Unexpected replacement root")
        key = str(UUID(int=len(self.roots)+1))
        self.roots.add(key)
        return key
    def resume_root(self, key):
        self.roots.add(key)
        return key
    def find_turn(self, key, marker, **kw):
        item = json.loads(saved.read_bytes())
        if [key, marker] != item[:2]:
            raise AssertionError("Unexpected recovery lookup")
        return item[2]
    def run_turns(self, prompts, **kw):
        answers = {}
        for key, text in prompts.items():
            name = json.loads(text.rsplit("Project task: ", 1)[1])["route"]["id"]
            schema = kw["output_schemas"][key] if "output_schemas" in kw else kw["output_schema"]
            review = schema == auto_run.REVIEW_SCHEMA
            expected = [("y", False), ("y", True)] if resume else [("x", False), ("x", True)]
            sent.append((name, review))
            if sent != expected[:len(sent)] or key != str(UUID(int=2 if review else 1)):
                raise AssertionError("Repeated or reassigned dispatch")
            self.dispatch_event(key, "sending", None)
            turn = "turn-" + text.splitlines()[0].rsplit("-", 1)[1]
            self.dispatch_event(key, "started", turn)
            if review:
                value = dict(verdict="accept", note="checked", inputs_used=[],
                             checks=[dict(check="value", status="reasoned", evidence=name)])
            else:
                value = dict(disposition="adopt", findings=name, inputs_used=[], handoffs=[],
                             evidence=[dict(reference="sample", observation=name)])
            answers[key] = json.dumps(value)
            self.dispatch_event(key, "verified", answers[key])
            if review and not resume:
                if ("output_schemas" in kw) != bool(mixed) or len(prompts) != 1 + mixed:
                    raise AssertionError("Unexpected research batch format")
                saved.write_text(json.dumps([key, text.splitlines()[0],
                    dict(turn_id=turn, status="completed", output=answers[key])]), encoding="utf-8")
                os._exit(73)
        return answers
result = auto_run.run(plan, folder, Transport(), timeout_seconds=20, poll_interval=0)
if (not resume or result["status"] != "completed" or sent != [("y", False), ("y", True)]
        or [(r["owner"], r["reviewer"], r["disposition"]) for r in result["routes"]]
            != [("a", "b", "adopt")] * 2):
    raise AssertionError((result["status"], result["message"], sent))
""", home / SKILL / "scripts", folder, str(int(resume)), str(int(mixed)), code=0 if resume else 73)


def test_edition(root, name, previous, current, dist, *, bundled=False):
    dsh = name == "dsh-codex-task"
    catalog_replay = not dsh and previous in ("v1.6.39", "v1.6.40", "v1.6.41")
    scoped_replay = catalog_replay or (not dsh and previous in ("v1.6.36", "v1.6.37", "v1.6.38"))
    old, old_payload = release(dist / previous / (name + ".zip"), root / "旧版本 解压", False)
    new, payload = release(dist / current / (name + ".zip"), root / "新版本 解压", True)
    if bundled and dsh:
        bundled_tests(new, root, parallel=True)
    for upgrade in (False, True):
        home = root / name / ("升级 安装" if upgrade else "首次 安装")
        profile = home / ("profiles/desktop/cordis.patch.yml" if dsh else "AGENTS.md")
        profile.parent.mkdir(parents=True)
        profile.write_bytes(NOTES + (b"---\r\n- id: existing\r\n  disabled: true\r\n...\r\n" if dsh else b""))
        replay = root / "dispatch-replay"
        if upgrade:
            install(home, old, dsh)
            if not dsh:
                check_dispatch_replay(home, replay, 0)
                if previous == "v1.6.35" or scoped_replay:
                    check_group_replay(home, root / "group-replay", resume=False)
                if scoped_replay:
                    check_group_replay(home, root / "v9-upgrade", resume=False, version=9)
                if catalog_replay:
                    check_group_replay(home, root / "v10-upgrade", resume=False, version=10)
                    check_research_replay(home, root / "research-upgrade", resume=False, mixed=previous != "v1.6.39")
            verify(home, old_payload, dsh)
            preserve_edit(home, new, dsh, "scripts/peer_rpc.py" if dsh else "scripts/auto.py", upgrading=True)
        install(home, new, dsh)
        count = verify(home, payload, dsh)
        if upgrade and not dsh:
            check_dispatch_replay(home, replay, 1)
            if previous == "v1.6.35" or scoped_replay:
                check_group_replay(home, root / "group-replay", resume=True)
            if scoped_replay:
                check_group_replay(home, root / "v9-upgrade", resume=True, version=9)
            if catalog_replay:
                check_group_replay(home, root / "v10-upgrade", resume=True, version=10)
                check_research_replay(home, root / "research-upgrade", resume=True, mixed=previous != "v1.6.39")
        before = files(home)
        install(home, new, dsh)
        check(before == files(home), "release reinstall changed bytes")
        if dsh:
            install(home, home / SKILL, dsh, error="Run the installer from")
        else:
            install(home, home / SKILL, dsh)
            check(before == files(home), "self-install changed bytes")
            active = before["AGENTS.md"]
            install(home, home / SKILL, dsh, "--remove-routing")
            check(profile.read_bytes() == NOTES, "routing removal changed notes")
            removed = verify_routing_change(home, before, NOTES, retain=os.name != "nt")
            install(home, home / SKILL, dsh, "--remove-routing")
            check(removed == files(home), "repeated routing removal changed bytes")
            install(home, home / SKILL, dsh)
            before = verify_routing_change(home, removed, active, retain=os.name != "nt")
            install(home, home / SKILL, dsh)
        check(before == files(home), "self-install changed bytes")
        help_checks(home, dsh)
        preserve_edit(home, new, dsh, "integrations/dsh/index.cjs" if dsh else "scripts/peer_rpc.py")
        check(before == files(home), "home changed at end of checks")
        if upgrade:
            # Exercise the previous installer against a real new installation.
            # Preserve user modifications in either direction before changing it.
            preserve_edit(home, old, dsh, "scripts/board.py", upgrading=True)
            if scoped_replay:
                check_group_replay(home, root / "v9-rollback", resume=False, version=9)
            if catalog_replay:
                check_group_replay(home, root / "v10-rollback", resume=False, version=10)
                check_research_replay(home, root / "research-rollback", resume=False, mixed=True)
            install(home, old, dsh)
            retained = payload["scripts/desktop_recents.ps1"] if dsh and previous == "v2.2.32" else None
            desktop = None
            if not dsh and previous == "v1.6.24":
                desktop = {rel: payload[rel] for rel in DESKTOP_FILES}
            elif not dsh and previous == "v1.6.25":
                desktop = {ARTIFACT_PATHS: payload[ARTIFACT_PATHS]}
            elif not dsh and previous == "v1.6.26":
                desktop = {DESKTOP_RECEIPTS: payload[DESKTOP_RECEIPTS]}
            elif not dsh and previous == "v1.6.28":
                desktop = {DEVELOP_ROOTS: payload[DEVELOP_ROOTS]}
            elif not dsh and previous == "v1.6.29":
                desktop = {HOST_PROBE: payload[HOST_PROBE]}
            elif not dsh and previous == "v1.6.35":
                desktop = {SCOPED_REVIEW: payload[SCOPED_REVIEW]}
            elif not dsh and previous == "v1.6.40":
                desktop = {PRESSURE: payload[PRESSURE]}
            elif not dsh and previous == "v1.6.41":
                desktop = {READINESS: payload[READINESS]}
            verify(home, old_payload, dsh, retained_sidebar=retained, retained_desktop=desktop)
            if not dsh:
                check_dispatch_replay(home, replay, 2)
                if scoped_replay:
                    check_group_replay(home, root / "v9-rollback", resume=True, version=9)
                    print("  Installed v8/v9 upgrade and v9 rollback replay passed")
                if catalog_replay:
                    check_group_replay(home, root / "v10-rollback", resume=True, version=10)
                    check_research_replay(home, root / "research-rollback", resume=True, mixed=True)
                    print("  Installed v10 catalog and research receipt upgrade and rollback replay passed")
            if retained:
                print("  v2.2.32 retained one byte-identical untracked Windows sidebar helper")
            install(home, new, dsh)
            verify(home, payload, dsh)
            check(files(home / SKILL) == {k[len(SKILL) + 1:]: v for k, v in before.items()
                                          if k.startswith(SKILL + "/")}, "round-trip payload changed")
            if not dsh:
                check_dispatch_replay(home, replay, 3)
                print("  Installed checkpoint upgrade and rollback replay passed")
            print(f"  {previous} rollback, edit protection and re-upgrade passed")
        print(f"  {home.name}: {count} installed hashes, routing, reinstall and edit protection passed")


def run(dist, *, bundled=False):
    with TemporaryDirectory(prefix="升级 验证 ", dir=ci_scratch()) as temp:
        for info in EDITIONS:
            test_edition(Path(temp).resolve(strict=True), *info, dist, bundled=bundled)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundled-tests", action="store_true", help="run current DSH ZIP tests (requires Node)")
    run(MAIN / "dist", bundled=parser.parse_args().bundled_tests)
