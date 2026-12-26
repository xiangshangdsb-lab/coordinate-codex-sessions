"""Relay Codex server requests through the coordinator of an owned run."""

import argparse
import json
import os
from pathlib import Path
import sys
from uuid import UUID, uuid4


MCP = "mcpServer/elicitation/request"
USER_INPUT = "item/tool/requestUserInput"
PERMISSIONS = "item/permissions/requestApproval"
COMMAND = "item/commandExecution/requestApproval"
FILE_CHANGE = "item/fileChange/requestApproval"
LEGACY = {"execCommandApproval", "applyPatchApproval"}
SUPPORTED = {MCP, USER_INPUT, PERMISSIONS, COMMAND, FILE_CHANGE, *LEGACY}
MAX_JSON = 256 * 1024


def same_json(left, right):
    """Match nested protocol values without Python's True == 1 coercion."""
    return json.dumps(left, sort_keys=True, allow_nan=False) == json.dumps(right, sort_keys=True, allow_nan=False)


def _validate(method, params, response):
    if not isinstance(response, dict):
        raise ValueError("A peer response must be a JSON object")
    if method == MCP:
        action = response.get("action")
        if (response.keys() - {"action", "content", "_meta"}
                or action not in ("accept", "decline", "cancel")
                or (action != "accept" and response.get("content") is not None)
                or (action == "accept" and params.get("mode") != "url"
                    and not isinstance(response.get("content"), dict))):
            raise ValueError("Expected an elicitation action and, for accepted forms, structured content")
    elif method == USER_INPUT:
        answers = response.get("answers")
        questions = {question["id"] for question in params.get("questions", [])}
        if (set(response) != {"answers"} or not isinstance(answers, dict)
                or set(answers) - questions or any(
                    not isinstance(answer, dict) or set(answer) != {"answers"}
                    or not isinstance(answer["answers"], list)
                    or any(not isinstance(text, str) for text in answer["answers"])
                    for answer in answers.values())):
            raise ValueError("Provide answers keyed by the IDs of the offered questions")
    elif method == PERMISSIONS:
        granted = response.get("permissions")
        requested = params.get("permissions", {})
        if (response.keys() - {"permissions", "scope", "strictAutoReview"}
                or response.get("scope", "turn") not in ("turn", "session")
                or ("strictAutoReview" in response and not isinstance(response["strictAutoReview"], bool))
                or not isinstance(granted, dict)
                or not isinstance(requested, dict)
                or any(key not in requested or not same_json(requested[key], value)
                       for key, value in granted.items())):
            raise ValueError("Permission grants must be drawn from the server request and use an offered scope")
    elif method in {COMMAND, FILE_CHANGE, *LEGACY}:
        decision = response.get("decision")
        modern = ("accept", "acceptForSession", "decline", "cancel")
        legacy = ("approved", "approved_for_session", "abort")
        choices = params.get("availableDecisions")
        if choices is not None:
            allowed = isinstance(choices, list) and (
                any(same_json(decision, choice) for choice in choices) or (not choices and decision == "cancel"))
        elif method in LEGACY:
            allowed = decision in legacy or (
                isinstance(decision, dict) and set(decision) == {"denied"}
                and isinstance(decision["denied"], dict)
                and isinstance(decision["denied"].get("rejection"), str))
        else:
            allowed = decision in modern
        if set(response) != {"decision"} or not allowed:
            raise ValueError("Choose a decision offered by the approval request")
    else:
        raise ValueError("This request type cannot be answered through the coordinator")


def canceled(method):
    if method == MCP:
        return {"action": "cancel", "content": None}
    if method == USER_INPUT:
        return {"answers": {}}
    if method == PERMISSIONS:
        return {"permissions": {}, "scope": "turn"}
    return {"decision": "abort" if method in LEGACY else "cancel"}


def _read(path):
    with path.open("rb") as stream:
        data = stream.read(MAX_JSON + 1)
    if len(data) > MAX_JSON:
        raise ValueError("Peer interaction exceeds 256 KiB")
    return json.loads(data)


def _publish(path, value):
    data = json.dumps(value, ensure_ascii=False).encode("utf-8")
    if len(data) > MAX_JSON:
        raise ValueError("Peer interaction exceeds 256 KiB")
    temporary = path.with_name("." + uuid4().hex + ".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        # Link without replacing an answer already submitted by the coordinator.
        os.link(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def publish_request(directory, message):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    ticket = uuid4().hex
    _publish(directory / f"{ticket}.request.json", {
        "id": ticket, "method": message["method"], "params": message["params"],
    })
    return ticket


def pending_requests(directory):
    requests = []
    for path in sorted(directory.glob("*.request.json")):
        try:
            record = _read(path)
        except FileNotFoundError:
            continue
        if not (directory / f"{record['id']}.response.json").exists():
            requests.append(record)
    return requests


def respond(directory, ticket, response):
    if not isinstance(ticket, str) or UUID(ticket).hex != ticket:
        raise ValueError("Expected the exact request ID returned by this run")
    request_path = directory / f"{ticket}.request.json"
    response_path = directory / f"{ticket}.response.json"
    request = _read(request_path)
    _validate(request["method"], request["params"], response)
    _publish(response_path, response)
    if not request_path.exists():
        response_path.unlink(missing_ok=True)  # The server resolved it concurrently.


def get_response(directory, ticket, message):
    path = directory / f"{ticket}.response.json"
    try:
        response = _read(path)
    except FileNotFoundError:
        return None
    _validate(message["method"], message["params"], response)
    return response


def retire(directory, ticket):
    (directory / f"{ticket}.request.json").unlink(missing_ok=True)
    (directory / f"{ticket}.response.json").unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--respond", help="Reply to this request with a protocol JSON object on stdin")
    args = parser.parse_args()
    directory = args.run_dir.resolve(strict=True) / "interactions"
    try:
        if args.respond:
            answer = sys.stdin.buffer.read(MAX_JSON + 1)
            if len(answer) > MAX_JSON:
                raise ValueError("Peer interaction exceeds 256 KiB")
            respond(directory, args.respond, json.loads(answer))
            result = {"status": "submitted", "request_id": args.respond}
        else:
            result = {"requests": pending_requests(directory)}
        print(json.dumps(result, ensure_ascii=False))
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
