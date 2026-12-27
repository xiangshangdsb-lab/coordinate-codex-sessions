"""Run one DSH-planned wave of independent Codex authors and cross-reviewers."""

import argparse
import json
from pathlib import Path
import sys
import time
from uuid import uuid4

from auto import identifier, load, nonempty, run_lock, save_peer_evidence, write_json
from auto_run import decode_peer_json, diagnostic_text
import dsh_work_files as files
from dsh_work_files import as_text, decode, edited, encode, install_one, local_name, sha, snapshot
from file_transaction import settle_reviewed
from peer_files import bind_workspace
from peer_rpc import MissingPeerAnswers, PeerRPC, PeerRPCError
from review_context import BlockedAssignment, REVIEW_INSTRUCTIONS, ReviewBatch
from worker_models import PRESETS, options, reject_misplaced_profile


def obj(properties):
    return {"type": "object", "properties": properties, "required": list(properties),
            "additionalProperties": False}


TEXT = {"type": "string"}
EDIT = obj({"path": TEXT, "before": TEXT, "after": TEXT})
PROPOSAL = obj({"outcome": {"type": "string", "enum": ["edit", "satisfied", "blocked"]},
                "summary": TEXT, "edits": {"type": "array", "items": EDIT}})
REVIEW = obj({"approved": {"type": "boolean"}, "reason": TEXT})
READ_FILES_REQUEST = "read_files:"


def parse_plan(data):
    if not isinstance(data, dict):
        raise ValueError("Expected a plan JSON object")
    reject_misplaced_profile(data, "plan")
    goal = nonempty(data.get("goal"), "goal")
    tasks = data.get("tasks")
    if not isinstance(tasks, list) or not 2 <= len(tasks) <= 8:
        raise ValueError("DSH must assign 2–8 independent tasks per wave")
    seen_ids, seen_files, parsed = set(), set(), []
    for task in tasks:
        if not isinstance(task, dict):
            raise ValueError("Each task must be a JSON object")
        label = identifier(task.get("id"), "task id")
        reject_misplaced_profile(task, f"task {label}")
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
    if not isinstance(proposal, dict) or proposal.keys() != PROPOSAL["properties"].keys():
        raise ValueError("Invalid proposal fields")
    nonempty(proposal.get("summary"), "worker summary")
    edits = proposal.get("edits")
    outcome = proposal.get("outcome")
    if outcome not in {"edit", "satisfied", "blocked"} or not isinstance(edits, list):
        raise ValueError("Invalid author outcome")
    if outcome == "blocked":
        if edits:
            raise ValueError("Blocked work must return an empty edit list")
        raise BlockedAssignment(proposal["summary"])
    if len(edits) > 256 or (outcome == "satisfied" and edits):
        raise ValueError("Invalid number of edits")
    grouped = {}
    for hunk in edits:
        if (not isinstance(hunk, dict) or hunk.keys() != EDIT["properties"].keys()
                or not all(isinstance(text, str) for text in hunk.values())):
            raise ValueError("Invalid edit fields")
        if hunk["path"] not in task["files"]:
            raise ValueError("Edit outside this task's file assignment")
        grouped.setdefault(hunk["path"], []).append(hunk)
    updated = {rel: edited(before[rel], hunks) for rel, hunks in grouped.items()}
    changes = {rel: data for rel, data in updated.items() if data != before[rel]}
    if outcome == "edit" and not changes:
        raise ValueError("The proposed edits produce no changes")
    return changes


def assignment_payload(plan, task, field, **details):
    # Keep every other goal visible, even when related edits touch disjoint files.
    others = [row for row in plan["tasks"] if row["id"] != task["id"]]
    return json.dumps({"team_plan": dict(plan, tasks=others), field: task, **details},
                      ensure_ascii=False, separators=(",", ":"))


def author_prompt(plan, task, before, feedback, *, baseline=None):
    inputs = {rel: baseline[rel] if baseline is not None else sha(before[rel])
              for rel in task["files"] + task.get("read_files", [])}
    checking = task.get("role") == "check"
    details = {"baseline_sha256": inputs}
    if feedback:
        details["feedback" if checking else "review_feedback"] = feedback
    if checking:
        return (
            "Verify independently, read-only. Inspect rules and checks. Cite project evidence for a test oracle "
            "and boundary cases. Flag unverifiable constraints and missing critical input paths. Once verified, return "
            "outcome=satisfied, edits=[] even before implementation. You will cross-review a proposal.\n"
            + assignment_payload(plan, task, "assignment", **details))
    return (
        "Inspect files and tests with host tools. Experiment only in scratch. DSH applies reviewed edits. "
        'Propose ordered replacements in assigned files only. Match before exactly once or use before="" for new '
        "or empty files. Preserve user work. Never delete files. If satisfied, cite evidence. If infeasible "
        "in scope, return blocked. Flag missing critical input paths. Report only tests actually run.\n"
        + assignment_payload(plan, task, "your_assignment", **details))


def fingerprint(value):
    return sha(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8"))


def review_prompt(plan, task, candidate, *, feedback=None):
    # Only project the prompt. Approval receipts and writeback still bind every
    # frozen input, including paths owned by other tasks. Check roles may audit
    # the whole wave, so retain their complete baseline even with read_files.
    if task.get("role", "edit") == "edit":
        scope = {path.casefold() for path in (*task["files"], *task.get("read_files", ()))}
        candidate = {**candidate, "baseline_sha256": {
            path: digest for path, digest in candidate["baseline_sha256"].items()
            if path.casefold() in scope}}
    checks = ("Compare each replacement to the original. " if candidate["proposal"]["outcome"] == "edit"
              else "Require project evidence for no edits. ")
    if task.get("role") == "check":
        checks += "Assess the contract or test oracle. "
    if any(row.get("truncated") for row in candidate["other_proposals"].values()):
        checks += REVIEW_INSTRUCTIONS
    if feedback:
        candidate = {**candidate, "review_feedback": feedback[:500]}
    return (
        "Independently review the assigned proposal. Inspect source and tests with host tools. "
        "Experiment only in scratch. Check scoped hashes for drift; digests bind the full wave. "
        "Verify semantics, scope and interactions "
        "with other_proposals. " + checks +
        "For critical inputs outside candidates and read_files, return approved=false with reason exactly "
        'read_files: ["relative/path"] to freeze and recheck. Approve only if the assigned goal is met. '
        "Explain your verdict. DSH runs final tests.\n"
        + assignment_payload(plan, task, "review_assignment", **candidate))


def collect_answers(rpc, prompts, deadline, schema, directory, stage, turn_number):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ValueError("DSH development timed out before completing independent review")
    try:
        return rpc.run_turns(prompts, remaining, schema)
    except MissingPeerAnswers as error:
        return error.replies
    except PeerRPCError as error:
        save_peer_evidence(directory, stage, turn_number, error)
        raise


def final_answer(replies, thread):
    if thread not in replies:
        raise ValueError("Missing final response. Return the requested JSON object.")
    return decode_peer_json(replies[thread])


def requested_read_files(reason):
    if not reason.startswith(READ_FILES_REQUEST):
        return []
    paths = decode_peer_json(reason[len(READ_FILES_REQUEST):])
    if not isinstance(paths, list) or not paths or not all(isinstance(path, str) for path in paths):
        raise ValueError('Expected read_files: ["relative/path"] with at least one path')
    return [local_name(path) for path in paths]


def add_review_inputs(plan, requests, before, directory, workspace, bindings):
    if workspace is None or bindings is None:
        raise ValueError("Cannot freeze new review dependencies without a bound workspace")
    expanded = []
    for task in plan["tasks"]:
        additions = requests.get(task["id"])
        if additions is None:
            expanded.append(task)
            continue
        read_files = task.get("read_files", [])
        recorded = {local_name(path).casefold() for path in read_files}
        additions = [path for path in additions if path.casefold() not in recorded]
        if not additions:
            raise ValueError(f"Review requested dependencies already in read_files: {task['id']}")
        expanded.append({**task, "read_files": [*read_files, *additions]})
    plan = parse_plan({**plan, "tasks": expanded})
    new_paths = sorted({path for task in plan["tasks"] for path in task.get("read_files", [])} - before.keys())
    additional_bindings = {}
    extra = freeze(workspace.path, directory, {"tasks": [{"files": [], "read_files": new_paths}]},
                   workspace=workspace, bindings=additional_bindings)
    for path, data in extra.items():
        if data is None:
            raise ValueError(f"New review dependency is missing: {path}")
    before.update(extra)
    bindings.update(additional_bindings)
    return plan


def combination_hash(proposals, baseline, after, read_files):
    return fingerprint({"proposals": proposals, "baseline_sha256": baseline,
                        "after_sha256": after, "read_files": read_files})


def collaborate(rpc, plan, before, directory, deadline, result, *, workspace=None, bindings=None, baseline=None):
    # Only reuse hashes of this wave's immutable input bytes. Transaction
    # validation still reads and checks the actual workspace at writeback.
    if baseline is None:
        baseline = {rel: sha(data) for rel, data in before.items()}
    rpc.review_enabled = True
    tasks = plan["tasks"]
    ids = [task["id"] for task in tasks]
    roots = {}
    result["workers"] = []
    for task in tasks:
        thread = rpc.start_root(profile=task["profile"]) if "profile" in task else rpc.start_root()
        if thread in roots.values():
            raise ValueError("Codex returned duplicate worker roots")
        roots[task["id"]] = thread
        worker = {"task": task["id"], "thread_id": thread, "role": task.get("role", "edit")}
        if thread in getattr(rpc, "profiles", {}):
            worker["profile"] = rpc.profiles[thread]
        result["workers"].append(worker)
        write_json(directory / "progress.json", result)
    for i, worker in enumerate(result["workers"]):
        worker["reviewer_thread_id"] = roots[ids[(i + 1) % len(ids)]]
    write_json(directory / "progress.json", result)
    reviewers = {row["task"]: row["reviewer_thread_id"] for row in result["workers"]}
    author_round, review_round = 0, 0
    attempts = dict.fromkeys(ids, 0)
    proposals, changes, feedback = {}, {}, {}
    pending = ids
    attempted_combinations = set()
    while True:
        if time.monotonic() >= deadline:
            raise ValueError("DSH development timed out before completing independent review")
        tasks = {task["id"]: task for task in plan["tasks"]}
        if pending:
            exhausted = [label for label in pending if attempts[label] >= 2]
            if exhausted:
                raise ValueError("Unresolved assignments: " + json.dumps(
                    {label: feedback[label] for label in exhausted}, ensure_ascii=False))
            author_round += 1
            prompts = {roots[label]: author_prompt(plan, tasks[label], before, feedback.get(label, ""),
                                                   baseline=baseline) for label in pending}
            replies = collect_answers(rpc, prompts, deadline, PROPOSAL, directory, "authors", author_round)
            retry = []
            blockers = {}
            for label in pending:
                attempts[label] += 1
                try:
                    answer = final_answer(replies, roots[label])
                    changes[label] = draft(tasks[label], answer, before)
                    proposals[label] = answer
                except BlockedAssignment as error:
                    blockers[label] = str(error)
                except (ValueError, KeyError, TypeError) as error:
                    feedback[label] = str(error)
                    retry.append(label)
            write_json(directory / f"authors-{author_round}.json", proposals)
            if blockers:
                raise ValueError("Blocked assignments: " + json.dumps(blockers, ensure_ascii=False))
            pending = retry
            if pending:
                continue

        after_by_task = {label: {rel: sha(data) for rel, data in edits.items()}
                         for label, edits in changes.items()}
        after = {rel: digest for edits in after_by_task.values() for rel, digest in edits.items()}
        read_files = {label: task.get("read_files", []) for label, task in tasks.items()}
        combination = combination_hash(proposals, baseline, after, read_files)
        if combination in attempted_combinations:
            raise ValueError("Revised assignments did not change the independently rejected candidate combination: "
                             + json.dumps(feedback, ensure_ascii=False))
        attempted_combinations.add(combination)
        result["review_read_files"] = read_files
        result["evidence"] = {}
        batch = ReviewBatch(proposals, tasks=plan["tasks"])
        candidates = {}
        for label, answer in proposals.items():
            own = {"proposal": answer, "baseline_sha256": baseline, "after_sha256": after_by_task[label]}
            candidates[label] = {**own, "candidate_sha256": fingerprint(own),
                                 "combination_sha256": combination,
                                 "other_proposals": batch.neighbors(label, read_files[label])}

        baseline_digest = fingerprint(baseline)
        remaining = ids
        evidence, requests, rejected = {}, {}, []
        for retry_index in range(2):
            review_round += 1
            write_json(directory / f"proposals-{review_round}.json", proposals)
            prompts = {reviewers[label]: review_prompt(
                plan, tasks[label], candidates[label], feedback=feedback[label] if retry_index else None
            ) for label in remaining}
            with batch.expose(rpc):
                verdicts = collect_answers(rpc, prompts, deadline, REVIEW, directory, "reviews", review_round)
            missing = []
            for label in remaining:
                try:
                    verdict = final_answer(verdicts, reviewers[label])
                    if (not isinstance(verdict, dict) or verdict.keys() != REVIEW["properties"].keys()
                            or type(verdict["approved"]) is not bool):
                        raise ValueError("Invalid review decision")
                    reason = nonempty(verdict.get("reason"), "review reason")
                    paths = requested_read_files(reason)
                except (ValueError, KeyError, TypeError) as error:
                    feedback[label] = f"Invalid independent review: {error}"
                    missing.append(label)
                    continue
                if paths:
                    requests[label] = paths
                elif not verdict["approved"]:
                    feedback[label] = reason
                    rejected.append(label)
                candidate, answer = candidates[label], proposals[label]
                evidence[label] = {"summary": answer["summary"], "outcome": answer["outcome"],
                                   "review": reason, "round": review_round,
                                   "approved": verdict["approved"] and not paths,
                                   "author_thread_id": roots[label], "reviewer_thread_id": reviewers[label],
                                   "candidate_sha256": candidate["candidate_sha256"], "after_sha256": after_by_task[label],
                                   "baseline_sha256": baseline_digest, "combination_sha256": combination}
            result["evidence"] = evidence
            write_json(directory / f"reviews-{review_round}.json", evidence)
            remaining = missing
            if requests or rejected or not remaining:
                break
        if requests or rejected:
            if requests:
                plan = add_review_inputs(plan, requests, before, directory, workspace, bindings)
                baseline.update((rel, sha(data)) for rel, data in before.items() if rel not in baseline)
            pending = rejected
            continue
        if remaining:
            raise ValueError("Missing independent approval: " + json.dumps(
                {label: feedback[label] for label in remaining}, ensure_ascii=False))
        return {rel: data for edits in changes.values() for rel, data in edits.items()}


def check_approvals(directory, journal):
    if "approvals" not in journal:
        if "review_read_files" in journal or "review_workers" in journal or "review_receipts" in journal:
            raise ValueError("The reviewed transaction is missing its independent approvals")
        return  # Older V2 journals retain the original recorded baseline checks.
    baseline = journal["baseline"]
    people = journal["review_workers"]
    if (not 2 <= len(people) <= 8 or set(journal["approvals"]) != set(people)
            or len({row["thread_id"] for row in people.values()}) != len(people)):
        raise ValueError("The transaction does not contain the complete independent review set")
    expected = {change["path"]: sha(decode(change["after"])) for change in journal["changes"]}
    read_files = journal.get("review_read_files")
    composition_recorded = any("combination_sha256" in record for record in journal["approvals"].values())
    if read_files is not None:
        if not isinstance(read_files, dict) or set(read_files) != set(people) or any(
            not isinstance(paths, list) or not set(paths).issubset(baseline) for paths in read_files.values()
        ):
            raise ValueError("Independent review dependencies do not match the baseline")
    elif composition_recorded or journal["phase"] != "committed":
        raise ValueError("The transaction needs independent approval of the complete candidate combination")
    baseline_digest = fingerprint(baseline)
    proposal_batches = {}
    combinations = {}
    receipts = {}
    verified = {}
    for label, record in journal["approvals"].items():
        author = people[label]["thread_id"]
        reviewer = people[label]["reviewer_thread_id"]
        if (author != record["author_thread_id"] or reviewer != record["reviewer_thread_id"]
                or reviewer == author or reviewer not in {person["thread_id"] for person in people.values()}):
            raise ValueError(f"Independent review identity is missing: {label}")
        if record["approved"] is not True or record["baseline_sha256"] != baseline_digest:
            raise ValueError(f"Independent review does not match the baseline: {label}")
        round_number = record["round"]
        if type(round_number) is not int or round_number < 1 or (read_files is None and round_number > 2):
            raise ValueError(f"Invalid independent review round: {label}")
        if round_number not in proposal_batches:
            proposal_batches[round_number] = load(directory / f"proposals-{round_number}.json")
        proposals = proposal_batches[round_number]
        if read_files is not None:
            if round_number not in combinations:
                combinations[round_number] = combination_hash(proposals, baseline, expected, read_files)
                # New journals always require the original independent verdict.
                # Older releases may have kept only the approvals in the journal.
                path = directory / f"reviews-{round_number}.json"
                if journal.get("review_receipts") or path.exists():
                    receipts[round_number] = load(path)
            if round_number in receipts and (not isinstance(receipts[round_number], dict)
                                              or receipts[round_number].get(label) != record):
                raise ValueError(f"Independent review receipt does not match the transaction: {label}")
            if set(proposals) != set(people) or record.get("combination_sha256") != combinations[round_number]:
                raise ValueError(f"Independent review does not match the complete candidate combination: {label}")
        candidate = {"proposal": proposals[label], "baseline_sha256": baseline, "after_sha256": record["after_sha256"]}
        if (record["candidate_sha256"] != fingerprint(candidate)
                or set(verified).intersection(record["after_sha256"])):
            raise ValueError(f"Independent review does not match the candidate: {label}")
        verified.update(record["after_sha256"])
    if verified != expected:
        raise ValueError("Approved changes do not match the transaction")


def settle(root, directory, journal):
    settle_reviewed(root, directory, journal, files=files, install=install_one,
                    check_approvals=check_approvals, write_json=write_json)


def run(args, root, directory, result, *, interaction_dir=None, host_mode=None):
    journal_path = directory / "transaction.json"
    if args.resume:
        journal = load(journal_path)
        if str(root) != journal["workspace"]:
            raise ValueError("Run directory is bound to a different workspace")
        result.update(load(directory / "progress.json"))
    else:
        plan = parse_plan(load(args.plan))
        overrides = {k: getattr(args, k) for k in ("model", "effort", "difficulty")
                     if getattr(args, k, None) is not None}
        profile = options({**plan["profile"], **overrides})
        workspace = bind_workspace(root)
        bindings = {}
        before = freeze(root, directory, plan, workspace=workspace, bindings=bindings)
        baseline = {rel: sha(data) for rel, data in before.items()}
        result.update(status="working", goal=plan["goal"], workspace=str(root))
        write_json(directory / "progress.json", result)
        deadline = time.monotonic() + args.timeout
        with PeerRPC(root, codex=args.codex, worker_profile=profile, run_directory=directory,
                     deadline=deadline, workspace=workspace,
                     team_members=True, team_presets=PRESETS, inherit_permissions=True, host_mode=host_mode,
                     interaction_dir=interaction_dir or directory / "interactions", register_v1_roots=False) as rpc:
            updated = collaborate(rpc, plan, before, directory, deadline, result, workspace=workspace,
                                  bindings=bindings, baseline=baseline)
            permissions = getattr(rpc, "permissions", {})
            for worker in result["workers"]:
                if worker["thread_id"] in permissions:
                    worker["host_permissions"] = permissions[worker["thread_id"]]
            # Preserve the approved wave before closing Codex can interrupt recovery.
            result["changed_files"] = [{"path": rel, "before_sha256": baseline[rel], "after_sha256": sha(data)}
                                       for rel, data in updated.items()]
            result["status"] = "reviewed"
            write_json(directory / "progress.json", result)
            journal = {"phase": "reviewed", "attempted": 0, "workspace": str(root),
                       "baseline": baseline, "bindings": bindings,
                       "workspace_identity": workspace.root,
                       "approvals": result["evidence"], "review_receipts": True,
                       "review_read_files": result["review_read_files"],
                       "review_workers": {worker["task"]: worker for worker in result["workers"]},
                       "changes": [{"path": rel, "before": encode(before[rel]), "after": encode(data),
                                    "nonce": uuid4().hex} for rel, data in updated.items()]}
            write_json(journal_path, journal)
    settle(root, directory, journal)
    result.update(status="applied", verification="DSH must run the requested project checks")


def main(argv=None, *, interaction_dir=None, host_mode=None):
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
                run(args, root, directory, result, interaction_dir=interaction_dir, host_mode=host_mode)
            except (ValueError, OSError, KeyError, TypeError, PeerRPCError) as exc:
                result.update(status="failed", error=diagnostic_text(exc))
            write_json(directory / "result.json", result)
        if (args.resume and result["status"] == "applied" and directory.name == "work"
                and (directory.parent / "receipt.json").is_file()):
            # Release the child lock before acquiring parent then child in bridge order.
            from dsh_bridge import status
            parent = status(root, directory.parent)
            if parent["status"] != "applied":
                result["bridge_status"] = parent["status"]
                result["bridge_error"] = parent.get("error", "Recheck the parent receipt when its owner exits")
    except (ValueError, OSError, KeyError, TypeError) as exc:
        result.update(status="failed", error=str(exc))
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0 if result["status"] == "applied" else 1


if __name__ == "__main__":
    raise SystemExit(main())
