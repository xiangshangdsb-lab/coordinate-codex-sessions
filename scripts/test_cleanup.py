"""Run a disposable Codex Team V1 test and clean its registered sessions."""

import argparse
from contextlib import ExitStack, closing, contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import sys
import time
from uuid import UUID

from auto import load, run_lock, write_json
from test_session_store import (
    PIN_KEYS, _absolute, _file, _read_db, _unique_fields, check_preference_pins, clean_registered,
    check_pin_identity, desktop_pin_identity, recheck_deleted_target, revoke_returned_sources,
)

RUN_ENV = "CODEX_TEAM_TEST_RUN"
TOKEN_ENV = "CODEX_TEAM_TEST_TOKEN"
SIDEBAR_SCRIPT = Path(__file__).resolve().with_name("desktop_recents.ps1")
STABLE_REFRESHES = 3
MAX_REFRESH_ATTEMPTS = 6


def _desktop_host(home, coordinator):
    if os.name != "nt" or not coordinator:
        return False
    try:
        with _read_db(home / "state_5.sqlite") as db:
            rows = db.execute("SELECT originator FROM threads WHERE id COLLATE BINARY = ?", (coordinator,))
            return [row[0] for row in rows] == ["Codex Desktop"]
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        return False


def _desktop_run(run):
    return run.get("desktop_recents") is True and "cli_home_identity" not in run


def _sidebar(titles):
    return _sidebar_process(titles)


def _refresh_sidebar(titles):
    return _sidebar_process(titles, "-RefreshOnly")


def _sidebar_process(titles, *options):
    import ctypes

    if os.name != "nt" or SIDEBAR_SCRIPT.resolve(strict=True) != SIDEBAR_SCRIPT:
        raise OSError("Windows Desktop helper unavailable")
    system = ctypes.create_unicode_buffer(32768)
    if not 0 < ctypes.windll.kernel32.GetSystemDirectoryW(system, len(system)) < len(system):
        raise OSError("Windows system directory unavailable")
    powershell = Path(system.value) / "WindowsPowerShell/v1.0/powershell.exe"
    env = os.environ.copy()
    env["PSMODULEPATH"] = str(powershell.parent / "Modules")
    process = subprocess.run(
        [str(powershell), "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "RemoteSigned",
         "-File", str(SIDEBAR_SCRIPT), "-RecentsScope", *options],
        input=json.dumps(titles, ensure_ascii=True).encode("ascii"), capture_output=True, check=True,
        creationflags=subprocess.CREATE_NO_WINDOW, timeout=30, env=env,
    )
    return json.loads(process.stdout, object_pairs_hook=_unique_fields)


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
            or directory == workspace or workspace in directory.parents):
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
    if _desktop_run(run):
        return f"[CT:{thread_id}] "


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


def _sidebar_files(home):
    catalog = home / "sqlite" / "codex.db"
    dev = catalog.with_name("codex-dev.db")
    identities = {}
    for path in (home / "state_5.sqlite", catalog, dev):
        info = _file(path)
        identities[path] = None if info is None else (info.st_dev, info.st_ino)
    if identities[dev] is None and any(
            _file(dev.with_name(dev.name + suffix)) for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError("Incomplete Desktop development catalog")
    identities[home / ".codex-global-state.sqlite"] = desktop_pin_identity(home)
    return identities


def _verify_sidebar_absence(home, roots, identities, on_return, repairable=()):
    # UIA has no stable thread ID. Check every host and both state title fields.
    catalog = home / "sqlite" / "codex.db"
    catalog_fields = ("local_thread_catalog", "thread_id", ("display_title",))
    sources = [(home / "state_5.sqlite", "threads", "id", ("name", "title")),
               (catalog, *catalog_fields)]
    dev = catalog.with_name("codex-dev.db")

    if identities[dev] is not None:
        sources.append((dev, *catalog_fields))

    # A normal conversation can commit to the same WAL. Discard the entire
    # stale read and retry on fresh connections only for a data-version race.
    for attempt in range(4):
        if attempt:
            time.sleep(0.05 * attempt)
        late = _read_sidebar_projection(home, roots, sources, catalog, repairable, on_return)
        if identities != _sidebar_files(home):
            raise ValueError("Sidebar identity database files changed during verification")
        if late is not None:
            return late
    raise ValueError("Sidebar identity database changed during verification")


def _read_sidebar_projection(home, roots, sources, catalog, repairable, on_return):
    late = set()
    have_pin_state = False
    with ExitStack() as stack:
        views = {}
        for path, table, id_field, title_fields in sources:
            db = stack.enter_context(_read_db(path))
            views[path] = db, db.execute("PRAGMA data_version").fetchone()[0]
        for path, table, id_field, title_fields in sources:
            db = views[path][0]
            if not db.execute("SELECT 1 FROM main.sqlite_master WHERE type='table' AND name=?",
                              (table,)).fetchone():
                raise ValueError(f"Missing sidebar identity table: {table}")
            metadata = db.execute(f"SELECT * FROM main.{table} LIMIT 0").description
            columns = {field[0].lower() for field in metadata}
            fields = [field for field in title_fields if field in columns]
            if (id_field not in columns or not fields
                    or (table == "local_thread_catalog" and "host_id" not in columns)):
                raise ValueError(f"Unsupported sidebar identity columns: {table}")
            # Markers use ASCII. Fold case for collision checks across every host.
            predicates = [f"{id_field} = ? COLLATE NOCASE", *(f"instr(lower({field}), ?)" for field in fields)]
            identity = "host_id, thread_id" if table == "local_thread_catalog" else "id"
            query = f"SELECT {identity} FROM main.{table} WHERE " + " OR ".join(predicates)
            conflicts, returned = set(), set()
            for root in roots:
                parameters = (root,) + (f"[ct:{root}]",) * len(fields)
                for row in db.execute(query, parameters):
                    if path == catalog and root in repairable and tuple(row) == ("local", root):
                        late.add(root)
                    else:
                        conflicts.add(root)
                        if table == "threads" and str(row[0]).lower() == root:
                            returned.add(root)
            if returned:
                # A live source may vanish again before the next finish. A copied
                # title alone must not revoke a different thread's evidence.
                on_return(returned)
            if conflicts:
                raise ValueError(f"Thread UUID or test title marker still present: {sorted(conflicts)}")
            if path in (home / "state_5.sqlite", catalog) and columns.intersection(PIN_KEYS):
                have_pin_state = True

        check_preference_pins(home, roots, have_pin_state)
        for db, version in views.values():
            db.rollback()
            if db.execute("PRAGMA data_version").fetchone()[0] != version:
                return None
    return late


def _recents_report(status):
    return {"scope": "mounted_sidebar", "status": status, "removed": [], "remaining": [],
            "refresh_attempts": 0, "refreshes": 0, "stable_checks": 0,
            "reappeared": [], "catalog_repairs": []}


def _record_sidebar_reply(report, titles, reply, *, refresh):
    keys = {"remaining", "refreshed" if refresh else "removed"}
    if isinstance(reply, dict) and reply.get("scope") == "recents":
        keys.add("scope")
        report["scope"] = "recents"
    if refresh and isinstance(reply, dict) and "instance" in reply:
        keys.add("instance")
        value = reply["instance"]
        if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,9}/[1-9][0-9]{0,18}", value):
            raise ValueError("Invalid Desktop instance")
        pid, started = map(int, value.split("/"))
        if pid > 2147483647 or started > 2650467743999999999:
            raise ValueError("Invalid Desktop instance")
    if not refresh and isinstance(reply, dict) and "retryable" in reply:
        keys.add("retryable")
    if (not isinstance(reply, dict) or reply.keys() != keys
            or not isinstance(reply["remaining"], list)
            or (refresh and reply["refreshed"] is not True)
            or (not refresh and not isinstance(reply["removed"], list))):
        raise ValueError("Invalid sidebar response")
    reported = reply.get("removed", []) + reply["remaining"]
    if (any(not isinstance(item, str) or item not in titles for item in reported)
            or len(set(reported)) != len(reported)):
        raise ValueError("Unexpected or repeated sidebar UUID")
    retryable = reply.get("retryable", [])
    if (not isinstance(retryable, list)
            or any(item not in reply["remaining"] for item in retryable)
            or len(set(retryable)) != len(retryable)):
        raise ValueError("Invalid pending archive evidence")
    if refresh:
        report["refreshes"] += 1
    report["remaining"] = reply["remaining"].copy()
    key = "reappeared" if refresh else "removed"
    for uid in reply["remaining" if refresh else "removed"]:
        if uid not in report[key]:
            report[key].append(uid)
    return len(retryable) == len(reply["remaining"])


def _check_recents(directory, run, seal, cleanup, result):
    roots = seal.get("roots")
    if cleanup["status"] != "complete" or not roots:
        return _recents_report("unverified")

    def verified_targets():
        path = directory / "session-store.json"
        if path.resolve(strict=True) != path:
            raise ValueError("Linked cleanup snapshot")
        store = load(path)
        binding = {key: run[key] for key in ("home", "workspace", "started")}
        binding.update(roots=roots, ended=seal["ended"])
        if (store["version"] != 1 or store["binding"] != binding or store["last_result"] != cleanup
                or store["errors"] != {} or set(store["trees"]) != set(roots)
                or any(entry["status"] != "complete" for entry in cleanup["results"].values())):
            raise ValueError("Incomplete or mismatched cleanup snapshot")

        titles = {}
        for root in roots:
            proof = store["trees"][root][root]
            if (proof["parent"] is not None or proof.get("confirmed_absent") is not True
                    or cleanup["results"][root]["parent"] is not None):
                raise ValueError("Missing confirmation for a sealed root")
            title = proof.get("title")
            prefix = f"[CT:{root}] "
            if isinstance(title, str) and title.startswith(prefix) and title[len(prefix):].strip():
                titles[root] = title
        if not titles:
            raise ValueError("No sealed root has its exact test title marker")

        home = Path(run["home"])
        if _home() != home:
            raise ValueError("Current Codex home differs from the sealed Desktop run")
        return store, titles

    report = _recents_report("unverified")
    home = Path(run["home"])
    retried = False

    def check_binding():
        if _sidebar_files(home) != identities:
            raise ValueError("Sidebar identity database changed between observations")
        if _run_record(directory) != run or load(directory / "seal.json") != seal:
            raise ValueError("Desktop run or seal changed")
        _verify_target_paths(directory, run)
        if roots != _receipt_roots(directory, run, seal["ended"]) or verified_targets() != (snapshot, titles):
            raise ValueError("Creation receipts or cleanup snapshot changed")
        blocked = set(run["protected"]) | set(_protected_threads(home, run["coordinator"]))
        if blocked.intersection(targets):
            raise ValueError("Protected thread in sidebar recheck")

    def on_return(returned):
        check_binding()
        revoke_returned_sources(directory, returned)

    def validate(allow_repair=False):
        check_binding()
        late = _verify_sidebar_absence(home, targets, identities, on_return, titles if allow_repair else ())

        def verify(uid, repair=False):
            return recheck_deleted_target(directory, snapshot["binding"], targets, uid, repair=repair,
                                          pin_identity=identities[home / ".codex-global-state.sqlite"])

        for uid in targets:
            if verify(uid)["present"] != (uid in late):
                raise ValueError("Desktop catalog changed during verification")
        if late:
            report["stable_checks"] = 0
            for uid in sorted(late):
                if uid not in _verify_sidebar_absence(home, targets, identities, on_return, late):
                    raise ValueError("Desktop catalog changed before repair")
                check_binding()
                if verify(uid, repair=True).get("repaired") and uid not in report["catalog_repairs"]:
                    report["catalog_repairs"].append(uid)
            validate()
        else:
            check_binding()
        return bool(late)

    def verify_metadata():
        validate()
        sqlite_home = os.environ.get("CODEX_SQLITE_HOME")
        if sqlite_home and _absolute(sqlite_home) != home:
            raise ValueError("CLI SQLite home changed")
        for uid, tree in targets.items():
            intent = directory / f"delete-{_uuid(uid)}.json"
            info = _file(intent)
            if (info is None or info.st_nlink != 1
                    or json.loads(intent.read_text(encoding="utf-8")) != tree[uid]["evidence"]["sha256"]
                    or _file(intent.with_suffix(".cancelled")) or _file(intent.with_suffix(".revoked"))):
                raise ValueError("Missing or revoked deletion intent")
        check_binding()

    def verify_replay(ids):
        from desktop_replay import verify_replay_sources

        historical = frozenset(_uuid(uid) for uid in ids)
        if not historical:
            return
        check_binding()
        blocked = set(run["protected"]) | set(_protected_threads(home, run["coordinator"]))
        if historical.intersection(targets) or historical.intersection(blocked):
            raise ValueError("Protected or current thread in Desktop history")
        # Historical conflicts must never revoke current deletion receipts or trigger repairs.
        _verify_sidebar_absence(home, historical, identities, lambda returned: None)
        verify_replay_sources(home, historical)
        check_binding()
        if historical.intersection(_protected_threads(home, run["coordinator"])):
            raise ValueError("Protected thread in Desktop history")

    instance = None

    def observe(batch, *, refresh):
        nonlocal retried, instance
        helper = _refresh_sidebar if refresh else _sidebar
        while True:
            if refresh:
                report["refresh_attempts"] += 1
            try:
                reply = helper(batch.copy())
                break
            except subprocess.CalledProcessError:
                if retried or len(titles) != len(roots) or (
                        refresh and report["refresh_attempts"] >= MAX_REFRESH_ATTEMPTS):
                    raise
                retried = True
                report["stable_checks"] = 0
                time.sleep(0.2)
                validate(allow_repair=True)
        recorded = _record_sidebar_reply(report, batch, reply, refresh=refresh)
        if refresh:
            observed = reply.get("instance")
            if report["refreshes"] > 1 and observed != instance:
                raise ValueError("Desktop instance changed between refreshes")
            instance = observed
        return recorded

    def archive(selected):
        # A second click can race the first row's removal. Give each target
        # its own authorization and fresh UI tree. Recheck the batch together.
        pending = []
        for uid in selected:
            validate(allow_repair=complete_titles)
            can_continue = observe({uid: titles[uid]}, refresh=False)
            pending.extend(report["remaining"])
            report["remaining"] = pending
            if not can_continue:
                report["status"] = "pending"
                return False
        return True

    try:
        snapshot, titles = verified_targets()
        identities = _sidebar_files(home)
        for record in (run, snapshot):
            check_pin_identity(record, identities[home / ".codex-global-state.sqlite"])
        targets = {uid: tree for tree in snapshot["trees"].values() for uid in tree}
        if set(targets) != set(cleanup["results"]) or len(targets) != sum(map(len, snapshot["trees"].values())):
            raise ValueError("Mismatched cleanup targets")
        complete_titles = len(titles) == len(roots)
        if not archive(titles):
            return report
        if not complete_titles:
            report["reason"] = "Missing exact title markers for some sealed roots"
            return report

        # A blank first frame may predate Desktop's next catalog projection.
        # Remounting may observe a target, but only a new authorization can archive it.
        while report["refresh_attempts"] < MAX_REFRESH_ATTEMPTS:
            validate(allow_repair=True)
            observe(titles, refresh=True)
            repaired = validate(allow_repair=True)
            if report["remaining"]:
                report["stable_checks"] = 0
                if not archive(report["remaining"]):
                    return report
            elif not repaired:
                report["stable_checks"] += 1
                if report["stable_checks"] == STABLE_REFRESHES:
                    report["status"] = "checked"
                    from desktop_metadata import MetadataHold, prune_metadata

                    try:
                        identity = identities[home / ".codex-global-state.sqlite"]
                        # A database first seen during cleanup can only be classified.
                        owner = run.get("desktop_metadata_owner")
                        if "desktop_pin_identity" not in run:
                            if owner is not None or identity != snapshot.get("desktop_pin_identity"):
                                raise ValueError("Missing startup database binding")
                        with ExitStack() as stack:
                            options = {}
                            if instance is not None and owner is not None and identity is not None:
                                from desktop_replay import replay_cache

                                check_binding()
                                check_pin_identity(run, identity)
                                cache = stack.enter_context(replay_cache(
                                    home, identity, owner, instance, _private_mkdir))
                                options = {"cache": cache, "verify_replay": verify_replay}
                            result["metadata"] = prune_metadata(
                                home, tuple(targets), identity=identity,
                                owner=owner, verify=verify_metadata, **options)
                    except (Exception, KeyboardInterrupt) as exc:
                        # Never expose private settings, SQL or descriptions in the receipt.
                        reason = f"Desktop metadata verification failed ({type(exc).__name__})"
                        if isinstance(exc, MetadataHold):
                            reason = str(exc)
                        result["metadata"] = {"status": "pending", "reason": reason}
                    return report
        report["status"] = "pending"
        report["reason"] = "Recents did not stay clear within the refresh budget"
    except (Exception, KeyboardInterrupt) as exc:
        report["stable_checks"] = 0
        report["reason"] = str(exc) or type(exc).__name__
        if report["remaining"]:
            report["status"] = "pending"
    return report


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
                if _desktop_run(run):
                    pending.pop("metadata", None)
                    pending["recents"] = _recents_report("unverified")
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
            if _desktop_run(run):
                options["desktop"] = True
            if "desktop_pin_identity" in run:
                if _run_record(directory) != run:
                    raise ValueError("Desktop run changed before cleanup")
                check_pin_identity(run, desktop_pin_identity(home))
                options["pin_identity"] = run["desktop_pin_identity"]
            cleanup = clean_registered(home, workspace, roots, run["started"], seal["ended"], directory, **options)
            if not isinstance(cleanup, dict) or cleanup.get("status") not in ("complete", "pending"):
                raise ValueError("Cleanup did not return a verification status")
    except (Exception, KeyboardInterrupt) as exc:
        cleanup = {"status": "pending", "reason": str(exc) or type(exc).__name__}

    result["cleanup"] = cleanup
    if _desktop_run(run):
        result["recents"] = _check_recents(directory, run, seal, cleanup, result)
    return _save_result(directory, result)


def _run(directory, workspace, command, *, cli_only=False):
    workspace = workspace.expanduser().resolve(strict=True)
    requested = directory.expanduser().absolute()
    directory = requested.parent.resolve(strict=True) / requested.name
    if not workspace.is_dir() or directory == workspace or workspace in directory.parents:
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
        else:
            pins = desktop_pin_identity(home)
            if pins is not None:
                run["desktop_pin_identity"] = pins
            if _desktop_host(home, coordinator):
                run["desktop_recents"] = True
                if pins is not None:
                    from desktop_metadata import capture_owner

                    owner = capture_owner(home, pins)
                    if owner is not None:
                        run["desktop_metadata_owner"] = owner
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
            if _desktop_run(run):
                result["recents"] = _recents_report("unverified")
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

    record = {}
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
        result = {"directory": str(args.run_dir), "test": {"status": "unverified", "exit_code": None},
                  "cleanup": {"status": "pending", "reason": str(exc)}}
        if _desktop_run(record):
            result["recents"] = _recents_report("unverified")
        print(json.dumps(result), file=sys.stderr)
        return 1

    print(json.dumps(result))
    test = result["test"]
    code = test["exit_code"]
    if code:
        return 128 - code if code < 0 else code
    recents = result.get("recents", {})
    return int(test["status"] != "passed" or result["cleanup"]["status"] != "complete"
               or result.get("metadata", {}).get("status") == "pending"
               or recents.get("status") == "pending"
               or (recents.get("refresh_attempts", 0) > 0 and recents["status"] != "checked"))


if __name__ == "__main__":
    sys.exit(main())
