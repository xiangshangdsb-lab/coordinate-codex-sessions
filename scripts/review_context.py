"""Expose immutable, paginated neighbor proposals during independent review."""
from contextlib import contextmanager
import hashlib
import json

REVIEW_TOOL = {
    "type": "function", "name": "review_read",
    "description": "Read a full neighboring proposal as JSON text by its current review SHA-256. Follow next_offset.",
    "inputSchema": {
        "type": "object", "additionalProperties": False, "required": ["sha256", "offset"],
        "properties": {
            "sha256": {"type": "string", "description": "Digest from a truncated proposal in this review."},
            "offset": {"type": "integer", "minimum": 0, "description": "Start at 0, then use next_offset."},
        },
    },
}
REVIEW_INSTRUCTIONS = (
    "For any relevant truncated neighbor, fetch its full JSON using review_read with the provided "
    "sha256 and offset 0, following next_offset until null. Withhold approval if evidence is missing. "
)


class BlockedAssignment(ValueError):
    """An author explicitly lacks a prerequisite. Repeating the prompt cannot supply it."""


class ReviewBatch:
    """Keep full proposals for approval hashes and only shorten the prompts."""

    def __init__(self, proposals, *, tasks=()):
        # No task scopes on legacy replays: the original inline budget is part
        # of their dispatch signatures. Check-only roles can span the whole wave.
        self.scopes = {
            task["id"]: {p.casefold() for p in (*task["files"], *task.get("read_files", ()))}
            for task in tasks if task.get("role", "edit") == "edit" and task["files"]
        }
        peers = max(1, len(proposals) - 1)
        self.inline_limit = 16000 // peers
        independent_limit = max(1024, 4096 // peers)
        self.previews = {}
        self.proposals = proposals
        self.bodies = {}
        self.digests = {}
        for label, proposal in proposals.items():
            body = json.dumps(proposal, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            digest = hashlib.sha256(body.encode()).hexdigest()
            self.bodies[digest] = body
            self.digests[label] = digest
            # Retain long evidence-only replies at their previous budget.
            if (len(body) > self.inline_limit
                    or (label in self.scopes and proposal["edits"] and len(body) > independent_limit)):
                preview = {"truncated": True, "summary": proposal["summary"][:600],
                           "outcome": proposal["outcome"],
                           "paths": sorted({edit["path"] for edit in proposal["edits"]}),
                           "sha256": digest, "characters": len(body)}
                # Do not add a tool round trip for marginal savings. Preserve
                # the original upper bound for very large neighboring edits.
                if (len(body) > self.inline_limit
                        or 2 * len(json.dumps(preview, ensure_ascii=False)) <= len(body)):
                    self.previews[label] = preview

    def neighbors(self, label, read_files=()):
        result = {}
        required = {path.casefold() for path in read_files}
        own = self.scopes.get(label)
        for key, proposal in self.proposals.items():
            if key == label:
                continue
            preview = self.previews.get(key)
            other = self.scopes.get(key)
            independent = own is not None and other is not None and own.isdisjoint(other)
            if (preview and (independent or preview["characters"] > self.inline_limit)
                    and not any(path.casefold() in required for path in preview["paths"])):
                result[key] = preview
            else:
                result[key] = proposal
        return result

    def read(self, arguments):
        if not isinstance(arguments, dict):
            raise ValueError("Expected a proposal digest and character offset")
        digest, offset = arguments.get("sha256"), arguments.get("offset")
        body = self.bodies.get(digest) if isinstance(digest, str) else None
        if body is None or type(offset) is not int or not 0 <= offset < len(body):
            raise ValueError("Unknown proposal or offset outside the current review")
        end = min(offset + 16000, len(body))
        return json.dumps({"sha256": digest, "offset": offset, "text": body[offset:end],
                           "next_offset": end if end < len(body) else None}, ensure_ascii=False)

    @contextmanager
    def expose(self, rpc):
        rpc.review_batch = self
        try:
            yield
        finally:
            rpc.review_batch = None
