"""Execute one workspace-bound request from the DSH coordination tool."""

import argparse
from contextlib import ExitStack, redirect_stdout
import io
import json
from pathlib import Path
import sqlite3
import sys

from auto import SUMMARY_SCHEMA, load, nonempty, report, run_lock, validate_shape, write_json
from auto_run import Run, transaction
from peer_interaction import pending_requests, respond
from worker_models import options, reject_misplaced_profile


def edit_receipt(record, child, result, code):
    record.update(status=result["status"], workers=result.get("workers", []),
                  changed_files=result.get("changed_files", []), evidence=result.get("evidence", {}),
                  result_file=str(child / "result.json"))
    if code or record["status"] != "applied":
        record.update(status="failed", error=(result.get("error") or "Edit wave did not finish")[:4000])
    else:
        record.pop("error", None)
        record["verification"] = "Run the requested project tests from DSH before final delivery."


def research_receipt(record, result, result_path, report_path, failure=None):
    record.update(status=result["status"], workers=result.get("peers", []),
                  result_file=str(result_path), report_file=str(report_path))
    if failure:
        record.update(status="failed", error=failure[:4000])
    else:
        record.pop("error", None)
        record.update(conclusion=result["synthesis"]["conclusion"], limits=result["synthesis"]["limits"])


def start(root, directory, spec):
    if not isinstance(spec, dict):
        raise ValueError("Expected a JSON request")
    reject_misplaced_profile(spec, "request")
    mode = spec.get("mode")
    goal = nonempty(spec.get("goal"), "goal")
    profile = options(spec.get("profile", {}))
    host_mode = spec.get("host_mode")
    if mode == "edit":
        from dsh_work import main as work, parse_plan
        plan = parse_plan({"goal": goal, "tasks": spec.get("tasks"), "profile": profile})
    elif mode == "research":
        peers, routes = spec.get("peers", 2), spec.get("routes")
        if type(peers) is not int or not 2 <= peers <= 8:
            raise ValueError("peers must be 2–8")
        if routes is not None and (type(routes) is not int or not 1 <= routes <= 128):
            raise ValueError("routes must be 1–128")
    else:
        raise ValueError("Choose edit or research")

    record = {"workspace": str(root), "run_id": directory.name, "mode": mode,
              "status": "running", "workers": []}
    write_json(directory / "receipt.json", record)
    if mode == "edit":
        plan_file = directory / "plan.json"
        write_json(plan_file, plan)
        child = directory / "work"
        with redirect_stdout(io.StringIO()):
            code = work(["--workspace", str(root), "--run-dir", str(child), "--plan", str(plan_file)],
                        interaction_dir=directory / "interactions", host_mode=host_mode)
        if not (child / "result.json").is_file():
            raise ValueError("Codex work driver did not produce a result")
        edit_receipt(record, child, load(child / "result.json"), code)
    else:
        from auto import main as research
        arguments = ["--workspace", str(root), "--runs-root", str(directory / "analysis"),
                     "--peers", str(peers), "--goal=" + goal]
        if routes is not None:
            arguments += ["--routes", str(routes)]
        for key, value in profile.items():
            arguments += ["--" + key, value]
        if "peer_profiles" in spec:
            arguments += ["--peer-profiles", json.dumps(spec["peer_profiles"])]
        code, summary = research(arguments, interaction_dir=directory / "interactions", host_mode=host_mode)
        if code and not summary.get("result_file"):
            raise ValueError(summary.get("message") or summary["status"])
        result = load(Path(summary["result_file"]))
        failure = (summary.get("message") or summary["status"]) if code else None
        research_receipt(record, result, summary["result_file"], summary["report_file"], failure)
    write_json(directory / "receipt.json", record)
    return record


def reconcile_edit(root, directory, receipt):
    """Both run locks are held. Rebuild a missing final receipt without applying any edits."""
    from dsh_work import check_approvals
    from dsh_work_files import baseline_read, decode, sha, transaction_scope, verify_after

    child = directory / "work"
    if not (child / "result.json").is_file():
        return
    result = load(child / "result.json")
    if result["status"] != "applied":
        return
    journal = load(child / "transaction.json")
    plan = load(directory / "plan.json")
    changes = [{"path": change["path"], "before_sha256": sha(decode(change["before"])),
                "after_sha256": sha(decode(change["after"]))} for change in journal["changes"]]
    tasks = [task["id"] for task in plan["tasks"]]
    if (receipt["run_id"] != directory.name or receipt["workspace"] != str(root)
            or journal["workspace"] != str(root) or journal["phase"] != "committed"
            or result["workspace"] != str(root) or result["run_dir"] != str(child)
            or result["goal"] != plan["goal"] or result["changed_files"] != changes
            or result["evidence"] != journal["approvals"]
            or result["review_read_files"] != journal["review_read_files"]
            or set(tasks) != set(journal["review_workers"])
            or result["workers"] != [journal["review_workers"][task] for task in tasks]):
        raise ValueError("The recovered work does not match the bridge plan and approved transaction")
    check_approvals(child, journal)
    changed = {row["path"] for row in changes}
    baseline = {key: value for key, value in journal["baseline"].items() if key not in changed}
    with transaction_scope(root, journal, None):
        for change in journal["changes"]:
            verify_after(root, change)
        for rel, digest in baseline.items():
            if sha(baseline_read(root, rel)) != digest:
                raise ValueError(f"Committed dependency has since changed: {rel}")
    updated = dict(receipt)
    edit_receipt(updated, child, result, 0)
    write_json(directory / "receipt.json", updated)
    receipt.update(updated)
    receipt.pop("error", None)


def reconcile_research(root, directory, child, receipt):
    """Recover a completed synthesis without starting workers or modifying the board."""
    result_path, report_path = child / "result.json", child / "report.md"
    if not result_path.is_file():
        return
    result = load(result_path)
    if result["status"] != "completed":
        return
    request, plan = load(child / "request.json"), load(child / "plan.json")
    run = Run(plan, child, None, timeout_seconds=0, max_rounds=2, poll_interval=1)
    with transaction(run.db, write=False) as conn:
        saved = conn.execute("SELECT fingerprint FROM automation WHERE id = 1").fetchone()
        if (not saved or saved[0] != run.fingerprint
                or not conn.execute("SELECT 1 FROM project WHERE state = 'finished'").fetchone()):
            raise ValueError("The research board is unfinished or belongs to another plan")
    recorded = run.report("finished", "")
    summary = result["synthesis"]
    validate_shape(summary, SUMMARY_SCHEMA)
    nonempty(summary["conclusion"], "conclusion")
    rendered = report(result).encode("utf-8")
    if report_path.read_bytes() not in (rendered, rendered.replace(b"\n", b"\r\n")):
        raise ValueError("Research report is out of date. Resume the child to refresh it")
    if (request["cwd"] != str(root) or plan["cwd"] != str(root)
            or request["goal"] != plan["goal"] or result["goal"] != plan["goal"]
            or receipt.get("result_file", str(result_path)) != str(result_path)
            or result["board"] != str(run.db)
            or recorded["status"] != "completed" or recorded["routes"] != result["routes"]
            or [(p["alias"], p["thread_id"]) for p in recorded["peers"]] !=
               [(p["alias"], p["thread_id"]) for p in result["peers"]]
            or {r["id"] for r in recorded["routes"] if r["state"] == "accepted"} != set(run.routes)
            or {row["route"] for row in summary["basis"] if nonempty(row["finding"], "finding")} != set(run.routes)):
        raise ValueError("The recovered research does not match the original request and approved routes")
    updated = dict(receipt)
    research_receipt(updated, result, result_path, report_path)
    write_json(directory / "receipt.json", updated)
    receipt.update(updated)
    receipt.pop("error", None)


def try_lock(stack, directory):
    try:
        stack.enter_context(run_lock(directory))
    except ValueError:
        return False
    return True


def status(root, directory):
    path = directory / "receipt.json"
    receipt = load(path)
    if Path(receipt["workspace"]) != root or receipt["run_id"] != directory.name:
        raise ValueError("This receipt belongs to another workspace or run")
    child = directory / "work"
    # A completed child may be newer than the parent after a stop or a manual resume.
    recoverable = {"running", "failed", "interrupted"}
    if receipt["status"] in recoverable:
        with ExitStack() as locks:
            active = not try_lock(locks, directory)
            has_child = False
            if not active:
                receipt = load(path)
                if receipt["status"] not in recoverable:
                    return receipt
                if receipt.get("mode") == "research":
                    # The bridge creates exactly one run. Never guess between several results.
                    children = [p.parent for p in (directory / "analysis").glob("*/request.json")]
                    child = children[0] if len(children) == 1 else None
                has_child = child is not None and child.is_dir()
                active = has_child and not try_lock(locks, child)
            if active:
                # A manual resume can be newer than the stored failure.
                receipt.update(status="running")
                receipt.pop("error", None)
            else:
                if has_child:
                    try:
                        if receipt.get("mode") == "research":
                            reconcile_research(root, directory, child, receipt)
                        elif receipt.get("mode") == "edit":
                            reconcile_edit(root, directory, receipt)
                    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as error:
                        receipt.update(status="interrupted", error=f"Could not verify recovered work: {error}")
                if receipt["status"] == "running":
                    receipt.update(status="interrupted", error="The DSH bridge stopped before issuing a final receipt.")
        if receipt["status"] in {"running", "interrupted"} and receipt.get("mode") == "edit":
            progress = child / "progress.json"
            if progress.is_file():
                item = load(progress)
                receipt.update(workers=item.get("workers", []), phase=item.get("status"))
        if receipt["status"] == "running":
            receipt["requests"] = pending_requests(directory / "interactions")[:8]
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--run-dir", type=Path, required=True)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--status", action="store_true")
    action.add_argument("--respond", help="Forward a JSON response to a pending request from this run")
    args = parser.parse_args()
    owned = False
    try:
        root = args.workspace.resolve(strict=True)
        if not root.is_dir():
            raise ValueError("Expected a project directory")
        directory = args.run_dir.resolve()
        if args.status:
            result = status(root, directory)
        elif args.respond:
            if status(root, directory)["status"] != "running":
                raise ValueError("This run is no longer waiting for peer input")
            raw = sys.stdin.buffer.read(256 * 1024 + 1)
            if len(raw) > 256 * 1024:
                raise ValueError("DSH response exceeds 256 KiB")
            respond(directory / "interactions", args.respond, json.loads(raw))
            result = {"status": "submitted", "request_id": args.respond}
        else:
            directory.mkdir(mode=0o700, parents=True, exist_ok=False)
            owned = True
            raw = sys.stdin.buffer.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise ValueError("DSH request exceeds 1 MiB")
            with run_lock(directory):
                result = start(root, directory, json.loads(raw.decode("utf-8-sig")))
    except (Exception, KeyboardInterrupt) as error:
        result = {"status": "failed", "error": (str(error) or type(error).__name__)[:4000]}
        if owned:
            previous = directory / "receipt.json"
            if previous.is_file():
                result = {**load(previous), **result}
            result.update(workspace=str(root), run_id=directory.name)
            write_json(directory / "receipt.json", result)
    # Preserve the full record on disk; bound the copy sent through DSH's tool channel.
    view = dict(result)
    if "conclusion" in view:
        view["conclusion"] = view["conclusion"][:6000]
        view["limits"] = [str(item)[:500] for item in view["limits"][:16]]
    if "evidence" in view:
        view["evidence"] = {k: {a: b[:600] if isinstance(b, str) else b for a, b in v.items()}
                            for k, v in view["evidence"].items()}
        view["changed_files"] = view["changed_files"][:32]
        view["changed_file_count"] = len(result["changed_files"])
    print(json.dumps(view, ensure_ascii=False), flush=True)
    return int(result["status"] in {"failed", "interrupted"})


if __name__ == "__main__":
    raise SystemExit(main())
