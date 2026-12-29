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


_json = json.JSONDecoder(object_pairs_hook=_unique, parse_constant=_invalid_constant).decode
_TARGET = re.compile(r"https://chatgpt\.com/space/(page_[0-9a-f]{32})(?:\?account_id=[A-Za-z0-9._~-]+)?")


def _one(rows):
    _require(isinstance(rows, list) and len(rows) == 1)
    return rows[0]


def _no_error(data):
    _require(data.get("error") is None and data.get("isError", False) is False
             and data.get("ok", True) is True and data.get("success", True) is True)


def _result(item):
    result = item["result"]
    _require(item.get("status") == "completed" and item.get("error") is None)
    _no_error(result)
    return result


def _response(item):
    result = _result(item)
    block = _one(result["content"])
    _require(block["type"] == "text" and isinstance(block["text"], str))
    return result, block["text"]


def _connect(item, page):
    _, text = _response(item)
    data = _json(text)
    meta, session = data["metadata"], data["artifact_session"]
    _no_error(data)
    _no_error(session)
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
    _no_error(session)
    _no_error(summary)
    uri = artifact["externalTarget"]["uri"]
    target = _TARGET.fullmatch(uri)
    _require(ref and session["ok"] is True and session["schema"] == "openai.artifact-session.result/v1"
             and artifact["kind"] == "presentation" and artifact["ref"] == ref
             and type(version) is int and version >= 0
             and target and target[1] == page
             and summary["schema"] == "openai.artifact-session.run-summary/v1")
    finished = _one(summary["runs"])["finished"]
    _no_error(finished)
    changed = finished["changed"]
    _require(finished["access"] == "existing" and finished["artifactType"] == "presentation"
             and finished["backing"] == "spaces" and finished["outcome"] == "success"
             and all(finished[k] == "none" for k in ("errorCode", "failureDomain", "failureStage"))
             and type(changed) is bool and finished["committed"] is changed)
    return version, changed, uri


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
    _require(isinstance(data, dict) and "error" not in data)
    _no_error(data)
    if item["tool"] == "list_projects":
        _require(args == {"pageSize": 1} and type(args["pageSize"]) is int)
        _require("designSystems" not in data and "design_systems" not in data)
        rows = data.get("projects", [])
    else:
        _require(item["tool"] == "list_design_systems" and args == {})
        _require("projects" not in data and not ("designSystems" in data and "design_systems" in data))
        rows = data.get("designSystems", data.get("design_systems", []))
    # Empty accounts may omit the repeated field entirely.
    _require(isinstance(rows, list) and all(isinstance(row, dict) for row in rows))
    _require(_same_json(_json(text), data))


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
                # A fresh binding can have its own version, but the actor's
                # assigned target (including account) stays fixed for the turn.
                _result(item)
                _require(ref is None or calls["space_slides_readback"]
                         or (committed is None and previous is not None))
                ref = previous = committed = None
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
