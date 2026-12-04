"""Dispatch a development plan to independent Codex roots and install cross-reviewed edits."""

import argparse
import json
import os
from pathlib import Path
import sys
import time
from uuid import uuid4

from auto import identifier, load, nonempty, run_lock, write_json
from develop_files import (as_text, baseline_read, cleanup_one, decode, edited, encode, install_one,
                           local_name, rollback_one, sha, snapshot, transaction_scope, verify_after)
from peer_files import bind_workspace
from peer_interaction import pending_requests
from peer_rpc import MissingPeerAnswers, PeerRPC, PeerRPCError
from worker_models import V1_PRESETS, options


def obj(properties):
    return {"type": "object", "properties": properties, "required": list(properties),
            "additionalProperties": False}


TEXT = {"type": "string"}
EDIT = obj({"path": TEXT, "before": TEXT, "after": TEXT})
PROPOSAL = obj({"outcome": {"type": "string", "enum": ["edit", "satisfied", "blocked"]},
                "summary": TEXT, "edits": {"type": "array", "items": EDIT}})
REVIEW = obj({"approved": {"type": "boolean"}, "reason": TEXT})


def parse_plan(data):
    if not isinstance(data, dict):
        raise ValueError("Expected a plan JSON object")
    goal = nonempty(data.get("goal"), "goal")
    tasks = data.get("tasks")
    if not isinstance(tasks, list) or not 2 <= len(tasks) <= 8:
        raise ValueError("Assign 2–8 independent tasks per wave")
    seen_ids, seen_files, parsed = set(), set(), []
    for task in tasks:
        if not isinstance(task, dict):
            raise ValueError("Each task must be a JSON object")
        label = identifier(task.get("id"), "task id")
        if label.casefold() in seen_ids:
            raise ValueError(f"Duplicate task: {label}")
        seen_ids.add(label.casefold())
        purpose = nonempty(task.get("goal"), "task goal")
        role = task.get("role", "edit")
        files = task.get("files")
        if role not in ("edit", "check") or not isinstance(files, list):
            raise ValueError(f"{label} must declare a role and file list")
        if role == "check" and files:
            raise ValueError(f"{label} is a read-only verification assignment; use files=[]")
        if role == "edit" and not 1 <= len(files) <= 32:
            raise ValueError(f"{label} must declare 1–32 writable files")
        for rel in files:
            key = local_name(rel).casefold()
            if any(key == old or key.startswith(old + "/") or old.startswith(key + "/")
                   for old in seen_files):
                raise ValueError(f"Overlapping file assignment: {rel}")
            seen_files.add(key)
        row = {"id": label, "goal": purpose, "files": files}
        if "read_files" in task:
            read_files = task["read_files"]
            if not isinstance(read_files, list) or len(read_files) > 32:
                raise ValueError(f"{label} must declare up to 32 read dependencies")
            for rel in read_files:
                local_name(rel)
            row["read_files"] = list(dict.fromkeys(read_files))
        if "title" in task:
            row["title"] = nonempty(task["title"], "task title")
        if role == "check":
            row["role"] = role
        if "profile" in task:
            row["profile"] = options(task["profile"], presets=V1_PRESETS)
        parsed.append(row)
    if not seen_files:
        raise ValueError("An edit wave needs an implementation owner; use research for a read-only goal")
    return {"goal": goal, "tasks": parsed, "profile": options(data.get("profile", {}), presets=V1_PRESETS)}


def freeze(root, directory, plan, *, workspace=None, bindings=None):
    if workspace is None:
        workspace = bind_workspace(root)
    before = {}
    writable = {rel for task in plan["tasks"] for rel in task["files"]}
    for task in plan["tasks"]:
        for rel in (*task["files"], *task.get("read_files", ())):
            if rel in before:
                continue
            path = workspace.path / rel
            if path == directory or directory in path.parents:
                raise ValueError("The run directory cannot be a source of edits")
            data, binding = snapshot(workspace, rel)
            if rel in writable:
                as_text(data)
            if bindings is not None:
                bindings[rel] = binding
            before[rel] = data
    return before


def draft(task, proposal, before):
    if proposal.keys() - PROPOSAL["properties"].keys():
        raise ValueError("Worker proposal contains unexpected fields")
    nonempty(proposal.get("summary"), "worker summary")
    edits = proposal.get("edits")
    outcome = proposal.get("outcome")
    if outcome not in {"edit", "satisfied", "blocked"} or not isinstance(edits, list):
        raise ValueError("Invalid author outcome")
    if outcome == "blocked":
        raise ValueError(proposal["summary"])
    if len(edits) > 256 or (outcome == "satisfied" and edits):
        raise ValueError("Invalid number of edits")
    grouped = {}
    for hunk in edits:
        if not isinstance(hunk, dict) or hunk.get("path") not in task["files"]:
            raise ValueError("Edit outside this task's file assignment")
        if hunk.keys() - EDIT["properties"].keys():
            raise ValueError("Worker edit contains unexpected fields")
        grouped.setdefault(hunk["path"], []).append(hunk)
    updated = {rel: edited(before[rel], hunks) for rel, hunks in grouped.items()}
    changes = {rel: data for rel, data in updated.items() if data != before[rel]}
    if outcome == "edit" and not changes:
        raise ValueError("The proposed edits produce no changes")
    return changes


def author_prompt(plan, task, before, feedback, scratch):
    inputs = {rel: sha(before[rel]) for rel in (*task["files"], *task.get("read_files", ()))}
    contract = (
        "Return only outcome, summary and edits. Use outcome=blocked for critical gaps. "
        "In summary, briefly record any actual assistant roles and observed handles, what you verified, "
        "and what remains unresolved. Include only confirmed links and distinguish tests run from pending checks.\n"
    )
    if task.get("role") == "check":
        return ("Inspect the actual rules and existing checks for your independent verification assignment. "
                "Supply a concrete test oracle and boundary cases for the implementation owner, citing project "
                "evidence. Return outcome=satisfied and edits=[] when your verification assignment is complete. "
                "You will also cross-review an actual proposal. "
                + contract
                + json.dumps({"team_plan": plan, "assignment": task, "feedback": feedback,
                              "scratch_directory": str(scratch)}, ensure_ascii=False))
    return (
        "Implement your assigned task with precise text edits. "
        "Inspect the actual project using your host tools. Copy files to your private scratch directory "
        "when writing draft code or running checks that modify files. Leave shared project paths untouched "
        "until the coordinator applies the independently approved proposal. Treat declared read_files "
        "as review inputs. Tell the coordinator if a required dependency is missing from that list. "
        "Return ordered {path, before, after} replacements using exact unique unchanged context, "
        "or before=\"\" for a new or empty file. The coordinator applies these edits after another root reviews them. "
        "Keep all scratch writes within your assignment. Preserve existing user work. "
        "If the request is already satisfied, cite specific evidence and return outcome=satisfied. "
        + contract
        + json.dumps({"team_plan": plan, "your_assignment": task, "baseline_sha256": inputs,
                      "review_feedback": feedback, "scratch_directory": str(scratch)}, ensure_ascii=False))


def adjacent_proposals(label, proposals):
    """Include the other authors' candidate patches, with a bounded budget per author."""
    others = {key: value for key, value in proposals.items() if key != label}
    budget = 48000 // max(1, len(others))
    context = {}
    for key, candidate in others.items():
        body = json.dumps(candidate, ensure_ascii=False)
        if len(body) <= budget:
            context[key] = candidate
        else:
            context[key] = {"summary": candidate["summary"][:1000],
                            "paths": sorted({h["path"] for h in candidate["edits"]}),
                            "partial_preview": body[:budget], "truncated": True}
    return context


def review_prompt(plan, task, proposal, adjacent, snapshot, scratch):
    return (
        "As a different independent root, verify the worker's proposal and own the verdict. "
        "Read relevant source, declared read_files and tests using your host tools. "
        "Use your private scratch directory for any written files or tests that modify files. "
        "Compare each replacement to the original. Check behavior, scope and shared contracts "
        "against the candidate snapshot and the neighbor proposals. "
        "Withhold approval and name the missing evidence if a truncated proposal or another gap prevents verification. "
        "Approve only when the static candidate resolves the goal. A satisfied result needs concrete project evidence. "
        "For role=check, assess the independent contract or test oracle. The coordinator runs runtime tests. "
        "Return only approved and reason. In reason, give the basis for the verdict, actual assistant roles and "
        "observed handles if used, what you verified and any unresolved items. Include only confirmed links.\n"
        + json.dumps({"team_plan": plan, "review_assignment": task, "proposal": proposal, "neighbors": adjacent,
                      "snapshot": snapshot, "scratch_directory": str(scratch)},
                     ensure_ascii=False))


def worker_title(project, task):
    project = " ".join(project.split())[:32].rstrip() or "项目"
    purpose = " ".join(task.get("title", task["goal"]).split())
    prefix = f"{project} · "
    suffix = f" [{task['id']}]"
    available = 120 - len(prefix) - len(suffix)
    if len(purpose) > available:
        purpose = purpose[:available - 1].rstrip() + "…"
    return f"{prefix}{purpose}{suffix}"


def collaborate(rpc, plan, before, directory, deadline, result, *, project):
    tasks = plan["tasks"]
    ids = [task["id"] for task in tasks]
    roots = {}
    scratch = {}
    result["workers"] = []
    for task in tasks:
        scratch[task["id"]] = directory / "drafts" / task["id"]
        scratch[task["id"]].mkdir(mode=0o700, parents=True, exist_ok=False)
        title = worker_title(project, task)
        tid = rpc.start_root(profile=task.get("profile"), title=title)
        if tid in roots.values():
            raise ValueError("Codex returned duplicate worker roots")
        roots[task["id"]] = tid
        worker = {"task": task["id"], "role": task.get("role", "edit"), "thread_id": tid, "title": title}
        if tid in getattr(rpc, "profiles", {}):
            worker["profile"] = rpc.profiles[tid]
        permissions = getattr(rpc, "permissions", {})
        if isinstance(permissions, dict) and tid in permissions:
            worker["host_permissions"] = permissions[tid]
        result["workers"].append(worker)
        write_json(directory / "progress.json", result)
    for i, worker in enumerate(result["workers"]):
        worker["reviewer_thread_id"] = roots[ids[(i + 1) % len(ids)]]
    write_json(directory / "progress.json", result)
    reviewers = {row["task"]: row["reviewer_thread_id"] for row in result["workers"]}
    by_id = {task["id"]: task for task in tasks}
    feedback, proposals, changes = {}, {}, {}
    for round_number in (1, 2):
        pending = [label for label in ids if label not in proposals]
        prompts = {roots[label]: worker_title(project, by_id[label]) + "\n" + author_prompt(
                       plan, by_id[label], before, feedback.get(label, ""), scratch[label])
                   for label in pending}
        try:
            replies = rpc.run_turns(prompts, max(0, deadline - time.monotonic()), PROPOSAL)
        except MissingPeerAnswers as exc:
            replies = exc.replies
        except PeerRPCError as exc:
            if getattr(exc, "completed_replies", None):
                write_json(directory / f"partial-authors-{round_number}.json", exc.completed_replies)
            raise
        for label in pending:
            try:
                if roots[label] not in replies:
                    raise ValueError("Author completed without a final response")
                answer = json.loads(replies[roots[label]])
                if not isinstance(answer, dict):
                    raise ValueError("Worker must return a JSON object")
                changes[label] = draft(by_id[label], answer, before)
                proposals[label] = answer
            except (ValueError, KeyError, TypeError) as exc:
                feedback[label] = str(exc)
        write_json(directory / f"proposals-{round_number}.json", proposals)
        if len(proposals) != len(tasks):
            continue
        # A revision can invalidate an earlier approval across a module boundary.
        # Review the entire new candidate set, including unchanged proposals.
        updated = {rel: data for label in ids for rel, data in changes[label].items()}
        snapshot = review_snapshot(before, updated)
        prompts = {label: review_prompt(plan, by_id[label], proposals[label],
                                        adjacent_proposals(label, proposals), snapshot,
                                        scratch[ids[(i + 1) % len(ids)]])
                   for i, label in enumerate(ids)}
        evidence = {}
        pending_reviews = ids
        for _ in range(2):
            try:
                verdicts = rpc.run_turns(
                    {reviewers[label]: prompts[label] for label in pending_reviews},
                    max(0, deadline - time.monotonic()), REVIEW)
            except MissingPeerAnswers as exc:
                verdicts = exc.replies
            except PeerRPCError as exc:
                if getattr(exc, "completed_replies", None):
                    write_json(directory / f"partial-reviews-{round_number}.json", exc.completed_replies)
                raise
            malformed = {}
            for label in pending_reviews:
                reviewer = reviewers[label]
                try:
                    if reviewer not in verdicts:
                        raise ValueError("Missing reviewer response")
                    verdict = json.loads(verdicts[reviewer])
                    if not isinstance(verdict, dict):
                        raise ValueError("Review must be a JSON object")
                    if verdict.keys() - REVIEW["properties"].keys():
                        raise ValueError("Review contains unexpected fields")
                    if not isinstance(verdict.get("approved"), bool):
                        raise ValueError("Review approval must be a JSON boolean")
                    reason = nonempty(verdict.get("reason"), "review reason")
                except (ValueError, TypeError, RecursionError) as exc:
                    malformed[label] = str(exc)
                    continue
                answer = proposals[label]
                evidence[label] = {"summary": answer["summary"], "outcome": answer["outcome"],
                                   "review": reason, "round": round_number, "approved": verdict["approved"],
                                   "candidate_sha256": snapshot["candidate_sha256"]}
            if not malformed:
                break
            pending_reviews = list(malformed)
        evidence = {label: evidence[label] for label in ids if label in evidence}
        result["evidence"] = evidence
        write_json(directory / f"reviews-{round_number}.json", evidence)
        if malformed:
            raise ValueError("Malformed review responses after retry: " + json.dumps(malformed, ensure_ascii=False))
        for label, row in evidence.items():
            if not row["approved"]:
                feedback[label] = row["review"]
                del proposals[label]
        if len(proposals) == len(tasks):
            return updated
    raise ValueError("Unresolved assignments: " + json.dumps(
        {label: feedback.get(label, "Missing independent approval") for label in ids if label not in proposals},
        ensure_ascii=False))


def review_snapshot(before, changes):
    fingerprints = {rel: sha(data) for rel, data in before.items()}
    return snapshot_fingerprints(fingerprints, {rel: sha(data) for rel, data in changes.items()})


def snapshot_fingerprints(baseline, changed):
    snapshot = {"baseline_sha256": baseline, "changed_sha256": changed}
    content = json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return {**snapshot, "candidate_sha256": sha(content)}


def check_baseline(root, baseline, message):
    for rel, fingerprint in baseline.items():
        if sha(baseline_read(root, rel)) != fingerprint:
            raise ValueError(f"{message}: {rel}")


def settle(root, directory, journal):
    state_file = directory / "transaction.json"
    with transaction_scope(root, journal, lambda: write_json(state_file, journal)):
        settle_files(root, directory, state_file, journal)


def check_approvals(directory, journal):
    if "candidate_sha256" not in journal:
        return
    candidate = snapshot_fingerprints(journal["baseline"], {
        change["path"]: sha(decode(change["after"])) for change in journal["changes"]
    })["candidate_sha256"]
    if journal["candidate_sha256"] != candidate:
        raise ValueError("The journal candidate no longer matches the independently reviewed snapshot")
    receipt = load(directory / "progress.json")
    approvals = receipt["evidence"]
    workers = receipt["workers"]
    roots = {worker["thread_id"] for worker in workers}
    if len(roots) != len(workers) or len(roots) < 2 or set(approvals) != {worker["task"] for worker in workers}:
        raise ValueError("The journal has no complete independent review receipt")
    for worker in workers:
        reviewer = worker["reviewer_thread_id"]
        row = approvals[worker["task"]]
        if (reviewer not in roots or reviewer == worker["thread_id"] or row["approved"] is not True
                or row["candidate_sha256"] != candidate or row["round"] not in (1, 2)
                or load(directory / f"reviews-{row['round']}.json")[worker["task"]] != row):
            raise ValueError(f"The independent approval does not match the current candidate: {worker['task']}")


def settle_files(root, directory, state_file, journal):
    changes = journal["changes"]
    changed_paths = {change["path"] for change in changes}
    baseline_only = {rel: fingerprint for rel, fingerprint in journal["baseline"].items()
                     if rel not in changed_paths}
    if journal["phase"] == "reviewed":
        check_approvals(directory, journal)
        check_baseline(root, journal["baseline"], "Changed since dispatch")
        journal["phase"] = "applying"
        write_json(state_file, journal)
    if journal["phase"] == "applying":
        try:
            check_approvals(directory, journal)
            check_baseline(root, baseline_only, "Changed since dispatch")
            for i, change in enumerate(changes):
                if i >= journal["attempted"]:
                    journal["attempted"] = i + 1
                    write_json(state_file, journal)
                install_one(root, change["path"], decode(change["before"]), decode(change["after"]), change["nonce"])
            for change in changes:
                verify_after(root, change)
            check_baseline(root, baseline_only, "Subsequent concurrent change in assigned file")
            journal["phase"] = "committed"
            write_json(state_file, journal)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            journal.update(phase="rolling_back", error=str(exc))
            write_json(state_file, journal)
    if journal["phase"] == "rolling_back":
        errors = []
        for change in reversed(changes[:journal["attempted"]]):
            try:
                rollback_one(root, change)
            except (OSError, ValueError) as exc:
                errors.append(str(exc))
        if errors:
            raise ValueError("Concurrent changes or filesystem errors prevented rollback: " + " | ".join(errors))
        journal["phase"] = "rolled_back"
        write_json(state_file, journal)
    if journal["phase"] != "committed":
        raise ValueError(f"Edits were rolled back: {journal.get('error', 'incomplete transaction')}")
    check_approvals(directory, journal)
    for change in changes:
        verify_after(root, change)
    check_baseline(root, baseline_only, "Committed file has since changed")
    for change in changes:
        cleanup_one(root, change)
    for change in changes:
        verify_after(root, change)
    check_baseline(root, baseline_only, "Committed file has since changed")


def run(args, root, directory, result):
    journal_path = directory / "transaction.json"
    if args.resume:
        journal = load(journal_path)
        if str(root) != journal["workspace"]:
            raise ValueError("Run directory is bound to a different workspace")
        result.update(load(directory / "progress.json"))
    else:
        if str(args.plan) == "-":
            stream = getattr(sys.stdin, "buffer", sys.stdin)
            data = stream.read()
            plan = parse_plan(json.loads(data.decode("utf-8-sig") if isinstance(data, bytes) else data))
        else:
            plan = parse_plan(load(args.plan))
        write_json(directory / "plan.json", plan)
        workspace = bind_workspace(root)
        bindings = {}
        before = freeze(root, directory, plan, workspace=workspace, bindings=bindings)
        result.update(status="working", goal=plan["goal"], workspace=str(root))
        write_json(directory / "progress.json", result)
        deadline = time.monotonic() + args.timeout
        profile = dict(plan["profile"])
        profile.update({k: getattr(args, k) for k in ("model", "effort", "difficulty") if getattr(args, k, None)})
        with PeerRPC(root, codex=args.codex, worker_profile=profile, deadline=deadline,
                     team_members=True, workspace=workspace, inherit_permissions=True,
                     interaction_dir=directory / "interactions") as rpc:
            try:
                updated = collaborate(rpc, plan, before, directory, deadline, result, project=root.name or root.anchor)
            finally:
                title_errors = getattr(rpc, "title_errors", {})
                if isinstance(title_errors, dict) and title_errors:
                    result["pending_titles"] = dict(title_errors)
                requests = getattr(rpc, "approval_requests", {})
                if isinstance(requests, dict) and requests:
                    result["interactive_server_requests"] = dict(requests)
        result["changed_files"] = [{"path": rel, "before_sha256": sha(before[rel]), "after_sha256": sha(data)}
                                   for rel, data in updated.items()]
        result["status"] = "reviewed"
        write_json(directory / "progress.json", result)
        journal = {"phase": "reviewed", "attempted": 0, "workspace": str(root),
                   "candidate_sha256": review_snapshot(before, updated)["candidate_sha256"],
                   "workspace_identity": workspace.root, "bindings": bindings,
                   "baseline": {rel: sha(data) for rel, data in before.items()},
                   "changes": [{"path": rel, "before": encode(before[rel]), "after": encode(data),
                                "nonce": uuid4().hex} for rel, data in updated.items()]}
        write_json(journal_path, journal)
    settle(root, directory, journal)
    result.update(status="applied", verification="The coordinating chat must run the requested project checks")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--run-dir", type=Path, help="Private directory for this wave; allocated automatically for a new plan")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--plan", type=Path)
    action.add_argument("--resume", action="store_true", help="Recover a reviewed transaction using its journal")
    action.add_argument("--status", action="store_true", help="Read the latest receipt without starting or resuming work")
    parser.add_argument("--codex", default="codex")
    parser.add_argument("--model")
    parser.add_argument("--effort")
    parser.add_argument("--difficulty", choices=V1_PRESETS)
    parser.add_argument("--timeout", type=int, default=900, help="Total Codex wall time in seconds")
    args = parser.parse_args(argv)
    result = {"status": "failed"}
    try:
        root = args.workspace.resolve(strict=True)
        if not root.is_dir() or args.timeout <= 0:
            raise ValueError("Expected an existing workspace and positive timeout")
        if (args.resume or args.status) and not args.run_dir:
            raise ValueError("Specify the existing --run-dir for status or resume")
        home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        directory = (args.run_dir or home / "coordination-runs" / "development" / uuid4().hex).resolve()
        if args.status:
            path = directory / "result.json"
            receipt = load(path if path.is_file() else directory / "progress.json")
            if receipt.get("workspace") != str(root):
                raise ValueError("Run directory is bound to a different workspace")
            if not path.is_file():
                receipt["requests"] = pending_requests(directory / "interactions")
            print(json.dumps(receipt, ensure_ascii=False), flush=True)
            return 1 if receipt.get("status") == "failed" else 0
        if args.resume:
            if not (directory / "transaction.json").is_file():
                raise ValueError(
                    "No reviewed transaction to recover. Check --status with the same --workspace "
                    "and --run-dir. Confirm any previous run owner has exited before handoff or replacement."
                )
            if load(directory / "transaction.json").get("workspace") != str(root):
                raise ValueError("Run directory is bound to a different workspace")
        else:
            directory.mkdir(mode=0o700, parents=True, exist_ok=False)
        print(f"Codex development run: {directory}", file=sys.stderr, flush=True)
        result["run_dir"] = str(directory)
        result["workspace"] = str(root)
        with run_lock(directory):
            try:
                run(args, root, directory, result)
            except (ValueError, OSError, KeyError, TypeError, PeerRPCError) as exc:
                result.update(status="failed", error=str(exc))
            write_json(directory / "result.json", result)
    except (ValueError, OSError, KeyError, TypeError) as exc:
        result.update(status="failed", error=str(exc))
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0 if result["status"] == "applied" else 1


if __name__ == "__main__":
    raise SystemExit(main())
