"""Run one DSH-planned wave of independent Codex authors and cross-reviewers."""

import argparse
import json
from pathlib import Path
import sys
import time
from uuid import uuid4

from auto import identifier, load, nonempty, run_lock, write_json
from dsh_work_files import (as_text, baseline_read, cleanup_one, decode, edited, encode, install_one, local_name,
                            rollback_one, sha, snapshot, transaction_scope, verify_after)
from peer_files import bind_workspace
from peer_rpc import MissingPeerAnswers, PeerRPC, PeerRPCError
from worker_models import options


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
        raise ValueError("DSH must assign 2–8 independent tasks per wave")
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
        read_files = task.get("read_files", [])
        if role not in ("edit", "check") or not isinstance(files, list):
            raise ValueError(f"{label} must declare a role and file list")
        if not isinstance(read_files, list) or len(read_files) > 32:
            raise ValueError(f"{label} may declare up to 32 critical read-only dependencies")
        read_keys = [local_name(rel).casefold() for rel in read_files]
        if len(set(read_keys)) != len(read_keys):
            raise ValueError(f"{label} declares a duplicate read-only dependency")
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
        if read_files:
            row["read_files"] = read_files
        if role == "check":
            row["role"] = role
        if "profile" in task:
            row["profile"] = options(task["profile"])
        parsed.append(row)
    if not seen_files:
        raise ValueError("An edit wave needs an implementation owner; use research for a read-only goal")
    for task in parsed:
        for rel in task.get("read_files", []):
            if any(rel.casefold() == key or rel.casefold().startswith(key + "/") or key.startswith(rel.casefold() + "/")
                   for key in seen_files):
                raise ValueError(f"Read-only dependency {rel} overlaps a write assignment")
    return {"goal": goal, "tasks": parsed, "profile": options(data.get("profile", {}))}


def freeze(root, directory, plan, *, workspace=None, bindings=None):
    workspace = bind_workspace(root) if workspace is None else workspace
    before = {}
    for task in plan["tasks"]:
        for rel in task["files"] + task.get("read_files", []):
            if rel in before:
                continue
            path = workspace.path / rel
            if path == directory or directory in path.parents:
                raise ValueError("The run directory cannot be a source of edits")
            data, binding = snapshot(workspace, rel)
            as_text(data)
            before[rel] = data
            if bindings is not None:
                bindings[rel] = binding
    return before


def draft(task, proposal, before):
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
        grouped.setdefault(hunk["path"], []).append(hunk)
    updated = {rel: edited(before[rel], hunks) for rel, hunks in grouped.items()}
    changes = {rel: data for rel, data in updated.items() if data != before[rel]}
    if outcome == "edit" and not changes:
        raise ValueError("The proposed edits produce no changes")
    return changes


def author_prompt(plan, task, before, feedback):
    inputs = {rel: sha(before[rel]) for rel in task["files"] + task.get("read_files", [])}
    if task.get("role") == "check":
        return ("DSH assigned you an independent read-only verification task. Inspect the actual rules and "
                "existing checks. Supply a concrete test oracle and boundary cases for the implementation owner, "
                "citing project evidence. Return outcome=satisfied and edits=[] when this verification work is "
                "complete. The software may still need the owner's changes. You will also cross-review an actual "
                "proposal. Report constraints that cannot be verified.\n"
                + json.dumps({"team_plan": plan, "assignment": task, "feedback": feedback,
                              "baseline_sha256": inputs}, ensure_ascii=False))
    return (
        "DSH is the coordinator. Implement your assigned task with precise text edits. "
        "Inspect the actual workspace files and existing test conventions using workspace_read/list. "
        "Return ordered {path, before, after} replacements using exact unique unchanged context, "
        "or before=\"\" for a new or empty file. The coordinator applies these edits after peer review. "
        "Do not delete files or edit files assigned to others. Preserve existing user work. "
        "If the request is already satisfied, cite specific evidence and return outcome=satisfied. "
        "If impossible within your assignment return blocked. Never claim you ran tests you did not run.\n"
        + json.dumps({"team_plan": plan, "your_assignment": task, "baseline_sha256": inputs,
                      "review_feedback": feedback}, ensure_ascii=False))


def fingerprint(value):
    return sha(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8"))


def review_prompt(plan, task, candidate):
    return (
        "Independently verify a different worker's proposal. Read relevant source and tests via "
        "workspace_read/list, check semantics, scope and interactions with the other assignments. "
        "Compare every replacement to the original. Review the proposed result even though the "
        "coordinator has not applied it yet. Approve only if this resolves the assigned goal. "
        "A satisfied/no-edit result must already be supported by concrete project evidence. "
        "For a role=check assignment assess the independent contract or test oracle it delivered. "
        "Give the specific reason for your verdict; reserve runtime tests for DSH's final verification.\n"
        + json.dumps({"team_plan": plan, "review_assignment": task, **candidate},
                     ensure_ascii=False))


def collaborate(rpc, plan, before, directory, deadline, result):
    tasks = plan["tasks"]
    ids = [task["id"] for task in tasks]
    roots = {task["id"]: rpc.start_root(profile=task["profile"]) if "profile" in task else rpc.start_root()
             for task in tasks}
    if len(set(roots.values())) != len(ids):
        raise ValueError("Codex returned duplicate worker roots")
    result["workers"] = [{
        "task": label, "thread_id": roots[label], "reviewer_thread_id": roots[ids[(i + 1) % len(ids)]]}
        for i, label in enumerate(ids)]
    for worker, task in zip(result["workers"], tasks):
        worker["role"] = task.get("role", "edit")
        if worker["thread_id"] in getattr(rpc, "profiles", {}):
            worker["profile"] = rpc.profiles[worker["thread_id"]]
    write_json(directory / "progress.json", result)
    reviewers = {row["task"]: row["reviewer_thread_id"] for row in result["workers"]}
    pending = {task["id"]: task for task in tasks}
    baseline = {rel: sha(data) for rel, data in before.items()}
    baseline_key = fingerprint(baseline)
    feedback, all_changes, evidence = {}, {}, {}
    for round_number in (1, 2):
        prompts = {roots[label]: author_prompt(plan, task, before, feedback.get(label, ""))
                   for label, task in pending.items()}
        try:
            replies = rpc.run_turns(prompts, max(0, deadline - time.monotonic()), PROPOSAL)
        except MissingPeerAnswers as error:
            replies = error.replies
        valid, changes = {}, {}
        for label, task in pending.items():
            try:
                answer = json.loads(replies[roots[label]])
                if not isinstance(answer, dict):
                    raise ValueError("Worker must return a JSON object")
                changes[label] = draft(task, answer, before)
                valid[label] = answer
            except (ValueError, KeyError, TypeError) as exc:
                feedback[label] = str(exc)
        write_json(directory / f"proposals-{round_number}.json", valid)
        candidates = {}
        for label, answer in valid.items():
            candidate = {"proposal": answer, "baseline_sha256": baseline,
                         "after_sha256": {rel: sha(data) for rel, data in changes[label].items()}}
            candidates[label] = {**candidate, "candidate_sha256": fingerprint(candidate)}
        prompts = {reviewers[label]: review_prompt(plan, pending[label], candidate)
                   for label, candidate in candidates.items()}
        try:
            verdicts = rpc.run_turns(prompts, max(0, deadline - time.monotonic()), REVIEW) if prompts else {}
        except MissingPeerAnswers as error:
            verdicts = error.replies
        for label, answer in valid.items():
            try:
                verdict = json.loads(verdicts[reviewers[label]])
                if not isinstance(verdict, dict) or type(verdict.get("approved")) is not bool:
                    raise ValueError("Invalid review decision")
                reason = nonempty(verdict.get("reason"), "review reason")
            except (ValueError, KeyError, TypeError) as error:
                feedback[label] = str(error)
                continue
            evidence[label] = {"summary": answer["summary"], "outcome": answer["outcome"],
                               "review": reason, "round": round_number, "approved": verdict.get("approved") is True,
                               "author_thread_id": roots[label], "reviewer_thread_id": reviewers[label],
                               "candidate_sha256": candidates[label]["candidate_sha256"],
                               "after_sha256": candidates[label]["after_sha256"], "baseline_sha256": baseline_key}
            if evidence[label]["approved"]:
                all_changes.update(changes[label])
                del pending[label]
            else:
                feedback[label] = reason
        result["evidence"] = evidence
        write_json(directory / f"reviews-{round_number}.json", evidence)
        if not pending:
            return all_changes
    raise ValueError("Unresolved assignments: " + json.dumps(
        {label: feedback.get(label, "Missing independent approval") for label in pending}, ensure_ascii=False))


def check_baseline(root, baseline, message):
    for rel, digest in baseline.items():
        if sha(baseline_read(root, rel)) != digest:
            raise ValueError(f"{message}: {rel}")


def check_approvals(directory, journal):
    if "approvals" not in journal:
        return  # Older V2 journals retain the original recorded baseline checks.
    baseline = journal["baseline"]
    people = journal["review_workers"]
    if set(journal["approvals"]) != set(people) or len(set(row["thread_id"] for row in people.values())) != len(people):
        raise ValueError("The transaction does not contain the complete independent review set")
    expected = {change["path"]: sha(decode(change["after"])) for change in journal["changes"]}
    verified = {}
    for label, record in journal["approvals"].items():
        author = people[label]["thread_id"]
        reviewer = people[label]["reviewer_thread_id"]
        if (author != record["author_thread_id"] or reviewer != record["reviewer_thread_id"]
                or reviewer == author or reviewer not in {person["thread_id"] for person in people.values()}):
            raise ValueError(f"Independent review identity is missing: {label}")
        if record["approved"] is not True or record["baseline_sha256"] != fingerprint(baseline):
            raise ValueError(f"Independent review does not match the baseline: {label}")
        round_number = record["round"]
        if type(round_number) is not int or round_number not in {1, 2}:
            raise ValueError(f"Invalid independent review round: {label}")
        proposal = load(directory / f"proposals-{round_number}.json")[label]
        candidate = {"proposal": proposal, "baseline_sha256": baseline, "after_sha256": record["after_sha256"]}
        if (record["candidate_sha256"] != fingerprint(candidate)
                or set(verified).intersection(record["after_sha256"])):
            raise ValueError(f"Independent review does not match the candidate: {label}")
        verified.update(record["after_sha256"])
    if verified != expected:
        raise ValueError("Approved changes do not match the transaction")


def settle(root, directory, journal):
    with transaction_scope(root, journal, lambda: write_json(directory / "transaction.json", journal)):
        settle_transaction(root, directory, journal)


def settle_transaction(root, directory, journal):
    state_file = directory / "transaction.json"
    changes = journal["changes"]
    changed = {change["path"] for change in changes}
    baseline_only = {rel: digest for rel, digest in journal["baseline"].items() if rel not in changed}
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
        except (OSError, ValueError) as exc:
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
        plan = parse_plan(load(args.plan))
        workspace = bind_workspace(root)
        bindings = {}
        before = freeze(root, directory, plan, workspace=workspace, bindings=bindings)
        result.update(status="working", goal=plan["goal"], workspace=str(root))
        write_json(directory / "progress.json", result)
        deadline = time.monotonic() + args.timeout
        profile = dict(plan["profile"])
        profile.update({k: getattr(args, k) for k in ("model", "effort", "difficulty") if getattr(args, k, None)})
        with PeerRPC(root, codex=args.codex, worker_profile=profile, deadline=deadline, workspace=workspace) as rpc:
            updated = collaborate(rpc, plan, before, directory, deadline, result)
        result["changed_files"] = [{"path": rel, "before_sha256": sha(before[rel]), "after_sha256": sha(data)}
                                   for rel, data in updated.items()]
        result["status"] = "reviewed"
        write_json(directory / "progress.json", result)
        journal = {"phase": "reviewed", "attempted": 0, "workspace": str(root),
                   "baseline": {rel: sha(data) for rel, data in before.items()}, "bindings": bindings,
                   "workspace_identity": workspace.root,
                   "approvals": result["evidence"],
                   "review_workers": {worker["task"]: worker for worker in result["workers"]},
                   "changes": [{"path": rel, "before": encode(before[rel]), "after": encode(data),
                                "nonce": uuid4().hex} for rel, data in updated.items()]}
        write_json(journal_path, journal)
    settle(root, directory, journal)
    result.update(status="applied", verification="DSH must run the requested project checks")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--run-dir", type=Path, required=True, help="New private directory for this wave")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--plan", type=Path)
    action.add_argument("--resume", action="store_true", help="Recover a reviewed transaction using its journal")
    parser.add_argument("--codex", default="codex")
    parser.add_argument("--model")
    parser.add_argument("--effort")
    parser.add_argument("--difficulty", choices=("routine", "standard", "complex"))
    parser.add_argument("--timeout", type=int, default=900, help="Total Codex wall time in seconds")
    args = parser.parse_args(argv)
    result = {"status": "failed"}
    try:
        root = args.workspace.resolve(strict=True)
        if not root.is_dir() or args.timeout <= 0:
            raise ValueError("Expected an existing workspace and positive timeout")
        directory = args.run_dir.resolve()
        if args.resume:
            if not (directory / "transaction.json").is_file():
                raise ValueError("No reviewed transaction to recover; start a new wave")
            if load(directory / "transaction.json").get("workspace") != str(root):
                raise ValueError("Run directory is bound to a different workspace")
        else:
            directory.mkdir(mode=0o700, parents=True, exist_ok=False)
        print(f"DSH work run: {directory}", file=sys.stderr, flush=True)
        result["run_dir"] = str(directory)
        with run_lock(directory):
            try:
                run(args, root, directory, result)
            except (ValueError, OSError, KeyError, TypeError, PeerRPCError) as exc:
                result.update(status="failed", error=str(exc))
            write_json(directory / "result.json", result)
    except (ValueError, OSError) as exc:
        result.update(status="failed", error=str(exc))
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0 if result["status"] == "applied" else 1


if __name__ == "__main__":
    raise SystemExit(main())
