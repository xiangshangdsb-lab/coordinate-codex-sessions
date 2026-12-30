"""Check an existing thread's live MCP clients before its first team turn."""

import json
import re
import time


def _names(values):
    if not isinstance(values, list) or not all(isinstance(x, str) and x.strip() for x in values):
        raise ValueError("Invalid MCP tool names")
    return set(values)


def expected_servers(config, observed):
    """Intersect observed names with explicit server policy. Never configure a server."""
    servers = config.get("mcp_servers", {}) if isinstance(config, dict) else None
    if not isinstance(servers, dict) or not isinstance(observed, dict):
        raise ValueError("Invalid MCP inventory")
    visible = {key: _names(names) for key, names in observed.items()}
    result, seen = {}, set()
    for name, settings in servers.items():
        key = re.sub(r"[^a-zA-Z0-9_]", "_", name)
        if not visible.get(key):
            continue
        if not isinstance(settings, dict):
            raise ValueError("Invalid MCP server registration")
        if settings.get("enabled", True) is False:
            continue
        if key in seen:
            raise ValueError("Ambiguous MCP server namespace")
        seen.add(key)
        names = visible[key].copy()
        if settings.get("enabled_tools") is not None:
            names &= _names(settings["enabled_tools"])
        if settings.get("disabled_tools") is not None:
            names -= _names(settings["disabled_tools"])
        if names:
            result[name] = names
    return result


def requirements(config, raw):
    try:
        expected = expected_servers(config, json.loads(raw))
    except (ValueError, RecursionError) as exc:
        raise ValueError("Cannot verify the Desktop MCP inventory") from exc
    # Non-OAuth HTTP servers may report notLoggedIn even with a live client.
    # Retain only their names, never the headers or environment variables.
    alternative_auth = {name for name in expected if any(
        config["mcp_servers"][name].get(field) for field in
        ("env_http_headers", "http_headers", "bearer_token_env_var"))}
    return expected, alternative_auth


def _statuses(rpc, pending, deadline):
    # Only bound the number of outstanding catalog replies, not the number
    # of team members. Consume replies in arrival order while servicing input.
    queue = iter(pending)
    outstanding = {}
    more = True
    method = "mcpServerStatus/list"
    while outstanding or more:
        while more and len(outstanding) < 12:
            pair = next(queue, None)
            if pair is None:
                more = False
                break
            if time.monotonic() >= deadline:
                raise ValueError("MCP readiness timed out")
            root, name = pair
            key = rpc._submit(method, {"threadId": root, "serverName": name,
                                       "detail": "toolsAndAuthOnly"}, deadline=deadline)
            outstanding[key] = pair
        if not outstanding:
            break
        ready = outstanding.keys() & rpc.responses.keys()
        if not ready:
            rpc._receive(deadline, method)
            continue
        for key in ready:
            if time.monotonic() >= deadline:
                raise ValueError("MCP readiness timed out")
            root, name = outstanding.pop(key)
            yield root, name, rpc._result(key, method, deadline)


def check_ready(rpc, roots, expected, deadline, *, alternative_auth=(), changed=None, refresh=None):
    """Have several small name-scoped requests in flight, never a global catalog."""
    ordered = sorted(roots)
    pending = [(root, name) for name in expected for root in ordered]
    requested = set(pending)
    while pending:
        if changed is not None:
            changed.difference_update(pending)
        retry = []
        for root, name, page in _statuses(rpc, pending, deadline):
            if changed and (root, name) in changed:
                continue  # response belongs to the old client
            label = f"MCP {name} on {root}"
            rows = page.get("data") if isinstance(page, dict) else None
            if (not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict)
                    or rows[0].get("name") != name or page.get("nextCursor") is not None):
                raise ValueError(f"{label}: no unique registration")
            row = rows[0]
            status = row.get("runtimeStatus")
            if status in ("starting", "notStarted"):
                retry.append((root, name))
                continue
            if status != "connected" or row.get("toolsError") is not None:
                raise ValueError(f"{label}: live connection not confirmed")
            auth = row.get("authStatus")
            if auth not in ("oAuth", "bearerToken", "unsupported") and not (
                    auth == "notLoggedIn" and name in alternative_auth):
                raise ValueError(f"{label}: authentication not confirmed")
            tools = row.get("tools")
            if not isinstance(tools, dict) or not all(
                    isinstance(tools.get(tool), dict) and tools[tool].get("name") == tool
                    for tool in expected[name]):
                raise ValueError(f"{label}: missing required tools")
        if retry:
            rpc._receive(deadline, "MCP readiness", poll=True, wake_at=deadline)
        if refresh is not None:
            refresh()  # include changes already queued behind the last reply
        # Another server can reconnect while its sibling is still being
        # queried. Invalidate only that registration, sharing the same cutoff.
        if changed:
            retry.extend(sorted((changed & requested) - set(retry)))
        pending = retry
