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


class ReviewBatch:
    """Keep full proposals for approval hashes and only shorten the prompts."""

    def __init__(self, proposals):
        self.proposals = proposals
        self.bodies = {}
        self.digests = {}
        for label, proposal in proposals.items():
            body = json.dumps(proposal, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            digest = hashlib.sha256(body.encode()).hexdigest()
            self.bodies[digest] = body
            self.digests[label] = digest

    def neighbors(self, label, read_files=()):
        result = {}
        required = {path.casefold() for path in read_files}
        budget = 16000 // max(1, len(self.proposals) - 1)
        for key, proposal in self.proposals.items():
            if key == label:
                continue
            digest = self.digests[key]
            length = len(self.bodies[digest])
            paths = sorted({edit["path"] for edit in proposal["edits"]})
            if length <= budget or any(path.casefold() in required for path in paths):
                result[key] = proposal
            else:
                result[key] = {"truncated": True, "summary": proposal["summary"][:600],
                               "outcome": proposal["outcome"], "paths": paths,
                               "sha256": digest, "characters": length}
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
