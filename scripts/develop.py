"""Dispatch a development plan to independent Codex roots and install cross-reviewed edits."""

import argparse
from collections import Counter, defaultdict
from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import sys
import time
from uuid import uuid4

import auto
from auto import decode_input_json, identifier, load, nonempty, run_lock, save_peer_evidence
from auto_run import decode_peer_json, diagnostic_text
import develop_files as files
import develop_review as scoped
from develop_checkpoint import Checkpoint, dispatch_status, load_context, pack_prompts
from develop_files import as_text, decode, edited, encode, install_one, local_name, sha, snapshot
from file_transaction import settle_reviewed
from peer_files import bind_workspace, windows_reserved
from peer_interaction import pending_requests
import host_probe
from peer_rpc import MissingPeerAnswers, PeerRPCError
from develop_roots import DevelopmentRPC as PeerRPC, workload_size
from review_context import BlockedAssignment, REVIEW_INSTRUCTIONS, ReviewBatch
from worker_models import V1_PRESETS, options, reject_misplaced_profile


def write_json(path, data, *, ensure_ascii=False):
    # Frequent private snapshots retain the atomic writer and all durability points.
    if path.name in ("transaction.json", "progress.json"):
        auto.write_text(path, json.dumps(data, ensure_ascii=ensure_ascii, separators=(",", ":")) + "\n")
    else:
        auto.write_json(path, data, ensure_ascii=ensure_ascii)


def obj(properties):
    return {"type": "object", "properties": properties, "required": list(properties),
            "additionalProperties": False}


TEXT = {"type": "string"}
EDIT = obj({"path": TEXT, "before": TEXT, "after": TEXT})
PROPOSAL = obj({"outcome": {"type": "string", "enum": ["edit", "satisfied", "blocked"]},
                "summary": TEXT, "edits": {"type": "array", "items": EDIT}})
REVIEW = obj({"approved": {"type": "boolean"}, "reason": TEXT})
CHECK = obj({"id": TEXT, "status": {"type": "string", "enum": ["PASS", "KEEP", "FAIL"]}, "evidence": TEXT})
SCOPED_REVIEW = obj({**REVIEW["properties"], "bounded": {"type": "boolean"},
                     "checks": {"type": "array", "items": CHECK}})


def plan_text(value, label, exact):
    trimmed = nonempty(value, label)
    return value if exact else trimmed


def outcomes(record, scope, exact=False):
    result = {}
    for key in ("deliverables", "acceptance"):
        if key in record:
            items = record[key]
            if not isinstance(items, list) or not items:
                raise ValueError(f"{scope}.{key} must be a non-empty list")
            result[key] = [plan_text(item, f"{scope}.{key}", exact) for item in items]
    return result


def has_graph(tasks):
    return any(isinstance(task, dict) and "depends_on" in task for task in tasks)


def ready_tasks(tasks, complete):
    return [t["id"] for t in tasks if t["id"] not in complete
            and all(parent in complete for parent in t.get("depends_on", ()))]


class PlanIssue(ValueError):
    """Public category for a validation failure whose message can contain private paths."""

    def __init__(self, code, message, **public_ids):
        super().__init__(message)
        self.code = code
        self.public_ids = public_ids


def reviewer_tasks(ids):
    return dict(zip(ids, ids[1:] + ids[:1]))


def author_batches(tasks):
    # Kahn levels, emitted in plan order even when parents occur later.
    children = defaultdict(list)
    remaining, level = {}, {}
    for t in tasks:
        key = t["id"]
        parents = t.get("depends_on", ())
        remaining[key] = len(parents)
        for parent in parents:
            children[parent].append(key)
    ready = [k for k in remaining if not remaining[k]]
    depth = 0
    while ready:
        following = []
        for key in ready:
            level[key] = depth
            for child in children[key]:
                remaining[child] -= 1
                if not remaining[child]:
                    following.append(child)
        ready = following
        depth += 1
    if len(level) != len(tasks):
        raise PlanIssue("cycle", "Cyclic depends_on graph")
    batches = [[] for _ in range(depth)]
    for task in tasks:
        key = task["id"]
        batches[level[key]].append(key)
    return batches


def validate_graph(tasks):
    owners = {rel: t["id"] for t in tasks for rel in t["files"]}
    names = {t["id"] for t in tasks}
    paths = {}
    for task in tasks:
        label = task["id"]
        parents = task.get("depends_on", [])
        if (not isinstance(parents, list) or len(parents) >= len(tasks)
                or any(not isinstance(k, str) or k not in names or k == label for k in parents)
                or len(set(parents)) != len(parents)):
            raise PlanIssue("invalid_dependency", f"{label}.depends_on must list distinct other task IDs")
        for rel in (*task["files"], *task.get("read_files", ())):
            key = rel.casefold()
            if paths.setdefault(key, rel) != rel:
                raise ValueError(f"Conflicting path spelling: {rel}")
            writer = owners.get(rel)
            if writer and writer != label and writer not in parents:
                raise PlanIssue("missing_dependency",
                                f"{label} must include {writer} in depends_on to read {rel}",
                                task=label, writer=writer)
    for path in paths:
        parts = path.split("/")
        if any("/".join(parts[:i]) in paths for i in range(1, len(parts))):
            raise ValueError(f"Overlapping file and directory: {paths[path]}")
    author_batches(tasks)


def parse_plan(data, *, restoring=False):
    if not isinstance(data, dict):
        raise ValueError("Expected a plan JSON object")
    reject_misplaced_profile(data, "plan")
    tasks = data.get("tasks")
    if not isinstance(tasks, list) or len(tasks) < 2:
        raise ValueError("Assign at least two tasks per wave")
    graph = has_graph(tasks)
    goal = plan_text(data.get("goal"), "goal", graph)
    seen_ids, seen_files, directories, parsed = set(), set(), set(), []
    for task in tasks:
        if not isinstance(task, dict):
            raise ValueError("Each task must be a JSON object")
        if (not restoring and isinstance(task.get("parts"), list)
                and any(isinstance(part, dict) and "files" in part and "id" in part for part in task["parts"])):
            raise PlanIssue("frozen_parts", "Use --resume for grouped parts or supply the original draft")
        label = identifier(task.get("id"), "task id")
        if os.name == "nt" and windows_reserved(label):
            raise PlanIssue("reserved_task_id", "Task ID cannot name a Windows scratch directory")
        reject_misplaced_profile(task, f"task {label}")
        if label.casefold() in seen_ids:
            raise ValueError(f"Duplicate task: {label}")
        seen_ids.add(label.casefold())
        purpose = plan_text(task.get("goal"), "task goal", graph)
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
            parents = {key[:i] for i, ch in enumerate(key) if ch == "/"}
            if key in seen_files or key in directories or not seen_files.isdisjoint(parents):
                raise PlanIssue("overlapping_writes", f"Overlapping file assignment: {rel}")
            seen_files.add(key)
            directories.update(parents)
        row = {"id": label, "goal": purpose, "files": files}
        if "depends_on" in task:
            row["depends_on"] = task["depends_on"]
        if "read_files" in task:
            read_files = task["read_files"]
            if not isinstance(read_files, list) or len(read_files) > 32:
                raise ValueError(f"{label} must declare up to 32 read dependencies")
            for rel in read_files:
                local_name(rel)
            row["read_files"] = list(dict.fromkeys(read_files))
        if "title" in task:
            row["title"] = plan_text(task["title"], "task title", graph)
        if role == "check":
            row["role"] = role
        if "profile" in task:
            row["profile"] = options(task["profile"], presets=V1_PRESETS)
        row.update(outcomes(task, label, graph))
        parsed.append(row)
    if graph:
        validate_graph(parsed)
    policy = {}
    if "review_scope" in data:
        if data.keys() - {"goal", "tasks", "acceptance", "deliverables", "profile", "review_scope"}:
            raise ValueError("Unknown scoped plan field")
        extra = {"parts"} if restoring else {"work_units", "keep_separate", "risk"}
        if any(t.keys() - row.keys() - extra - {"role"} for t, row in zip(tasks, parsed)):
            raise ValueError("Unknown scoped task field")
        policy["review_scope"] = scoped.parse_scope(data["review_scope"], parsed, restoring=restoring)
    if not seen_files:
        raise ValueError("An edit wave needs an implementation owner; use research for a read-only goal")
    return {"goal": goal, "tasks": parsed, "profile": options(data.get("profile", {}), presets=V1_PRESETS),
            **outcomes(data, "plan", graph), **policy}


def pair_key(task, producers):
    """Match only interchangeable setup, never infer equivalence from similar prose."""
    if (task["id"] in producers or task.get("role") == "check" or len(task["files"]) != 1
            or not task.get("read_files") or not task.get("acceptance")):
        return None
    return (task["goal"], task.get("profile"), task["files"][0].rpartition("/")[0],
            task["read_files"], task["depends_on"])


PART_FIELDS = ("id", "files", "title", "deliverables", "acceptance")


def paired_task(left, right):
    common = {k: v for k, v in left.items() if k not in PART_FIELDS}
    parts = [{k: row[k] for k in PART_FIELDS if k in row} for row in (left, right)]
    return dict(common, id=left["id"], files=left["files"] + right["files"], parts=parts)


def draft_units(raw):
    if not any("work_units" in t for t in raw["tasks"]):
        return {}
    units = {}
    for task in raw["tasks"]:
        value = task.get("work_units")
        if type(value) is not int or not 1 <= value <= 10000:
            raise PlanIssue("invalid_work_units", "Supply 1–10000 work units on every task or omit throughout")
        units[task["id"]] = value
    return units


def pair_candidates(batch, keys, units):
    if len(batch) <= 2:
        return
    if units:
        # Every author batch is a barrier. Pair the heaviest compatible job
        # with the lightest one that fits under the original barrier.
        limit = max(units[k] for k in batch)
        ranked = sorted((k for k in batch if keys.get(k) is not None), key=units.get, reverse=True)
        while ranked:
            large = ranked.pop(0)
            small = next((k for k in reversed(ranked) if keys[k] == keys[large]), None)
            if small is not None and units[large] + units[small] <= limit:
                ranked.remove(small)
                yield tuple(sorted((large, small), key=batch.index))
        return
    pending = []
    for key in batch:
        if keys.get(key) is None:
            continue
        left = next((k for k in pending if keys[k] == keys[key]), None)
        if left is None:
            pending.append(key)
        else:
            pending.remove(left)
            yield left, key


def plan_draft(raw, plan=None):
    """Pair terminal edits in source order before assigning any real owners."""
    if plan is None:
        plan = parse_plan(raw)
    tasks = plan["tasks"]
    if raw.keys() - plan.keys():
        raise PlanIssue("unknown_fields", "Unexpected planning fields")
    producers = {p for t in tasks for p in t.get("depends_on", ())}
    producers.update(k for j in plan.get("review_scope", {}).get("joints", []) for k in j["members"])
    units = draft_units(raw)
    keys = {}
    for src, task in zip(raw["tasks"], tasks):
        if "depends_on" not in task:
            raise PlanIssue("explicit_graph_required", "Declare depends_on on every draft task")
        if src.keys() - task.keys() - {"role", "keep_separate", "risk", "work_units"}:
            raise PlanIssue("unknown_fields", "Unexpected draft task fields", task=task["id"])
        separate = src.get("keep_separate", False)
        if not isinstance(separate, bool):
            raise PlanIssue("invalid_keep_separate", "keep_separate must be boolean", task=task["id"])
        risk = src.get("risk", "normal")
        if risk not in ("normal", "high"):
            raise PlanIssue("invalid_risk", "risk must be normal or high", task=task["id"])
        if not separate and risk != "high":
            keys[task["id"]] = pair_key(task, producers)

    # Preserve simultaneous alternatives and the existing five-root review index.
    slots = len(tasks) - (5 if len(tasks) >= 5 else 2)
    owners = {t["id"]: t for t in tasks}
    candidates = [pair for batch in author_batches(tasks) for pair in pair_candidates(batch, keys, units)]
    if not candidates or not slots:
        return plan
    if len(candidates) > slots:
        # Rank only contested slots. UTF-8 goal bytes are not a token estimate.
        candidates.sort(key=lambda pair: len(owners[pair[0]]["goal"].encode("utf-8")), reverse=True)
    for left, right in candidates[:slots]:
        owners[left] = paired_task(owners[left], owners.pop(right))
    grouped = list(owners.values())
    validate_graph(grouped)
    return dict(plan, tasks=grouped)


def restore_plan(stored):
    """Validate frozen pairs and the original graph without making new planning decisions."""
    plan = parse_plan(stored, restoring=True)
    tasks = plan["tasks"]
    producers = {p for t in tasks for p in t.get("depends_on", ())}
    producers.update(k for j in plan.get("review_scope", {}).get("joints", []) for k in j["members"])
    expanded = []
    for row, task in zip(stored["tasks"], tasks):
        if "parts" not in row:
            expanded.append(task)
            continue
        parts = row["parts"]
        if (not isinstance(parts, list) or len(parts) != 2 or "depends_on" not in task
                or any(not isinstance(p, dict) or p.keys() - set(PART_FIELDS)
                       or not {"id", "files", "acceptance"} <= p.keys() for p in parts)):
            raise ValueError("Invalid frozen task parts")
        common = {k: v for k, v in task.items() if k not in PART_FIELDS}
        expanded.extend(dict(common, **part) for part in parts)
        task["parts"] = parts
    if len(expanded) != len(tasks):
        checked = parse_plan(dict(plan, tasks=expanded))["tasks"]
        by_id = {t["id"]: t for t in checked}
        for index, task in enumerate(tasks):
            if "parts" in task:
                left, right = [by_id[p["id"]] for p in task["parts"]]
                key = pair_key(left, producers)
                pair = paired_task(left, right)
                if key is None or key != pair_key(right, producers) or pair != task:
                    raise ValueError("Invalid frozen pair contract")
                # Prompt signatures bind insertion order as well as values.
                tasks[index] = pair
    return plan


def planning_report(plan, raw=None):
    tasks = plan["tasks"]
    ids = [task["id"] for task in tasks]
    groups = {t["id"]: [p["id"] for p in t["parts"]] for t in tasks if "parts" in t}
    batches = author_batches(tasks)
    report = dict(groups=groups, author_batches=batches, reviewers=reviewer_tasks(ids),
                  roots=len(tasks), turns=2 * len(tasks), prompt_version=wave_version(plan))
    units = draft_units(raw) if raw is not None else {}
    if units:
        def cost(key):
            return sum(units[k] for k in groups.get(key, [key]))
        report["work_units"] = dict(original=sum(max(units[k] for k in b) for b in author_batches(raw["tasks"])),
                                    planned=sum(max(cost(k) for k in b) for b in batches))
    return report


def part_evidence(task, text):
    lines = text.strip().splitlines()
    evidence = {}
    for part, line in zip(task["parts"], lines):
        key = part["id"]
        prefix = f"[{key}] "
        if line.startswith(prefix) and line[len(prefix):].strip():
            evidence[key] = line[len(prefix):].strip()
    if len(lines) != len(task["parts"]) or len(evidence) != len(lines):
        raise ValueError("Missing per-part evidence. Use one '[id] evidence' line per part in order.")
    return evidence


def explicit_failure(task, reason):
    if not isinstance(reason, str):
        return False
    labels = {"[" + p["id"] + "]" for p in task["parts"]}
    for line in reason.splitlines():
        words = line.split(None, 2)
        if len(words) >= 2 and words[0] in labels and words[1].rstrip(":").upper() == "FAIL":
            return True
    return False


def part_verdicts(task, reason):
    statuses = {}
    for key, line in part_evidence(task, reason).items():
        status, _, proof = line.partition(" ")
        if status not in ("PASS", "KEEP", "FAIL") or not proof.strip():
            raise ValueError("Expected PASS, KEEP or FAIL with evidence for each part")
        statuses[key] = status
    return statuses


def local_repair(task, proposal, review, changes, parents):
    """Derive only from verified replies, never from a mutable progress file."""
    try:
        verdicts = part_verdicts(task, review["review"])
    except ValueError:
        return None
    if set(verdicts.values()) != {"KEEP", "FAIL"}:
        return None
    kept = next(p for p in task["parts"] if verdicts[p["id"]] == "KEEP")
    retry = next(p for p in task["parts"] if verdicts[p["id"]] == "FAIL")
    # Bind the narrowed attempt to the exact inputs, including evidence-only changes.
    source = [proposal, review, parents]
    binding = sha(json.dumps(source, sort_keys=True, separators=(",", ":")).encode())
    receipt = dict(id=kept["id"], round=review["round"], source_sha256=binding,
                   candidate_sha256=review["candidate_sha256"],
                   review=part_evidence(task, review["review"])[kept["id"]])
    return dict(task=dict(task, files=retry["files"], parts=[retry], retained_sha256=binding),
                receipt=receipt, changed=kept["files"][0] in changes,
                edits=[edit for edit in proposal["edits"] if edit["path"] in kept["files"]],
                line=proposal["summary"].strip().splitlines()[task["parts"].index(kept)])


def finish_repair(task, repair, answer, before):
    # Validate even when the retained edits alone would produce a valid result.
    changed = draft(repair["task"], answer, before)
    kept = repair["receipt"]["id"]
    lines, edits = [], []
    for part in task["parts"]:
        retain = part["id"] == kept
        lines.append(repair["line"] if retain else answer["summary"].strip())
        edits.extend(repair["edits"] if retain else answer["edits"])
    dirty = bool(changed or repair["changed"])
    return dict(outcome="edit" if dirty else "satisfied",
                edits=edits if dirty else [], summary="\n".join(lines))


def verify_repair_inputs(context, by_id, pending):
    """Recheck the pair and its transitive input closure before narrowing the writer."""
    if not pending:
        return
    workspace = bind_workspace(context["workspace"])
    paths, seen = set(), set()
    while pending:
        key = pending.pop()
        if key in seen:
            continue
        seen.add(key)
        task = by_id[key]
        pending.extend(task.get("depends_on", ()))
        paths.update(task["files"])
        paths.update(task.get("read_files", ()))
    for rel in sorted(paths):
        data, binding = snapshot(workspace, rel)
        if context["bindings"][rel] != binding or context["baseline"][rel] != sha(data):
            raise ValueError("Input changed before local repair. Check the original workspace.")
        del data


def scan_inputs(workspace, directory, plan, visit):
    """Inspect each path once, even if a reader precedes its writer."""
    seen = set()
    writable = {rel for task in plan["tasks"] for rel in task["files"]}
    for task in plan["tasks"]:
        for rel in (*task["files"], *task.get("read_files", ())):
            if rel in seen:
                continue
            seen.add(rel)
            path = workspace.path / rel
            if directory is not None and (path == directory or directory in path.parents):
                raise ValueError("The run directory cannot be a source of edits")
            data, binding = snapshot(workspace, rel)
            if rel in writable:
                as_text(data)
            visit(rel, data, binding, rel in writable)
            del data


def freeze(root, directory, plan, *, workspace=None, bindings=None, baseline=None, keep_reads=False):
    before = {}

    def capture(rel, data, binding, writable):
        if bindings is not None:
            bindings[rel] = binding
        if baseline is not None:
            baseline[rel] = sha(data)
        # Legacy callers and v1–3 prompts hash read_files from the originals.
        if writable or keep_reads or baseline is None:
            before[rel] = data

    scan_inputs(workspace if workspace is not None else bind_workspace(root), directory, plan, capture)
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
        if edits:
            raise ValueError("Blocked work must return an empty edit list")
        raise BlockedAssignment(proposal["summary"])
    if "parts" in task:
        part_evidence(task, proposal["summary"])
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


PROMPT_VERSION = 6
GRAPH_VERSION = 7
PART_VERSION = 8
SCOPE_VERSION = 9
CATALOG_VERSION = 10
MAX_AUTHOR_ATTEMPTS = 2


def wave_version(plan):
    return CATALOG_VERSION if len(plan["tasks"]) >= 9 else template_version(plan)


def template_version(plan):
    if "review_scope" in plan:
        return SCOPE_VERSION
    if has_graph(plan["tasks"]):
        return PART_VERSION if any("parts" in t for t in plan["tasks"]) else GRAPH_VERSION
    # Small waves keep their established wire format and rollback support.
    return PROMPT_VERSION if len(plan["tasks"]) >= 5 else 5


def prompt_version(context):
    # Unmarked dispatches signed the original full-plan prompts.
    if "prompt_version" not in context:
        return 1
    version = context["prompt_version"]
    supported = (2, 3, 4, 5, PROMPT_VERSION, GRAPH_VERSION, PART_VERSION, SCOPE_VERSION, CATALOG_VERSION)
    if type(version) is not int or version not in supported:
        raise ValueError("Unsupported dispatch prompt_version")
    return version


def check_graph_version(plan, version):
    if version == CATALOG_VERSION:
        if len(plan["tasks"]) < 9:
            raise ValueError("Catalog prompt_version requires a wide wave")
        return
    if len(plan["tasks"]) > 10:
        raise ValueError("Legacy prompt_version cannot represent this wave")
    if (version == SCOPE_VERSION) != ("review_scope" in plan):
        raise ValueError("Review scope does not match dispatch version")
    if version == PART_VERSION and not any("parts" in t for t in plan["tasks"]):
        raise ValueError("Grouped prompt_version requires task parts")
    if has_graph(plan["tasks"]) != (version >= GRAPH_VERSION):
        raise ValueError("Dispatch prompt_version does not match dependency graph")


def linked(task, other):
    # In a validated graph each cross-task read of a writable file is a direct edge.
    return (task["id"] in other.get("depends_on", ()) or other["id"] in task.get("depends_on", ()))


def index_row(task):
    return {k: task[k] for k in ("id", "title", "role", "files", "read_files", "depends_on") if k in task}


def brief(plan, task, *, review=False, compact=False, graph=False):
    def paths(row):
        return {p.casefold() for p in (*row["files"], *row.get("read_files", ()))}

    own = paths(task)
    rows = []
    for other in plan["tasks"]:
        if other["id"] == task["id"]:
            continue
        if review or (linked(task, other) if graph else own & paths(other)):
            rows.append(other)
        else:
            rows.append(index_row(other))
    team = dict(plan, tasks=rows)
    if compact and not team.get("profile"):
        team.pop("profile", None)
    return team


def author_prompt(plan, task, before, feedback, scratch, *, version=PROMPT_VERSION, baseline=None,
                  upstream=None, catalog=None):
    if version < 4:
        return previous_author_prompt(plan, task, before, feedback, scratch, version=version)
    checking = task.get("role") == "check"
    graph = version >= GRAPH_VERSION
    if catalog is not None:
        plan = catalog.project(plan, task["id"])
    payload = {"team_plan": brief(plan, task, review=catalog is not None, compact=True, graph=graph)}
    if graph and set(upstream or {}) != set(task.get("depends_on", ())):
        raise ValueError("Missing or unexpected upstream proposal")
    if checking:
        payload["assignment"] = task
        instruction = ("Check project rules and tests read-only. Give the owner an evidence-based test oracle "
                       "and boundary cases. Once verified return satisfied with edits=[]. ")
    else:
        payload["your_assignment"] = task
        instruction = ("Inspect source, tests and read_files. Flag missing dependencies. Preserve user edits. "
                       "Propose ordered replacements only in assigned files. Match before exactly once "
                       "or use an empty string for new/empty files. If satisfied, cite evidence and return edits=[]. ")
    if "catalog_sha256" in plan:
        instruction += CATALOG_READ
    if "retained_sha256" in task:
        instruction += ("Repair only the listed part. The group id still identifies its owner. "
                        "Use just its files and return a single '[part-id] evidence' line in summary. "
                        "The coordinator restores the other part before full independent review. ")
    elif "parts" in task:
        instruction += ("Share setup for both parts. Apply the common goal to each part's own files and criteria. "
                        "For edit or satisfied, summary must contain exactly one '[id] evidence' line per part "
                        "in listed order. Explain any unchanged file. ")
    if not checking or graph:
        payload["baseline_sha256"] = {
            rel: baseline[rel] if baseline is not None else sha(before[rel])
            for rel in (*task["files"], *task.get("read_files", ()))}
    if graph and upstream:
        payload["upstream"] = upstream
        instruction += ("Use upstream as unapproved evidence against the frozen originals. "
                        "Apply its ordered edits only in scratch for checking, never to shared paths. "
                        "Report blocked for missing inputs or incompatible contracts. ")
    if feedback:
        payload["feedback" if checking else "review_feedback"] = feedback
    payload["scratch_directory"] = str(scratch)
    return (instruction +
            "Write only in scratch_directory, including tests. Verify team/task deliverables and acceptance, "
            "fix in scope and recheck. Return blocked for critical gaps. Summarize evidence, static vs run checks, "
            "gaps and actual assistant roles/handles. Only confirmed links.\n"
            + json.dumps(payload, ensure_ascii=False, separators=(",", ":")))


def previous_author_prompt(plan, task, before, feedback, scratch, *, version):
    if version < 3:
        return legacy_author_prompt(plan, task, before, feedback, scratch, version=version)
    payload = {"team_plan": brief(plan, task)}
    if task.get("role") == "check":
        payload.update(assignment=task, feedback=feedback)
        instructions = (
            "Inspect project rules and tests read-only. Give the owner a concrete test oracle and "
            "boundary cases with evidence. Return satisfied with edits=[] when verified. "
        )
    else:
        inputs = {rel: sha(before[rel]) for rel in (*task["files"], *task.get("read_files", ()))}
        payload.update(your_assignment=task, baseline_sha256=inputs, review_feedback=feedback)
        instructions = (
            "Inspect source, tests and read_files. Report missing dependencies. Preserve user changes. "
            "Return ordered {path,before,after} edits within your assignment. Each before must match "
            "exactly once, or be empty for new/empty files. If already satisfied, cite evidence and return edits=[]. "
        )
    payload["scratch_directory"] = str(scratch)
    return (
        instructions +
        "Write only in your scratch directory, including for tests. Verify team and task deliverables "
        "against acceptance criteria, fix errors in scope and recheck. Use blocked for critical gaps. "
        "In summary give evidence, executed vs static checks, actual assistant roles and observed handles, "
        "confirmed links only, and unresolved items.\n"
        + json.dumps(payload, ensure_ascii=False, separators=(",", ":")))


class IndexedReview(ReviewBatch):
    """One digest for the ordered JSON lines, with page boundaries per assignment."""

    def read(self, arguments):
        if not isinstance(arguments, dict) or arguments.get("sha256") != self.index_sha256:
            return super().read(arguments)
        offset = arguments.get("offset")
        if type(offset) is not int or offset not in self.pages:
            raise ValueError("Unknown review index offset")
        body, start, digest = self.pages[offset]
        end = min(start + 16000, len(body))
        return json.dumps({"sha256": self.index_sha256, "item_sha256": digest, "offset": offset,
                           "text": body[start:end], "next_offset": offset + 16000 if end < len(body) else None},
                          ensure_ascii=False)


CATALOG_READ = (
    "Other tasks: review_read(sha256=team_plan.catalog_sha256, offset=0) lists item offsets. "
    "Read relevant or uncertain items with that digest and their offset. Follow next_offset to null. "
    "Missing evidence blocks approval. "
)


class TeamCatalog(IndexedReview):
    """One immutable, stage-local directory. Only declared neighbors travel inline."""

    def __init__(self, plan, proposals=None):
        # Retain a single copy of the full record, even for paged neighbors.
        super().__init__({})
        if proposals is not None:
            self.proposals = proposals
        tasks = plan["tasks"]
        self.rows = {t["id"]: t for t in tasks}
        self.order = {k: i for i, k in enumerate(self.rows)}
        self.checks = {k for k, t in self.rows.items() if t.get("role") == "check"}
        self.edges = defaultdict(set)
        self.paths = defaultdict(set)
        self.graph = has_graph(tasks)
        for key, task in self.rows.items():
            for other in task.get("depends_on", ()):
                self.edges[key].add(other)
                self.edges[other].add(key)
            if not self.graph:
                for path in (*task["files"], *task.get("read_files", ())):
                    self.paths[path.casefold()].add(key)
        for joint in plan.get("review_scope", {}).get("joints", ()):
            for key in joint["members"]:
                self.edges[key].update(joint["members"])

        self.pages = {}
        index = hashlib.sha256()
        directory = []

        def store(offset, record):
            text = json.dumps(record, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
            body = text.encode("utf-8")
            index.update(body)
            index.update(b"\n")
            digest = sha(body)
            for start in range(0, len(text), 16000):
                self.pages[offset] = (text, start, digest)
                offset += 16000
            return offset

        # Directory pages begin at 0 mod 16000, item pages at 1 mod 16000.
        offset = 1
        for key, task in self.rows.items():
            row = dict(index_row(task), offset=offset)
            record = {"assignment": task}
            if proposals is not None:
                record["proposal"] = proposal = proposals[key]
                raw = json.dumps(proposal, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
                self.digests[key] = sha(raw.encode())
                row.update(outcome=proposal["outcome"], summary=proposal["summary"][:160])
                if len(raw) > max(512, 16000 // (len(tasks) - 1)):
                    self.previews[key] = dict(offset=offset, outcome=row["outcome"], summary=row["summary"])
            directory.append(row)
            offset = store(offset, record)
        store(0, directory)
        self.index_sha256 = index.hexdigest()

    def read(self, arguments):
        if not isinstance(arguments, dict) or arguments.get("sha256") != self.index_sha256:
            raise ValueError("Unknown task catalog")
        return super().read(arguments)

    def review_view(self, plan, task, contract):
        label = task["id"]
        view = self.project(plan, label, contract)
        required = set(self.edges[label])
        if contract:
            required.update(contract["sources"])
        inputs = {p.casefold() for p in task.get("read_files", ())}
        adjacent = {}
        for row in view["tasks"]:
            key = row["id"]
            if key == label:
                continue
            # A shared read-only manual or an audit role need not inline
            # every long edit. Never page a producer or a required source.
            if (key in self.previews and key not in required
                    and not any(p.casefold() in inputs for p in row["files"])):
                adjacent[key] = self.previews[key]
                if "catalog_sha256" not in view:
                    view = dict(view, task_count=len(self.rows), catalog_sha256=self.index_sha256)
            else:
                adjacent[key] = self.proposals[key]
        return view, adjacent

    def project(self, plan, label, contract=None):
        if label in self.checks:
            return plan
        related = self.edges[label] | self.checks
        if contract:
            related.update(contract["sources"])
        if not self.graph:
            task = self.rows[label]
            for path in (*task["files"], *task.get("read_files", ())):
                related.update(self.paths[path.casefold()])
        related.discard(label)
        if len(related) == len(self.rows) - 1:
            return plan
        rows = [self.rows[k] for k in sorted(related, key=self.order.get)]
        return dict(plan, tasks=rows, task_count=len(self.rows), catalog_sha256=self.index_sha256)


def review_batch(proposals, tasks, version):
    """Prepare a single content-addressed copy of each independent review input."""
    if version < 6 or len(tasks) < 5:
        return ReviewBatch(proposals, tasks=tasks if version >= 5 else ())
    batch = IndexedReview(proposals, tasks=tasks)
    batch.pages, batch.bundles = {}, {}
    index_hash = hashlib.sha256()
    offset = 0

    def encode(value):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")

    for task in tasks:
        key = task["id"]
        if key not in batch.scopes:
            continue
        proposal = proposals[key]
        inline = batch.previews.get(key, proposal)
        body = encode({"assignment": task, "proposal": proposal})
        index = index_row(task)
        entry = {"offset": offset, "outcome": proposal["outcome"], "summary": proposal["summary"][:160]}
        # Leave short neighbors alone. Account for the extra tool instructions below.
        saved = len(encode([task, inline])) - len(encode([index, entry]))
        if saved >= 96:
            index_hash.update(body)
            index_hash.update(b"\n")
            text, digest = body.decode("utf-8"), sha(body)
            for start in range(0, len(text), 16000):
                batch.pages[offset + start] = (text, start, digest)
            batch.bundles[key] = (index, entry, saved)
            offset += len(text) + 1
    batch.index_sha256 = index_hash.hexdigest()
    return batch


def review_for(batch, plan, task, snapshot, scratch, version, contract=None):
    label = task["id"]
    if isinstance(batch, TeamCatalog):
        plan, adjacent = batch.review_view(plan, task, contract)
        return review_prompt(plan, task, batch.proposals[label], adjacent, snapshot, scratch,
                             version=version, contract=contract)
    adjacent = batch.neighbors(label, task.get("read_files", ()))
    own = batch.scopes.get(label)
    index_sha256 = None
    if version >= GRAPH_VERSION:
        related = {t["id"] for t in plan["tasks"] if linked(task, t)}
        if contract:
            related.update(contract["sources"])
        for key in adjacent:
            if key in related:
                adjacent[key] = batch.proposals[key]
        independent = adjacent.keys() - related
    elif own:
        independent = {key for key, paths in batch.scopes.items() if own.isdisjoint(paths)}
    if own and isinstance(batch, IndexedReview):
        selected = {key: item for key, item in batch.bundles.items() if key in independent}
        if sum(item[2] for item in selected.values()) >= 384:
            plan = dict(plan, tasks=[selected[t["id"]][0] if t["id"] in selected else t for t in plan["tasks"]])
            adjacent.update({key: entry for key, (_, entry, _) in selected.items()})
            index_sha256 = batch.index_sha256
    return review_prompt(plan, task, batch.proposals[label], adjacent, snapshot, scratch,
                         version=version, index_sha256=index_sha256, contract=contract)


def review_prompt(plan, task, proposal, adjacent, snapshot, scratch, *, version=PROMPT_VERSION, index_sha256=None,
                  contract=None):
    if version < 3:
        return legacy_review_prompt(plan, task, proposal, adjacent, snapshot, scratch, version=version)
    # Only project the prompt. Approval, recovery and writeback retain the full snapshot.
    scope = {rel.casefold() for rel in (*task["files"], *task.get("read_files", ()))}
    if contract:
        scope.update(p.casefold() for t in plan["tasks"] if t["id"] in contract["sources"]
                     for p in (*t["files"], *t.get("read_files", ())))
    view = dict(snapshot)
    if scope:
        for key in ("baseline_sha256", "changed_sha256"):
            view[key] = {rel: digest for rel, digest in snapshot[key].items() if rel.casefold() in scope}
    paging = REVIEW_INSTRUCTIONS if any(row.get("truncated") for row in adjacent.values()) else ""
    if "catalog_sha256" in plan:
        paging += CATALOG_READ
        if any("offset" in row for row in adjacent.values()):
            paging += "Neighbor offsets use that same catalog digest for the full assignment and proposal. "
    if index_sha256:
        paging += ("For relevant or uncertain neighbors with offset, use review_read with sha256=index_sha256 "
                   "and that offset, then next_offset until null for the full assignment and proposal. "
                   "Reject if evidence is missing. ")
    team = brief(plan, task, review=True, compact=version >= 4)
    if version >= 4:
        specific = ("Compare edits to originals. " if proposal["outcome"] == "edit"
                    else "Require project evidence for no edits. ")
        if contract:
            specific += ("Return checks in review_contract order with evidence for EACH. id/N means the Nth "
                         "acceptance of that task or part (from 1), +name is a joint acceptance: test the "
                         "combined behavior of all members. PASS or FAIL each. KEEP only for a passed part "
                         "unaffected by sibling repair. Set bounded true only if the listed sources, declared "
                         "inputs and evidence fully bound this decision. If uncertain or relying on anything "
                         "else set false. Veto on any failure. ")
        elif "parts" in task and version == PART_VERSION:
            specific += ("Check each part separately. In reason give exactly one '[id] PASS evidence' or "
                         "'[id] FAIL reason' line per part in order. Use KEEP instead of PASS only if "
                         "the part remains valid independently of any sibling repair. Approve iff neither fails. ")
        elif "parts" in task:
            specific += ("Check each part's files and criteria separately. Approve only if both pass. "
                         "Give exactly one '[id] evidence' line per part in listed order in reason. ")
        if task.get("role") == "check":
            specific += "Verify the test oracle. "
        instruction = (
            "Independently verify team/task deliverables and acceptance against source, read_files and tests. "
            "Write only in scratch_directory. Check scope, behavior and shared contracts with neighbors. "
            "File hashes cover declared scope, candidate_sha256 the whole wave. "
            + specific + paging +
            "Approve only with sufficient evidence and no conflicts. Coordinator runs integration tests. "
            "Cite evidence, static vs run checks, gaps and actual assistant roles/handles. Only confirmed links.\n")
    else:
        instruction = (
            "Independently check team and task deliverables against acceptance criteria. Read relevant source, "
            "read_files and tests. Write only in your scratch directory. Compare edits to originals and check scope, "
            "behavior and shared contracts with neighbors. File hashes cover assigned paths and inputs when declared, "
            "candidate_sha256 binds the entire wave. "
            + paging +
            "Approve only with sufficient evidence and no unresolved conflicts. Require project evidence for satisfied "
            "and verify the test oracle for check. The coordinator runs integration tests. In reason cite evidence, "
            "static vs executed checks, actual assistant roles and observed handles, confirmed links only and gaps.\n")
    payload = {"team_plan": team, "review_assignment": task, "proposal": proposal, "neighbors": adjacent,
               "snapshot": view, "scratch_directory": str(scratch)}
    if contract:
        payload["review_contract"] = contract
    if index_sha256:
        payload["index_sha256"] = index_sha256
    return instruction + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


# Unmarked and v2 checkpoints must reproduce their original signed prompts byte for byte.
def legacy_author_prompt(plan, task, before, feedback, scratch, *, version):
    inputs = {rel: sha(before[rel]) for rel in (*task["files"], *task.get("read_files", ()))}
    contract = (
        "Return only outcome, summary and edits. Use outcome=blocked for critical gaps. "
        "In summary, briefly record any actual assistant roles and observed handles, what you verified, "
        "and what remains unresolved. Include only confirmed links and distinguish tests run from pending checks.\n"
    )
    if version == 2:
        plan = brief(plan, task)
        contract = (
            "Verify team and task deliverables against acceptance criteria. Correct errors in your own "
            "work from evidence and recheck within scope. Distinguish static inspection from tests run. "
            + contract
        )
        if task.get("role") == "check":
            contract = "Keep the project read-only and write only in your scratch directory. " + contract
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


def legacy_review_prompt(plan, task, proposal, adjacent, snapshot, scratch, *, version):
    guidance = ""
    if version == 2:
        plan = brief(plan, task, review=True)
        guidance = (
            "Independently judge team and task deliverables against acceptance criteria. "
            "Resolve conflicting evidence before deciding. Distinguish static review from tests run. "
        )
    return (
        guidance +
        "As a different independent root, verify the worker's proposal and own the verdict. "
        "Read relevant source, declared read_files and tests using your host tools. "
        "Use your private scratch directory for any written files or tests that modify files. "
        "Compare each replacement to the original. Check behavior, scope and shared contracts "
        "against the candidate snapshot and the neighbor proposals. "
        + REVIEW_INSTRUCTIONS
        + "Approve only when the static candidate resolves the goal. A satisfied result needs concrete project evidence. "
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


def peer_reply(raw, role):
    reply = decode_peer_json(raw)
    if not isinstance(reply, dict):
        raise ValueError(f"{role} must return a JSON object")
    return reply


def review_digest(plan, proposals, workers, evidence):
    record = {"plan": plan, "proposals": proposals, "workers": workers, "evidence": evidence}
    return sha(json.dumps(record, sort_keys=True, separators=(",", ":")).encode("utf-8"))


def fixed_workers(workers):
    rows = json.loads(json.dumps(workers))
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("Expected a list of worker records")
    for row in rows:
        if "host_permissions" in row:
            if not isinstance(row["host_permissions"], dict):
                raise ValueError("Expected worker permission details")
            row["host_permissions"].pop("last_verified_turn_id", None)
    return rows


def validate_dispatch(directory, root, context, progress):
    if not isinstance(context, dict) or not isinstance(progress, dict):
        raise ValueError("Expected dispatch context and progress objects")
    version = prompt_version(context)
    if "review_sha256" in progress or progress.get("status") != "working":
        raise ValueError("No reviewed transaction to recover. Cannot replay reviewed progress without its journal")
    stored = load(directory / "plan.json")
    plan = restore_plan(stored)
    check_graph_version(plan, version)
    if (plan != context["plan"] or stored != plan
            or progress.get("goal") != plan["goal"] or progress.get("run_dir") != str(directory)
            or progress.get("workspace") != str(root) or context["workspace"] != str(root)):
        raise ValueError("Dispatch plan, progress or workspace changed")
    workers = fixed_workers(progress["workers"])
    tasks = plan["tasks"]
    if workers != context["workers"] or len(workers) != len(tasks):
        raise ValueError("Dispatch worker records changed")
    roots = [nonempty(row["thread_id"], "worker thread id") for row in workers]
    if len(set(roots)) != len(tasks):
        raise ValueError("Expected distinct worker roots")
    for i, (task, row) in enumerate(zip(tasks, workers)):
        members = [part["id"] for part in task["parts"]] if "parts" in task else None
        if (row.get("parts") != members or row.get("task") != task["id"]
                or row.get("role") != task.get("role", "edit")
                or row.get("title") != worker_title(root.name or root.anchor, task)
                or row.get("reviewer_thread_id") != roots[(i + 1) % len(roots)]):
            raise ValueError("Dispatch task or reviewer assignment changed")
    return plan


def collaborate(rpc, plan, before, directory, deadline, result, *, project, context=None, resume=False):
    if context is not None and not resume:
        context = {"prompt_version": wave_version(plan), **context}
    version = prompt_version(context) if context is not None else wave_version(plan)
    check_graph_version(plan, version)
    wide = version == CATALOG_VERSION
    if wide:
        version = template_version(plan)
    graph = version >= GRAPH_VERSION
    rpc.review_enabled = True
    tasks = plan["tasks"]
    rpc.require_root_evidence = workload_size(tasks) > 8
    ids = [task["id"] for task in tasks]
    review_by = reviewer_tasks(ids)
    scopes = scoped.ReviewMap(plan, review_by) if version == SCOPE_VERSION else None
    review_schema = SCOPED_REVIEW if scopes else REVIEW
    roots, used_roots = {}, set()
    scratch = {}
    # A resumed connection must never replace the original roster with a
    # partial one. The setup receipt is diagnostic, not a replay checkpoint.
    connected, observed = [], {}
    if not resume:
        result["workers"] = connected
    setup = result.get("root_setup")
    for index, task in enumerate(tasks):
        scratch[task["id"]] = directory / "drafts" / task["id"]
        folder = scratch[task["id"]]
        if folder.resolve() != folder.absolute():
            raise ValueError("Worker scratch directory was redirected")
        folder.mkdir(mode=0o700, parents=True, exist_ok=resume)
        title = worker_title(project, task)
        if setup is not None:
            # Checkpoint the preceding confirmations and next intent together.
            # A lost start acknowledgement may already have created a root.
            intent = dict(setup, phase="resuming" if resume else "starting", unconfirmed_task=task["id"])
            write_json(directory / "progress.json", dict(result, root_setup=intent))
            setup = result["root_setup"] = intent
        if resume:
            expected = context["workers"][index]["thread_id"]
            tid = rpc.resume_root(expected, profile=task.get("profile"))
            if tid != expected:
                raise ValueError("Resumed a different worker root")
        else:
            tid = rpc.start_root(profile=task.get("profile"), title=title)
        if tid in used_roots:
            raise ValueError("Codex returned duplicate worker roots")
        used_roots.add(tid)
        roots[task["id"]] = tid
        evidence = getattr(rpc, "root_evidence", None)
        if isinstance(evidence, dict) and tid in evidence:
            observed[task["id"]] = evidence[tid]
            if not resume:
                result["root_evidence"] = observed
        worker = {"task": task["id"], "role": task.get("role", "edit"), "thread_id": tid, "title": title}
        if "parts" in task:
            worker["parts"] = [part["id"] for part in task["parts"]]
        if tid in getattr(rpc, "profiles", {}):
            worker["profile"] = rpc.profiles[tid]
        permissions = getattr(rpc, "permissions", {})
        if isinstance(permissions, dict) and tid in permissions:
            worker["host_permissions"] = permissions[tid]
        if resume:
            # A changed grant must not count as a confirmed reconnection.
            worker["reviewer_thread_id"] = context["workers"][(index + 1) % len(tasks)]["thread_id"]
            if fixed_workers([worker])[0] != context["workers"][index]:
                raise ValueError("Resumed worker identity, profile or host permissions changed")
        connected.append(worker)
        if setup is not None:
            setup.pop("unconfirmed_task")
            setup.update(phase="registered", confirmed=len(connected))
        elif not resume:
            write_json(directory / "progress.json", result)
    for worker in connected:
        worker["reviewer_thread_id"] = roots[review_by[worker["task"]]]
    cp = None
    if context is not None:
        workers = fixed_workers(connected)
        if resume and workers != context["workers"]:
            raise ValueError("Resumed worker identity, profile or host permissions changed")
        context = dict(context, workers=workers)
        if not resume:
            write_json(directory / "progress.json", result)
        cp = Checkpoint(directory, context, resume=resume)
    result["workers"] = connected
    if observed:
        result["root_evidence"] = observed
    # Clear any "not_sent" assertion on disk before entering the send path.
    if setup is not None or resume or context is None:
        write_json(directory / "progress.json", {k: v for k, v in result.items() if k != "root_setup"})
    result.pop("root_setup", None)

    def dispatch(prompts, timeout, schema):
        if cp is None:
            return rpc.run_turns(prompts, timeout, schema)
        return cp.run(rpc, prompts, timeout, schema, stage="review" if schema is review_schema else "author")

    # run() hashes the current freeze before validating any replay. Reuse only
    # that in-memory snapshot, never hashes read from a previous execution.
    baseline = context.get("baseline") if context is not None else None
    if baseline is None:
        baseline = {rel: sha(data) for rel, data in before.items()}
    reviewers = {row["task"]: row["reviewer_thread_id"] for row in result["workers"]}
    by_id = {task["id"]: task for task in tasks}
    feedback, proposals, changes = {}, {}, {}
    repairs = {}
    attempts = dict.fromkeys(ids, 0)
    catalog = TeamCatalog(plan) if wide else None

    def collect(pending, round_number):
        if repairs:
            verify_repair_inputs(context, by_id, [k for k in pending if k in repairs])

        def assignment(label):
            attempts[label] += 1
            task = repairs[label]["task"] if label in repairs else by_id[label]
            parents = {k: proposals[k] for k in task.get("depends_on", ())}
            return worker_title(project, task) + "\n" + author_prompt(
                plan, task, before, feedback.get(label, ""), scratch[label],
                version=version, baseline=baseline, upstream=parents, catalog=catalog)

        prompts = pack_prompts((roots[k], assignment(k)) for k in pending)
        try:
            with catalog.expose(rpc) if catalog is not None else nullcontext():
                replies = dispatch(prompts, max(0, deadline - time.monotonic()), PROPOSAL)
        except MissingPeerAnswers as exc:
            replies = exc.replies
        except PeerRPCError as exc:
            save_peer_evidence(directory, "authors", round_number, exc)
            raise
        blockers = {}
        for label in pending:
            try:
                if roots[label] not in replies:
                    raise ValueError("Author completed without a final response")
                answer = peer_reply(replies[roots[label]], "Worker")
                if label in repairs:
                    answer = finish_repair(by_id[label], repairs[label], answer, before)
                changes[label] = draft(by_id[label], answer, before)
                proposals[label] = answer
            except BlockedAssignment as exc:
                feedback[label] = blockers[label] = str(exc)
            except (ValueError, KeyError, TypeError, RecursionError) as exc:
                feedback[label] = str(exc)
        if blockers and (graph or cp is None or not cp.has_recorded_batch):
            write_json(directory / f"proposals-{round_number}.json", proposals)
            raise ValueError("Blocked assignments: " + json.dumps(blockers, ensure_ascii=False))

    # A graph can have many author batches per candidate. Keep the original
    # round numbering (including correction batches) for signed legacy replays.
    previous = {}
    reviewed_proposals = set()
    round_number = 0
    while True:
        round_number += 1
        pending = [label for label in ids if label not in proposals]
        while len(proposals) < len(tasks):
            exhausted = {k: feedback[k] for k in ids if k not in proposals and attempts[k] >= MAX_AUTHOR_ATTEMPTS}
            if exhausted:
                raise ValueError("Unresolved assignments: " + json.dumps(exhausted, ensure_ascii=False))
            ready = ready_tasks(tasks, proposals)
            if not ready:
                raise ValueError("No ready tasks in dependency graph")
            result.pop("evidence", None)
            collect(ready, round_number)
            if not graph:
                break
        write_json(directory / f"proposals-{round_number}.json", proposals)
        if len(proposals) != len(tasks):
            continue
        # A revision can invalidate an earlier approval across a module boundary.
        # Review the entire new candidate set, including unchanged proposals.
        updated = {rel: data for label in ids for rel, data in changes[label].items()}
        snapshot = snapshot_fingerprints(baseline, {rel: sha(data) for rel, data in updated.items()})
        batch = TeamCatalog(plan, proposals) if wide else review_batch(proposals, tasks, version)
        if version >= 3:
            # Compare the full proposals, including evidence. Different edit context
            # or an updated explanation can justify a review of the same file bytes.
            combination = tuple(batch.digests[label] for label in ids)
            if combination in reviewed_proposals:
                raise ValueError("Unchanged rejected proposals: " + json.dumps(
                    {label: feedback[label] for label in pending if label in feedback}, ensure_ascii=False))
            reviewed_proposals.add(combination)
        carried, prior = {}, None
        if scopes:
            signatures = scopes.signatures(fixed_workers(connected), baseline, batch.digests)
            if previous and cp is not None:
                verify_repair_inputs(context, by_id, ids.copy())
                carried = scopes.carry(previous, signatures, reviewers, snapshot, round_number)
                prior = scoped.digest(previous)

        def review_input(label, retry):
            if scopes:
                prefix = "Correct the missing or malformed checks. " if retry else ""
                return prefix + review_for(batch, plan, by_id[label], snapshot, scratch[review_by[label]],
                                           version, scopes.contract(label, signatures, prior))
            prefix = ("Your last review was missing or invalid. Return only approved "
                      "(JSON boolean) and reason (nonblank string).\n") if retry and version >= 4 else ""
            return prefix + review_for(batch, plan, by_id[label], snapshot,
                                       scratch[review_by[label]], version)

        evidence, verified = dict(carried), {}
        pending_reviews = [k for k in ids if k not in carried]
        review_attempt = 0
        while pending_reviews:
            prompts = pack_prompts((reviewers[k], review_input(k, review_attempt)) for k in pending_reviews)
            try:
                with batch.expose(rpc):
                    verdicts = dispatch(prompts, max(0, deadline - time.monotonic()), review_schema)
            except MissingPeerAnswers as exc:
                verdicts = exc.replies
            except PeerRPCError as exc:
                # This exception only contains the retry batch. Retain the
                # already validated verdicts for this exact candidate as well.
                exc.completed_replies.update(verified)
                save_peer_evidence(directory, "reviews", round_number, exc)
                raise
            malformed = {}
            for label in pending_reviews:
                reviewer = reviewers[label]
                try:
                    if reviewer not in verdicts:
                        raise ValueError("Missing reviewer response")
                    detail = {}
                    if scopes:
                        verdict, detail = scopes.verdict(label, verdicts[reviewer])
                        detail.update(scope_sha256=signatures[label], reviewer_thread_id=reviewer,
                                      sources=sorted(scopes.sources[label]))
                    else:
                        verdict = peer_reply(verdicts[reviewer], "Review")
                    paired = version == PART_VERSION and "parts" in by_id[label]
                    # A partial or out-of-order veto must never become a format retry.
                    reason = verdict.get("reason")
                    if paired and (verdict.get("approved") is False or explicit_failure(by_id[label], reason)):
                        valid = (verdict.get("approved") is False and isinstance(reason, str) and reason.strip()
                                 and not verdict.keys() - REVIEW["properties"].keys())
                        reason = reason.strip() if valid else "Inconsistent or incomplete veto. Recheck both parts."
                        if not valid and isinstance(verdict.get("reason"), str):
                            reason += " " + verdict["reason"]
                        verdict = dict(approved=False, reason=reason)
                    else:
                        if verdict.keys() - REVIEW["properties"].keys():
                            raise ValueError("Review contains unexpected fields")
                        if not isinstance(verdict.get("approved"), bool):
                            raise ValueError("Review approval must be a JSON boolean")
                        reason = nonempty(reason, "review reason")
                        if paired:
                            part_verdicts(by_id[label], reason)
                        elif not scopes and verdict["approved"] and "parts" in by_id[label]:
                            part_evidence(by_id[label], reason)
                except (ValueError, TypeError, RecursionError) as exc:
                    malformed[label] = str(exc)
                    continue
                verified[reviewer] = verdicts[reviewer]
                answer = proposals[label]
                evidence[label] = {"summary": answer["summary"], "outcome": answer["outcome"],
                                   "review": reason, "round": round_number, "approved": verdict["approved"],
                                   "candidate_sha256": snapshot["candidate_sha256"], **detail}
                if "parts" in by_id[label]:
                    evidence[label]["parts"] = [p["id"] for p in by_id[label]["parts"]]
                    if label in repairs:
                        evidence[label]["retained"] = repairs[label]["receipt"]
            # Persist before asking any other reviewer to correct a missing answer.
            evidence = {label: evidence[label] for label in ids if label in evidence}
            result["evidence"] = evidence
            write_json(directory / f"reviews-{round_number}.json", evidence)
            if not malformed:
                if carried and any(not row["bounded"] for row in evidence.values()):
                    # An unexpected dependency discovered by a fresh reviewer
                    # requires independent checks for all tentative carryovers.
                    pending_reviews = list(carried)
                    for key in pending_reviews:
                        del evidence[key]
                    carried = {}
                    review_attempt = 0
                    continue
                break
            if review_attempt:
                break
            if cp is None or not cp.has_recorded_batch:
                # No other verdict can rescue an exhausted author's rejection.
                # Older checkpoints may already contain a signed correction.
                exhausted = {label: row["review"] for label, row in evidence.items()
                             if not row["approved"] and attempts[label] >= MAX_AUTHOR_ATTEMPTS}
                if exhausted:
                    raise ValueError("Unresolved assignments: " + json.dumps(exhausted, ensure_ascii=False))
            review_attempt += 1
            pending_reviews = list(malformed)
        proposal_digests = batch.digests
        del prompts, batch
        if malformed:
            raise ValueError("Malformed review responses after retry: " + json.dumps(malformed, ensure_ascii=False))
        # Only independently verified, bounded receipts can survive a revision.
        # The final record covers every task in the current candidate.
        if scopes:
            previous = evidence
        if version >= PART_VERSION and context is not None:
            for label, row in evidence.items():
                if row["approved"] or "parts" not in row:
                    continue
                task = by_id[label]
                parents = {k: proposal_digests[k] for k in task["depends_on"]}
                repair = local_repair(task, proposals[label], row, changes[label], parents)
                if repair is not None:
                    repairs[label] = repair
        for label, row in evidence.items():
            if not row["approved"]:
                feedback[label] = row["review"]
                del proposals[label]
                del changes[label]
        if graph:
            # Stale approved children are not failures. Refund their successful
            # attempt, but never refund a child's own rejection or invalid reply.
            while True:
                stale = [k for k in proposals if any(parent not in proposals
                         for parent in by_id[k].get("depends_on", ()))]
                if not stale:
                    break
                for k in stale:
                    del proposals[k], changes[k]
                    attempts[k] -= 1
            # Even a parent revision with identical file bytes may change its evidence.
            for k in list(repairs):
                if any(parent not in proposals for parent in by_id[k]["depends_on"]):
                    del repairs[k]
        if len(proposals) == len(tasks):
            result["review_sha256"] = review_digest(plan, proposals, result["workers"], evidence)
            return updated


def snapshot_fingerprints(baseline, changed):
    snapshot = {"baseline_sha256": baseline, "changed_sha256": changed}
    content = json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return {**snapshot, "candidate_sha256": sha(content)}


def _checked_candidate(directory, journal):
    progress = directory / "progress.json"
    if "candidate_sha256" not in journal:
        if "review_sha256" in journal or (progress.is_file() and "review_sha256" in load(progress)):
            raise ValueError("The reviewed transaction is missing its candidate digest")
        return
    candidate = snapshot_fingerprints(journal["baseline"], {
        change["path"]: sha(decode(change["after"])) for change in journal["changes"]
    })["candidate_sha256"]
    if journal["candidate_sha256"] != candidate:
        raise ValueError("The journal candidate no longer matches the independently reviewed snapshot")
    return candidate


def _validate_receipts(directory, journal, candidate, read):
    receipt = read(directory / "progress.json")
    approvals = receipt["evidence"]
    workers = receipt["workers"]
    roots = {worker["thread_id"] for worker in workers}
    if len(roots) != len(workers) or len(roots) < 2 or set(approvals) != {worker["task"] for worker in workers}:
        raise ValueError("The journal has no complete independent review receipt")
    review_round = approvals[workers[0]["task"]]["round"]
    if type(review_round) is not int or not 1 <= review_round <= len(workers) + 1:
        raise ValueError("Invalid independent review round")
    reviews = read(directory / f"reviews-{review_round}.json")
    # Earlier runs recorded file hashes only. New runs also bind the exact
    # plan, proposal text and reviewer mapping to the approved round.
    if "review_sha256" in journal or "review_sha256" in receipt:
        plan = read(directory / "plan.json")
        proposals = read(directory / f"proposals-{review_round}.json")
        digest = review_digest(plan, proposals, workers, approvals)
        if digest != journal.get("review_sha256") or digest != receipt.get("review_sha256"):
            raise ValueError("The independent review does not match the original plan, proposals or reviewers")
        if "review_scope" in plan:
            scoped.ReviewMap(plan, reviewer_tasks([t["id"] for t in plan["tasks"]])).verify(
                directory, fixed_workers(workers), journal["baseline"], proposals, approvals, read=read)
    for worker in workers:
        reviewer = worker["reviewer_thread_id"]
        row = approvals[worker["task"]]
        if (reviewer not in roots or reviewer == worker["thread_id"] or row["approved"] is not True
                or row["candidate_sha256"] != candidate or row["round"] != review_round
                or reviews[worker["task"]] != row):
            raise ValueError(f"The independent approval does not match the current candidate: {worker['task']}")


def check_approvals(directory, journal):
    candidate = _checked_candidate(directory, journal)
    if candidate is not None:
        _validate_receipts(directory, journal, candidate, load)


def settle(root, directory, journal):
    # No approval state escapes this settlement. Recompute the candidate and
    # reread every source at each gate. Only reuse the pure receipt validation.
    verified = None

    def verify(folder, record):
        nonlocal verified
        previous, verified = verified, None
        if not isinstance(record.get("review_sha256"), str):
            return check_approvals(folder, record)
        candidate = _checked_candidate(folder, record)
        key = (folder, candidate, record["review_sha256"])
        if previous is not None and previous[0] == key:
            if all(sha(path.read_bytes()) == expected for path, expected in previous[1].items()):
                verified = previous
                return
        fingerprints = {}

        def read(path):
            # Hash exactly what we parse. A second open could see a replacement.
            raw = path.read_bytes()
            fingerprints[path] = sha(raw)
            text = raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
            return decode_input_json(text)

        _validate_receipts(folder, record, candidate, read)
        verified = (key, fingerprints)

    settle_reviewed(root, directory, journal, files=files, install=install_one,
                    check_approvals=verify, write_json=write_json)


def read_plan(path, *, strict=False):
    if str(path) == "-":
        raw = getattr(sys.stdin, "buffer", sys.stdin).read()
        text = raw.decode("utf-8-sig") if isinstance(raw, bytes) else raw
    else:
        text = path.read_text(encoding="utf-8-sig")
    if not strict:
        decoded = decode_input_json(text)
        if not isinstance(decoded, dict) or "review_scope" not in decoded:
            return decoded

    def unique(pairs):
        row = dict(pairs)
        if len(row) != len(pairs):
            raise PlanIssue("duplicate_field", "Repeated JSON field")
        # Escaped lone surrogates survive JSON decoding but cannot be saved as UTF-8.
        for value in row.values():
            for item in value if isinstance(value, list) else (value,):
                if isinstance(item, str) and not item.isascii():
                    try:
                        item.encode("utf-8")
                    except UnicodeEncodeError as exc:
                        raise PlanIssue("invalid_unicode", "Invalid UTF-8 plan text") from exc
        return row

    return json.loads(text, object_pairs_hook=unique)


def plan_profile(plan, args):
    profile = dict(plan["profile"])
    profile.update({k: getattr(args, k) for k in ("model", "effort", "difficulty")
                    if getattr(args, k, None) is not None})
    return options(profile, presets=V1_PRESETS)


def plan_report(raw, plan, root, *, automatic=False):
    tasks = plan["tasks"]
    ids = [task["id"] for task in tasks]
    warnings = []

    def unknown(scope, keys):
        if keys:
            warnings.append(dict(code="unknown_fields", scope=scope, count=len(keys)))

    unknown("plan", raw.keys() - plan.keys())
    for i, task in enumerate(tasks):
        # An explicit edit role is normalized away by parse_plan.
        if not automatic:
            unknown(f"tasks[{i}]", raw["tasks"][i].keys() - task.keys() - {"role"})
        if windows_reserved(task["id"]):
            warnings.append(dict(code="reserved_task_id", scope=f"tasks[{i}]"))

    sizes = {}

    def measure(rel, data, binding, writable):
        if not writable:
            sizes[rel] = len(data) if data is not None else None

    scan_inputs(bind_workspace(root), None, plan, measure)
    owners = {rel.casefold(): task["id"] for task in tasks for rel in task["files"]}
    uses = Counter()
    graph = has_graph(tasks)
    for source, task in zip(raw["tasks"], tasks):
        for rel in task.get("read_files", ()):
            writer = owners.get(rel.casefold())
            if not graph and writer and writer != task["id"]:
                warnings.append(dict(code="baseline_read", task=task["id"], writer=writer))
            if rel in sizes:
                uses[rel] += 1
                if sizes[rel] is None:
                    warnings.append(dict(code="missing_input", task=task["id"], index=source["read_files"].index(rel)))
    return dict(status="needs_attention" if warnings else "checked", warnings=warnings,
                prompt_version=wave_version(plan), author_batches=author_batches(tasks),
                reviewers=reviewer_tasks(ids),
                edges=sum(len(t.get("depends_on", ())) for t in tasks),
                acceptance_count=sum(len(t.get("acceptance", ())) for t in [plan, *tasks]),
                readonly=dict(paths=len(sizes), shared=sum(n > 1 for n in uses.values()),
                              bytes=sum(size or 0 for size in sizes.values()),
                              repeated_bytes=sum((n - 1) * (sizes[rel] or 0) for rel, n in uses.items())))


def check_plan(args):
    # Keep this branch independent of the run store, host, and user credentials.
    report = dict(host_checked=False, can_dispatch=False, tokens=None)
    reason = "options"
    try:
        if (args.run_dir or args.host != "auto" or args.schema_dir or args.allow_local_init
                or args.compact or args.wait is not None or args.timeout <= 0):
            raise ValueError("Incompatible plan check flags")
        reason = "workspace"
        root = args.workspace.resolve(strict=True)
        if not root.is_dir():
            raise ValueError("Expected a workspace directory")
        reason = "plan_json"
        raw = read_plan(args.check_plan, strict=True)
        reason = "plan_contract"
        plan = parse_plan(raw)
        plan_profile(plan, args)
        reason = "workspace_input"
        scheduled = plan_draft(raw, plan) if args.auto_plan else plan
        if args.auto_plan:
            report["planning"] = planning_report(scheduled, raw)
        if "review_scope" in plan:
            scopes = scoped.ReviewMap(scheduled, reviewer_tasks([t["id"] for t in scheduled["tasks"]]))
            report["review_scope"] = dict(reuse=scopes.enabled, witnesses=scopes.witnesses,
                                          checks=scopes.checks, always=sorted(scopes.always))
        report.update(plan_report(raw, plan, root, automatic=args.auto_plan))
    except PlanIssue as exc:
        report.update(status="invalid", reason=exc.code, **exc.public_ids)
    except (ValueError, OSError, KeyError, TypeError, RuntimeError):
        report.update(status="invalid", reason=reason)
    print(json.dumps(report, separators=(",", ":")), flush=True)
    return {"checked": 0, "invalid": 1, "needs_attention": 2}[report["status"]]


def run(args, root, directory, result):
    journal_path = directory / "transaction.json"
    if args.resume and journal_path.is_file():
        journal = load(journal_path)
        if not isinstance(journal, dict):
            raise ValueError("Expected a transaction object")
        if str(root) != journal["workspace"]:
            raise ValueError("Run directory is bound to a different workspace")
        result.update(load(directory / "progress.json"))
    else:
        if args.resume:
            saved = load_context(directory, for_resume=True)
            progress = load(directory / "progress.json")
            plan = validate_dispatch(directory, root, saved, progress)
            result.update(progress)
        else:
            automatic = getattr(args, "auto_plan", False)
            raw = read_plan(args.plan, strict=automatic)
            plan = plan_draft(raw) if automatic else parse_plan(raw)
            del raw
        if not args.resume:
            write_json(directory / "plan.json", plan)
        result["root_setup"] = dict(operation="resume" if args.resume else "start", phase="preflight",
                                    total=len(plan["tasks"]), confirmed=0,
                                    dispatch="existing_checkpoint" if args.resume else "not_sent")
        workspace = bind_workspace(root)
        bindings, baseline = {}, {}
        before = freeze(root, directory, plan, workspace=workspace, bindings=bindings, baseline=baseline,
                        keep_reads=args.resume and prompt_version(saved) < 4)
        result.update(status="working", goal=plan["goal"], workspace=str(root))
        if args.resume:
            profile = options(saved["profile"], presets=V1_PRESETS)
        else:
            write_json(directory / "progress.json", result)
            profile = plan_profile(plan, args)
        context = {"profile": profile, "workspace": str(root),
                   "workspace_identity": workspace.root, "bindings": bindings,
                   "baseline": baseline}
        if not args.resume:
            context["prompt_version"] = wave_version(plan)
        elif "prompt_version" in saved:
            context["prompt_version"] = prompt_version(saved)
        # The parsed plan already contains JSON values. Normalize filesystem
        # identities without round-tripping all of the long task originals.
        context = dict(plan=plan, **json.loads(json.dumps(context)))
        if args.resume:
            context["workers"] = saved["workers"]
            if context != saved:
                raise ValueError("Dispatch workspace identity, file bindings, baseline or profile changed")
            del saved
            write_json(directory / "progress.json", result)
        deadline = time.monotonic() + args.timeout
        with PeerRPC(root, codex=args.codex, worker_profile=profile, run_directory=directory,
                     deadline=deadline,
                     team_members=True, workspace=workspace, inherit_permissions=True, register_v1_roots=True,
                     interaction_dir=directory / "interactions") as rpc:
            try:
                rpc.prepare_wave(plan["tasks"])
                updated = collaborate(rpc, plan, before, directory, deadline, result, project=root.name or root.anchor,
                                      context=context, resume=args.resume)
            finally:
                title_errors = getattr(rpc, "title_errors", {})
                if isinstance(title_errors, dict) and title_errors:
                    result["pending_titles"] = dict(title_errors)
                requests = getattr(rpc, "approval_requests", {})
                if isinstance(requests, dict) and requests:
                    result["interactive_server_requests"] = dict(requests)
            baseline = context["baseline"]
            changed = {rel: sha(data) for rel, data in updated.items()}
            result["changed_files"] = [{"path": rel, "before_sha256": baseline[rel], "after_sha256": digest}
                                       for rel, digest in changed.items()]
            # Save working progress and the reviewed journal before RPC shutdown can interrupt recovery.
            write_json(directory / "progress.json", result)
            journal = {"phase": "reviewed", "attempted": 0, "workspace": str(root),
                       "candidate_sha256": snapshot_fingerprints(baseline, changed)["candidate_sha256"],
                       "review_sha256": result["review_sha256"],
                       "workspace_identity": workspace.root, "bindings": bindings,
                       "baseline": baseline,
                       "changes": [{"path": rel, "before": encode(before[rel]), "after": encode(data),
                                    "nonce": uuid4().hex} for rel, data in updated.items()]}
            write_json(journal_path, journal)
        result["status"] = "reviewed"
        write_json(directory / "progress.json", result)
    settle(root, directory, journal)
    result.update(status="applied", verification="The coordinating chat must run the requested project checks")


def attach_native_agents(directory, receipt):
    path = directory / "native-agents.json"
    if path.is_file():
        rows = load(path)["agents"]
        if not isinstance(rows, dict) or any(not isinstance(row, dict) for row in rows.values()):
            raise ValueError("Invalid native agent receipt")
        receipt["native_agents"] = {child: {k: v for k, v in row.items() if k not in ("seen", "turns")}
                                    for child, row in rows.items()}
        receipt["pending_agents"] = [child for child, row in rows.items() if row.get("status") == "pending"]


def refresh_agents(directory, root, args):
    from native_agents import NativeAgents

    with run_lock(directory):
        context = load_context(directory)
        if (context["workspace"] != str(root) or context["workspace_identity"] != bind_workspace(root).root
                or fixed_workers(load(directory / "progress.json")["workers"]) != context["workers"]):
            raise ValueError("Native agent run binding changed")
        roots = {worker["thread_id"] for worker in context["workers"]}
        ledger = NativeAgents(directory / "native-agents.json", roots)
        if any(not ledger.root(child) or child in roots for child in ledger.agents):
            raise ValueError("Invalid native agent lineage")
        deadline = time.monotonic() + args.timeout
        if any(row["status"] == "pending" for row in ledger.agents.values()):
            with PeerRPC(root, codex=args.codex, deadline=deadline, team_members=True,
                         inherit_permissions=True, register_v1_roots=False) as rpc:
                ledger.refresh(rpc, deadline)
        receipt = {"run_dir": str(directory)}
        attach_native_agents(directory, receipt)
        receipt["status"] = "pending" if receipt.get("pending_agents") else "checked"
        return receipt


def compact_status(receipt):
    """Summarize only the output. Keep errors, pending decisions and the original receipt intact."""
    keys = ("status", "run_dir", "transaction_phase", "verification", "error", "requests", "root_setup",
            "pending_agents", "pending_titles", "interactive_server_requests")
    summary = {key: receipt[key] for key in keys if key in receipt}
    if "workers" in receipt:
        summary["tasks"] = [worker["task"] for worker in receipt["workers"]]
        groups = {w["task"]: w["parts"] for w in receipt["workers"] if "parts" in w}
        if groups:
            summary["groups"] = groups
    if "changed_files" in receipt:
        summary["changed_count"] = len(receipt["changed_files"])
    for field in ("evidence", "native_agents"):
        if field in receipt and not isinstance(receipt[field], dict):
            raise ValueError(f"Invalid receipt field: {field}")
    if "evidence" in receipt:
        summary["approved_count"] = sum(row["approved"] is True for row in receipt["evidence"].values())
    if "native_agents" in receipt:
        summary["agent_counts"] = Counter(row["status"] for row in receipt["native_agents"].values())
    return summary


def read_status(directory, root, wait, compact):
    path = directory / "result.json"
    progress = directory / "progress.json"
    journal_path = directory / "transaction.json"
    deadline = time.monotonic() + wait if wait else None

    def pause():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(0.5, remaining))
        return True

    def read_receipt():
        final = path.is_file()
        receipt = load(path if final else progress)
        if not isinstance(receipt, dict) or not isinstance(receipt.get("status"), str):
            raise ValueError("Expected a development receipt with a status")
        if receipt.get("workspace") != str(root):
            raise ValueError("Run directory is bound to a different workspace")
        return final, receipt

    # The launcher announces the directory before it finishes taking the snapshot.
    if wait and directory.is_dir():
        while not path.is_file() and not progress.is_file():
            if not pause():
                break
    final, receipt = read_receipt()
    if wait and not final and receipt["status"] == "working":
        # A transaction can reach rollback without a final receipt. Watch for its
        # creation without reloading the journal or drafts on every tick.
        while not path.is_file() and not journal_path.is_file() and not pending_requests(directory / "interactions"):
            if not pause():
                break
        final, receipt = read_receipt()

    if not final:
        if receipt["status"] in ("working", "reviewed") and receipt.get("review_sha256"):
            receipt["status"] = "working"
            if journal_path.is_file():
                journal = load(journal_path)
                if not isinstance(journal, dict):
                    raise ValueError("Expected a transaction object")
                phase = journal.get("phase")
                if journal.get("workspace") == str(root):
                    if phase in ("reviewed", "applying", "committed"):
                        check_approvals(directory, journal)
                        receipt.update(status="reviewed", transaction_phase=phase)
                    elif phase in ("rolling_back", "rolled_back"):
                        state = "Rollback incomplete" if phase == "rolling_back" else "Edits were rolled back"
                        cause = diagnostic_text(journal.get("error") or "incomplete transaction")
                        receipt.update(status="failed", transaction_phase=phase, error=f"{state}: {cause}")
        receipt["requests"] = pending_requests(directory / "interactions")
    attach_native_agents(directory, receipt)
    if not compact:
        return receipt
    summary = compact_status(receipt)
    if (not final and receipt["status"] == "working" and not receipt.get("review_sha256")
            and (directory / "dispatch.json").is_file()):
        try:
            batch = dispatch_status(directory, str(root), fixed_workers(receipt["workers"]))
            if batch:
                summary["dispatch"] = batch
        except (OSError, KeyError, TypeError, ValueError) as error:
            # An unreadable optional summary must never conceal an approval request.
            summary["dispatch_error"] = diagnostic_text(error)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--run-dir", type=Path, help="Private directory for this wave; allocated automatically for a new plan")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--plan", type=Path)
    action.add_argument("--check-plan", type=Path, metavar="FILE|-",
                        help="Validate plan and workspace inputs offline without creating a run")
    action.add_argument("--probe-host", action="store_true", help="Inspect public capabilities without starting threads")
    parser.add_argument("--host", choices=host_probe.ADAPTERS, default="auto", help="Only stdio supports managed dispatch")
    parser.add_argument("--schema-dir", type=Path, help="Offline Codex protocol export for --probe-host")
    parser.add_argument("--allow-local-init", action="store_true", help="Permit a local catalog probe on an authorized host")
    action.add_argument("--resume", action="store_true", help="Resume a checkpointed collaboration or recover a reviewed transaction")
    action.add_argument("--status", action="store_true", help="Read the latest receipt without starting or resuming work")
    action.add_argument("--refresh-agents", action="store_true", help="Recheck pending native agents without dispatch")
    parser.add_argument("--auto-plan", action="store_true",
                        help="Pair compatible terminal draft edits with --check-plan or a new --plan")
    parser.add_argument("--compact", action="store_true", help="Summarize --status and keep pending requests intact")
    parser.add_argument("--wait", type=int, help="With --status, wait up to 0–300 seconds for input or completion")
    parser.add_argument("--codex", default="codex")
    parser.add_argument("--model")
    parser.add_argument("--effort")
    parser.add_argument("--difficulty", choices=V1_PRESETS)
    parser.add_argument("--timeout", type=int, default=900, help="Total Codex wall time in seconds")
    args = parser.parse_args(argv)
    if args.check_plan is not None:
        return check_plan(args)
    result = {"status": "failed"}
    try:
        if args.auto_plan and not args.plan:
            raise ValueError("--auto-plan requires --check-plan or a new --plan")
        if args.compact and not args.status:
            raise ValueError("--compact requires --status")
        if args.wait is not None and (not args.status or not 0 <= args.wait <= 300):
            raise ValueError("--wait requires --status and 0 to 300 seconds")
        root = args.workspace.resolve(strict=True)
        if not root.is_dir() or args.timeout <= 0:
            raise ValueError("Expected an existing workspace and positive timeout")
        if args.probe_host:
            if args.run_dir:
                raise ValueError("A probe does not use a run directory")
            profile = {k: getattr(args, k) for k in ("model", "effort", "difficulty") if getattr(args, k) is not None}
            report = host_probe.probe(args.host, root, schema_dir=args.schema_dir, authorize_local=args.allow_local_init,
                                     codex=args.codex, profile=profile, timeout=args.timeout)
            print(json.dumps(report, separators=(",", ":")), flush=True)
            return 0 if report["status"] == "inspected" else 2
        if args.schema_dir or args.allow_local_init:
            raise ValueError("Probe flags require --probe-host")
        if not args.status and (args.host not in ("auto", "stdio") or args.plan or args.refresh_agents):
            host_probe.require_transport(args.host)
        if (args.resume or args.status or args.refresh_agents) and not args.run_dir:
            raise ValueError("Specify the existing --run-dir for status or resume")
        home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        directory = (args.run_dir or home / "coordination-runs" / "development" / uuid4().hex).resolve()
        if args.refresh_agents:
            receipt = refresh_agents(directory, root, args)
            print(json.dumps(receipt, ensure_ascii=False), flush=True)
            return int(receipt["status"] != "checked")
        if args.status:
            receipt = read_status(directory, root, args.wait, args.compact)
            print(json.dumps(receipt, ensure_ascii=False, separators=(",", ":") if args.compact else None), flush=True)
            return 1 if receipt.get("status") == "failed" else 0
        if not args.resume:
            directory.mkdir(mode=0o700, parents=True, exist_ok=False)
        elif not directory.is_dir():
            raise ValueError("No reviewed transaction to recover. Check --status with the same --workspace and --run-dir.")
        print(f"Codex development run: {directory}", file=sys.stderr, flush=True)
        result["run_dir"] = str(directory)
        result["workspace"] = str(root)
        with run_lock(directory):
            if args.resume:
                journal_path = directory / "transaction.json"
                if journal_path.is_file():
                    record = load(journal_path)
                    if not isinstance(record, dict):
                        raise ValueError("Expected a transaction object")
                elif not journal_path.exists() and not journal_path.is_symlink() and (directory / "dispatch.json").is_file():
                    host_probe.require_transport(args.host)
                    record = load(directory / "progress.json")
                    validate_dispatch(directory, root, load_context(directory, for_resume=True), record)
                else:
                    raise ValueError(
                        "No reviewed transaction to recover. Check --status with the same --workspace "
                        "and --run-dir. Confirm any previous run owner has exited before handoff or replacement."
                    )
                if record.get("workspace") != str(root):
                    raise ValueError("Run directory is bound to a different workspace")
                previous = directory / "result.json"
                if previous.is_file():
                    old = load(previous)
                    if isinstance(old, dict) and old.get("status") == "failed":
                        previous.unlink()
            try:
                run(args, root, directory, result)
            except (ValueError, OSError, KeyError, TypeError, PeerRPCError) as exc:
                result.update(status="failed", error=diagnostic_text(exc))
            attach_native_agents(directory, result)
            write_json(directory / "result.json", result)
    except (ValueError, OSError, KeyError, TypeError, PeerRPCError) as exc:
        result.update(status="failed", error=diagnostic_text(exc))
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0 if result["status"] == "applied" else 1


if __name__ == "__main__":
    raise SystemExit(main())
