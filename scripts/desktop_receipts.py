"""Offline evidence for one Desktop actor turn. Never return tool payloads."""
from collections import Counter
import json
import re


def _require(condition):
    if not condition:
        raise ValueError()


def _unique(pairs):
    obj = dict(pairs)
    _require(len(obj) == len(pairs))
    return obj


def _invalid_constant(value):
    raise ValueError()


def _json(text):
    return json.loads(text, object_pairs_hook=_unique, parse_constant=_invalid_constant)


def _one(rows):
    _require(isinstance(rows, list) and len(rows) == 1)
    return rows[0]


def _response(item):
    result = item["result"]
    _require(item.get("status") == "completed" and item.get("error") is None
             and result.get("isError", False) is False and result.get("error") is None)
    block = _one(result["content"])
    _require(block["type"] == "text" and isinstance(block["text"], str))
    return result, block["text"]


def _connect(item, page):
    _, text = _response(item)
    data = _json(text)
    meta, session = data["metadata"], data["artifact_session"]
    ref = session["artifactRef"]
    _require(re.fullmatch(r"page_[0-9a-f]{32}", page)
             and item["arguments"]["page_id"] == meta["page_id"] == page
             and meta["document_type"] == "granola_presentation"
             and session["status"] == "connected" and session["artifactType"] == "presentation"
             and isinstance(ref, str) and ref.strip())
    return ref


def _run(item, page, ref):
    result, _ = _response(item)
    meta = result["_meta"]
    session, summary = meta["codex/artifactSession"], meta["codex/artifactSessionRunSummary"]
    artifact = session["artifact"]
    version = artifact["stateVersion"]
    code = item["arguments"]["code"]
    _require(isinstance(code, str) and code.strip())
    target = re.escape("https://chatgpt.com/space/" + page)
    _require(ref and session["ok"] is True and session["schema"] == "openai.artifact-session.result/v1"
             and artifact["kind"] == "presentation" and artifact["ref"] == ref
             and type(version) is int and version >= 0
             and re.fullmatch(target + r"(?:\?account_id=[A-Za-z0-9._~-]+)?", artifact["externalTarget"]["uri"])
             and summary["schema"] == "openai.artifact-session.run-summary/v1")
    finished = _one(summary["runs"])["finished"]
    changed = finished["changed"]
    _require(finished["access"] == "existing" and finished["artifactType"] == "presentation"
             and finished["backing"] == "spaces" and finished["outcome"] == "success"
             and all(finished[k] == "none" for k in ("errorCode", "failureDomain", "failureStage"))
             and type(changed) is bool and finished["committed"] is changed)
    return version, changed, artifact["externalTarget"]["uri"]


def _same_json(left, right):
    # Python equality alone treats booleans as numbers, even inside lists.
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_same_json(v, right[k]) for k, v in left.items())
    if isinstance(left, list):
        return len(left) == len(right) and all(_same_json(a, b) for a, b in zip(left, right))
    return left == right


def _probe(item):
    result, text = _response(item)
    args, data = item["arguments"], result["structuredContent"]
    if item["tool"] == "list_projects":
        _require(args == {"pageSize": 1} and type(args["pageSize"]) is int)
    else:
        _require(item["tool"] == "list_design_systems" and args == {})
    _require(isinstance(data, dict) and "error" not in data and _same_json(_json(text), data))


def native_calls(items, tools, page_id):
    """Validate one actor turn independently. The caller checks root evidence separately."""
    calls, failures = Counter(), Counter()
    edit = "space_slides_edit" in tools
    slides = edit or "space_slides" in tools
    ref = uri = previous = committed = None
    for item in items:
        if not isinstance(item, dict) or item.get("type") != "mcpToolCall":
            continue
        server, tool = item.get("server"), item.get("tool")
        failure = "space_slides"
        try:
            if "stitch" in tools and server == "stitch":
                failure = "stitch"
                _probe(item)
                calls["stitch." + tool] += 1
            elif slides and server == "codex_app" and tool == "connect_spaces_artifact":
                connected = _connect(item, page_id)
                _require(ref is None or ref == connected)
                ref = connected
            elif slides and server == "artifact_session" and tool == "js_reset":
                # A reset breaks the binding. Never bridge an unfinished sequence.
                _require(ref is None or calls["space_slides_readback"]
                         or (committed is None and previous is not None))
                ref = uri = previous = committed = None
            elif slides and server == "artifact_session" and tool == "js":
                version, write, target = _run(item, page_id, ref)
                _require(uri is None or uri == target)
                _require(previous is None or version >= previous)
                uri = target
                if write:
                    _require(edit and not calls["space_slides_commit"] and previous is not None and version > previous)
                    committed = version
                    calls["space_slides_commit"] += 1
                else:
                    _require(committed is None or version == committed)
                    previous = version
                    calls["space_slides_read"] += 1
                    if committed is not None:
                        calls["space_slides_readback"] = 1
        except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
            failures[failure] += 1
    if committed is not None and not calls["space_slides_readback"]:
        failures["space_slides"] += 1
    if failures["space_slides"]:
        calls.pop("space_slides_readback", None)
    return calls, failures
