"""Within-run reuse of independent, bounded acceptance receipts for Codex V1."""
import hashlib
import json

from auto import identifier, load, nonempty


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def unique(pairs):
    for name, value in pairs:
        name.encode("utf-8")
        if isinstance(value, str):
            value.encode("utf-8")
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ValueError("Repeated review field")
    return row


def parse_scope(raw, tasks, *, restoring):
    if (not isinstance(raw, dict) or raw.keys() != {"complete", "reuse", "joints"}
            or not isinstance(raw["joints"], list)
            or not all(type(raw[k]) is bool for k in ("complete", "reuse"))):
        raise ValueError("Invalid review_scope declaration")
    ids = {t["id"] for t in tasks}
    if any("depends_on" not in t or (not restoring and not t.get("acceptance")) for t in tasks):
        raise ValueError("Scoped reviews require explicit dependencies and per-task acceptance")
    names = set()
    joints = []
    for item in raw["joints"]:
        if not isinstance(item, dict) or item.keys() != {"id", "members", "acceptance"}:
            raise ValueError("Invalid joint review")
        key = identifier(item["id"], "joint review ID")
        members = item["members"]
        if (key.casefold() in names or not isinstance(members, list) or len(members) < 2
                or any(not isinstance(k, str) or k not in ids for k in members)
                or len(set(members)) != len(members) or len(members) == len(ids)):
            raise ValueError("Joint review needs distinct members and an outside reviewer")
        names.add(key.casefold())
        nonempty(item["acceptance"], "joint acceptance")
        joints.append(dict(id=key, members=members, acceptance=item["acceptance"]))
    return dict(complete=raw["complete"], reuse=raw["reuse"], joints=joints)


class ReviewMap:
    """An explicit dependency or joint acceptance links both sides for review.

    Shared immutable reads bind fingerprints without connecting every consumer.
    All members of a joint get complete proposals. One rotating reviewer outside
    the member set must return separate evidence for that joint.
    """
    def __init__(self, plan, rotations):
        policy = plan["review_scope"]
        self.enabled = (policy["complete"] and policy["reuse"]
                        and not plan.get("acceptance") and not plan.get("deliverables"))
        self.tasks = {t["id"]: t for t in plan["tasks"]}
        self.checks, self.sources = {}, {}
        self.witnesses = {}
        for k, task in self.tasks.items():
            self.checks[k] = [f"{p['id']}/{i+1}" for p in task.get("parts", [task])
                              for i in range(len(p["acceptance"]))]
            self.sources[k] = {k, *task["depends_on"]}
        for joint in policy["joints"]:
            members = joint["members"]
            for k in members:
                self.sources[k].update(members)
            owner = next((k for k in members if rotations[k] not in members), None)
            if owner is None:
                raise ValueError("No independent reviewer for joint acceptance")
            self.checks[owner].append("+" + joint["id"])
            self.witnesses[joint["id"]] = rotations[owner]
        for key, edges in self.sources.items():
            for k in edges:
                self.sources[k].add(key)
        remaining = set(self.tasks)
        while remaining:
            key = next(iter(remaining))
            seen, pending = set(), {key}
            while pending:
                k = pending.pop()
                seen.add(k)
                pending.update(self.sources[k] - seen)
            for k in seen:
                self.sources[k] = seen
            remaining.difference_update(seen)
        self.always = {k for k, t in self.tasks.items() if t.get("role") == "check"}
        for k in self.always:
            self.sources[k] = set(self.tasks)
        self.paths = {key: sorted({path for k in members for path in
                                   (*self.tasks[k]["files"], *self.tasks[k].get("read_files", ()))})
                      for key, members in self.sources.items()}
        self.plan_digest = digest(plan)

    def signatures(self, workers, baseline, proposal_hashes):
        # Baseline bytes + ordered edits determine final bytes. Include summaries
        # even when those edits are empty or restore exactly the old file.
        roster = digest(workers)
        return {k: digest([self.plan_digest, roster, self.checks[k],
                           {p: baseline[p] for p in self.paths[k]},
                           {i: proposal_hashes[i] for i in members}])
                for k, members in self.sources.items()}

    def carry(self, previous, signatures, reviewers, snapshot, number):
        if not previous or not self.enabled or any(not r["bounded"] for r in previous.values()):
            return {}
        reused = {}
        for key, row in previous.items():
            if (key in self.always or signatures[key] != row["scope_sha256"]
                    or row["reviewer_thread_id"] != reviewers[key]
                    or any(not previous[k]["approved"] for k in self.sources[key])):
                continue
            origin = row.get("origin") or dict(round=row["round"], candidate_sha256=row["candidate_sha256"],
                                               receipt_sha256=digest(row))
            reused[key] = dict(row, origin=origin, round=number, candidate_sha256=snapshot["candidate_sha256"])
        return reused

    def contract(self, key, signatures, prior):
        return dict(checks=self.checks[key], sources=sorted(self.sources[key]),
                    scope_sha256=signatures[key], prior_sha256=prior)

    def verdict(self, key, raw):
        reply = json.loads(raw, object_pairs_hook=unique)
        if not isinstance(reply, dict):
            raise ValueError("Expected a review object")
        checks = reply.get("checks")
        veto = reply.get("approved") is False or (isinstance(checks, list) and any(
            isinstance(c, dict) and c.get("status") == "FAIL" for c in checks))
        reason = reply.get("reason")
        if isinstance(reason, str) and any(
                len(words) > 1 and words[0].startswith("[") and words[1].rstrip(":").upper() == "FAIL"
                for words in (line.split(None, 2) for line in reason.splitlines())):
            return dict(approved=False, reason="Recheck the entire assignment. " + reason), {
                "checks": [], "bounded": False}
        try:
            if (reply.keys() != {"approved", "reason", "checks", "bounded"}
                    or type(reply["approved"]) is not bool or type(reply["bounded"]) is not bool
                    or not isinstance(checks, list) or len(checks) != len(self.checks[key])):
                raise ValueError("Incomplete independent review")
            reason = nonempty(reply["reason"], "review reason")
            for name, check in zip(self.checks[key], checks):
                if (not isinstance(check, dict) or check.keys() != {"id", "status", "evidence"}
                        or check["id"] != name or check["status"] not in ("PASS", "KEEP", "FAIL")):
                    raise ValueError("Missing or invalid acceptance check")
                if check["status"] == "KEEP" and ("parts" not in self.tasks[key] or name.startswith("+")):
                    raise ValueError("Only independent paired parts can use KEEP")
                nonempty(check["evidence"], "acceptance evidence")
            if reply["approved"] and veto:
                raise ValueError("An explicit failure overrides group approval")
        except ValueError:
            if not veto:
                raise
            return dict(approved=False, reason="Conflicting or incomplete veto. Recheck the entire assignment."), {
                "checks": [], "bounded": False}
        detail = dict(checks=checks, bounded=reply["bounded"], notes=reason)
        if "parts" in self.tasks[key]:
            lines = []
            for part in self.tasks[key]["parts"]:
                part_id = part["id"]
                rows = [r for r in checks if r["id"].startswith(part_id + "/")]
                statuses = {r["status"] for r in rows}
                state = ("FAIL" if "FAIL" in statuses else
                         "KEEP" if statuses == {"KEEP"} and reply["bounded"] else "PASS")
                proof = " ".join(" ".join(r["evidence"].splitlines()) for r in rows)
                lines.append(f"[{part_id}] {state} {proof}")
            reason = "\n".join(lines)
        elif veto:
            reason += " " + " ".join(c["evidence"] for c in checks if c["status"] == "FAIL")
        return dict(approved=not veto, reason=reason), detail

    def verify(self, directory, workers, baseline, proposals, rows, *, read=load):
        """Revalidate the chain at transaction recovery, including partial writes."""
        reviewers = {w["task"]: w["reviewer_thread_id"] for w in workers}
        roots = [w["thread_id"] for w in workers]
        if (list(self.tasks) != [w["task"] for w in workers]
                or list(reviewers.values()) != roots[1:] + roots[:1]):
            raise ValueError("Changed scoped reviewer mapping")

        def signatures(items):
            return self.signatures(workers, baseline, {k: digest(v) for k, v in items.items()})

        expected = signatures(proposals)
        prior = {}
        for key, row in rows.items():
            if (row["scope_sha256"] != expected[key] or row["reviewer_thread_id"] != reviewers[key]
                    or [c["id"] for c in row["checks"]] != self.checks[key]
                    or any(c["status"] == "KEEP" and ("parts" not in self.tasks[key] or c["id"].startswith("+"))
                           for c in row["checks"])
                    or any(c["status"] not in ("PASS", "KEEP") or not c["evidence"].strip() for c in row["checks"])):
                raise ValueError("Missing independent acceptance evidence")
            if "origin" not in row:
                continue
            source = row["origin"]
            number = source["round"]
            if (not self.enabled or key in self.always or not row["bounded"] or type(number) is not int
                    or not 1 <= number < row["round"]):
                raise ValueError("Invalid review origin")
            if number not in prior:
                prior[number] = (read(directory / f"reviews-{number}.json"),
                                 signatures(read(directory / f"proposals-{number}.json")))
            originals, hashes = prior[number]
            original = originals.get(key)
            copy = dict(row, round=number, candidate_sha256=source["candidate_sha256"])
            del copy["origin"]
            if (original != copy or digest(original) != source["receipt_sha256"]
                    or hashes[key] != expected[key]):
                raise ValueError("Carried approval does not match original evidence")
