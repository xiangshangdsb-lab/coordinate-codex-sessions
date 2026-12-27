"""Carry the coordinator's observed Codex or DSH grant into peer requests."""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import json
import os
import re
from pathlib import Path
import sqlite3
from uuid import UUID

from peer_interaction import same_json


_MODES = {"danger-full-access": "dangerFullAccess", "read-only": "readOnly",
          "workspace-write": "workspaceWrite", "external-sandbox": "externalSandbox"}
_LEGACY_MODES = {value: key for key, value in _MODES.items()}
_PROFILES = {":danger-full-access": "danger-full-access", ":read-only": "read-only", ":workspace": "workspace-write"}
_SANDBOX_KEYS = {"network_access": "networkAccess", "writable_roots": "writableRoots",
                 "exclude_tmpdir_env_var": "excludeTmpdirEnvVar", "exclude_slash_tmp": "excludeSlashTmp"}
_SANDBOX_DEFAULTS = {
    "workspaceWrite": {"writableRoots": [], "networkAccess": False,
                       "excludeTmpdirEnvVar": False, "excludeSlashTmp": False},
    "readOnly": {"networkAccess": False},
    "externalSandbox": {"networkAccess": "restricted"},
}


def _native_path(value):
    path = os.fspath(value)
    if os.name == "nt" and path.startswith("\\\\?\\"):
        # Cold resume may return a verbatim Windows path for the same rollout.
        path = "\\\\" + path[8:] if path.startswith("\\\\?\\UNC\\") else path[4:]
    return Path(path)


def _home():
    return _native_path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()


def _profile_id(active):
    return active.get("id") if isinstance(active, dict) else None


def _sandbox(value):
    policy = {}
    for key, item in value.items():
        key = _SANDBOX_KEYS.get(key, key)
        if key in policy and not same_json(policy[key], item):
            raise ValueError(f"Conflicting sandbox aliases for {key}")
        policy[key] = _MODES.get(item, item) if key == "type" else item
    return policy


def _reported_sandbox(value):
    """Normalize the protocol's omitted defaults without expanding a partial request."""
    if not isinstance(value, dict) or not isinstance(value.get("type"), str):
        raise ValueError("Codex did not confirm an effective sandbox object and type")
    sandbox = _sandbox(value)
    return {**_SANDBOX_DEFAULTS.get(sandbox["type"], {}), **sandbox}


def _roots(paths):
    if not isinstance(paths, list) or any(not isinstance(path, str) for path in paths):
        raise ValueError("Codex did not confirm the requested writableRoots")
    return {os.path.normcase(os.path.normpath(path)) for path in paths}


def _check_policy(required, reported):
    for key, value in required.items():
        granted = reported.get(key)
        matches = (_roots(value) == _roots(granted) if key == "writableRoots"
                   else same_json(value, granted))
        if key not in reported or not matches:
            raise ValueError(f"Codex did not confirm the requested {key}")


def _disabled_plugins(context):
    if "disabled_plugin_ids" not in context:
        return None
    plugins = context["disabled_plugin_ids"]
    if not isinstance(plugins, list) or not all(isinstance(item, str) for item in plugins):
        raise ValueError("disabled_plugin_ids must be an array of strings")
    return plugins


def _reviewer(value):
    return "auto_review" if value == "guardian_subagent" else value or "user"


def read_turn_context(file, thread_id, turn_id=None, *, usage_records=None):
    """Read settings for one session and optionally exact-turn response counters."""
    if not file:
        return None
    reported = _native_path(file)
    if not reported.is_absolute():
        return None
    path, home = reported.resolve(), _home()
    session_roots = (home / "sessions", home / "archived_sessions")
    if not any(path == root or root in path.parents for root in session_roots):
        return None
    found = None
    with path.open(encoding="utf-8") as stream:
        try:
            first = json.loads(stream.readline())
        except (json.JSONDecodeError, RecursionError):
            return None  # The rollout header may not have been flushed yet.
        if (not isinstance(first, dict) or first.get("type") != "session_meta"
                or not isinstance(first.get("payload"), dict) or first["payload"].get("id") != thread_id):
            return None
        for line in stream:
            if usage_records is not None:
                usage_records.read_line(line)
            if '"turn_context"' not in line:
                continue
            try:
                event = json.loads(line)
            except RecursionError as exc:
                raise ValueError("The turn context is nested too deeply") from exc
            except json.JSONDecodeError:
                continue  # A writer may be appending the final line.
            if isinstance(event, dict) and event.get("type") == "turn_context":
                context = event.get("payload")
                if not isinstance(context, dict):
                    raise ValueError("Malformed turn_context in the peer rollout")
                if turn_id is None or context.get("turn_id") == turn_id:
                    found = context
    return found


def _current_context():
    thread_id = os.environ.get("CODEX_THREAD_ID")
    if not thread_id:
        return None
    try:
        thread_id = str(UUID(thread_id))
        database = _native_path(os.environ.get("CODEX_SQLITE_HOME") or _home()) / "state_5.sqlite"
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.5)) as db:
            row = db.execute("SELECT rollout_path FROM threads WHERE id = ?", (thread_id,)).fetchone()
        return read_turn_context(row[0], thread_id) if row else None
    except (OSError, ValueError, sqlite3.Error):
        return None


@dataclass(frozen=True)
class PermissionGrant:
    profile: str | None
    mode: str | None
    sandbox: dict
    approval_policy: object
    reviewer: str
    source: str
    disabled_plugins: list | None = None
    runtime_roots: tuple = ()

    def parameters(self, *, turn=False):
        params = {"approvalPolicy": self.approval_policy, "approvalsReviewer": self.reviewer}
        if self.profile:
            params["permissions"] = self.profile
        elif turn:
            params["sandboxPolicy"] = self.sandbox
        else:
            params["sandbox"] = self.mode
        if self.runtime_roots:
            params["runtimeWorkspaceRoots"] = list(self.runtime_roots)
        if turn and self.disabled_plugins is not None:
            params["disabledPluginIds"] = self.disabled_plugins
        return params

    def verify(self, result):
        primary, alias = result.get("sandbox"), result.get("sandboxPolicy")
        sandbox = _reported_sandbox(primary if primary is not None else alias)
        if primary is not None and alias is not None:
            other = _reported_sandbox(alias)
            if sandbox.keys() != other.keys():
                raise ValueError("Conflicting sandbox and sandboxPolicy fields")
            _check_policy(sandbox, other)
        expected, actual = self.sandbox.get("type"), sandbox["type"]
        if (expected and expected != actual) or actual not in _MODES.values():
            raise ValueError(f"Expected {expected or 'an effective sandbox'}; Codex reported {actual or 'unknown'}")
        policy = self.sandbox
        if self.source == "coordinator_turn":
            policy = {**_SANDBOX_DEFAULTS.get(actual, {}), **policy}
        _check_policy(policy, sandbox)
        profile = _profile_id(result.get("activePermissionProfile"))
        if self.profile and profile != self.profile:
            raise ValueError(f"Expected permission profile {self.profile}; Codex reported {profile or 'unknown'}")
        reviewer = result.get("approvalsReviewer")
        if not same_json(result.get("approvalPolicy"), self.approval_policy) or reviewer is None:
            raise ValueError("Codex did not confirm the coordinator's approval policy and reviewer")
        if not isinstance(reviewer, str) or not reviewer or _reviewer(reviewer) != self.reviewer:
            raise ValueError("Codex did not confirm the coordinator's approval reviewer")
        return sandbox

    def verify_turn(self, path, root, turn_id, *, usage_records=None):
        try:
            context = read_turn_context(path, root, turn_id, usage_records=usage_records)
        except FileNotFoundError:
            return False
        if not context:
            return False
        self.verify({"sandbox": context.get("sandbox_policy"), "approvalPolicy": context.get("approval_policy"),
                     "approvalsReviewer": context.get("approvals_reviewer"),
                     "activePermissionProfile": context.get("active_permission_profile")})
        plugins = _disabled_plugins(context)
        if self.disabled_plugins is not None and sorted(plugins or []) != sorted(self.disabled_plugins):
            raise ValueError("Codex did not confirm the coordinator's disabled plugins for the turn")
        return True


def desktop_tool_config(grant, request, cwd):
    """Restrict the bundled desktop server to tools observed in this parent."""
    disabled = getattr(grant, "disabled_plugins", None)
    raw = os.environ.get("CODEX_TEAM_PARENT_TOOLS", "")
    if (getattr(grant, "source", None) != "coordinator_turn" or not isinstance(disabled, list)
            or os.environ.get("CODEX_INTERNAL_ORIGINATOR_OVERRIDE") != "Codex Desktop"
            or not os.environ.get("CODEX_APP_TOOLS_PIPE_PATH", "").strip()
            or not raw or len(raw) > 32768):
        return {}
    try:
        UUID(os.environ.get("CODEX_THREAD_ID", ""))
        tools = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    permission = "permissions__request_permissions"
    if not isinstance(tools, list) or not tools or not all(
            isinstance(tool, str) and (tool == permission or re.fullmatch(r"mcp__codex_app__[a-z0-9_]+", tool))
            for tool in tools):
        return {}

    reply = request("config/read", {"cwd": str(cwd)})
    config = reply.get("config") if isinstance(reply, dict) else None
    if not isinstance(config, dict):
        return {}
    delta = {}
    features = config.get("features", {})
    if not isinstance(features, dict):
        return {}
    if permission in tools and features.get("request_permissions_tool", True) is True:
        delta["features"] = {"request_permissions_tool": True}

    plugin_id = "codex-app-tools@openai-bundled"
    servers = config.get("mcp_servers", {})
    plugins = config.get("plugins", {})
    if (features.get("plugins", True) is not True
            or plugin_id in disabled or "codex-app-tools" in disabled
            or not isinstance(servers, dict) or "codex_app" in servers or not isinstance(plugins, dict)):
        return delta
    plugin = plugins.get(plugin_id)
    if not isinstance(plugin, dict) or plugin.get("enabled") is not True:
        return delta
    bundled = plugin.get("mcp_servers", {})
    server = bundled.get("codex_app", {}) if isinstance(bundled, dict) else None
    if (not isinstance(server, dict) or server.get("enabled", True) is not True
            or server.keys() - {"enabled", "enabled_tools", "disabled_tools",
                                "default_tools_approval_mode", "tools"}):
        return delta
    names = {tool[len("mcp__codex_app__"):] for tool in tools if tool != permission}
    for key in ("enabled_tools", "disabled_tools"):
        if key not in server:
            continue
        values = server[key]
        if not isinstance(values, list) or not all(isinstance(item, str) for item in values):
            return delta
        if key == "enabled_tools":
            names.intersection_update(values)
        else:
            names.difference_update(values)
    if names:
        override = {"enabled": True, "enabled_tools": sorted(names)}
        delta["plugins"] = {plugin_id: {"mcp_servers": {"codex_app": override}}}
    return delta


def effective_grant(request, cwd, host_mode, deadline, bounded_io):
    context = None if host_mode is not None else bounded_io(_current_context, deadline, "Reading coordinator permissions")
    marker = os.environ.get("CODEX_PERMISSION_PROFILE")
    if context is not None:
        sandbox = context.get("sandbox_policy")
        profile = _profile_id(context.get("active_permission_profile"))
        approval = context.get("approval_policy")
        if not isinstance(sandbox, dict) or approval is None:
            raise ValueError("The current coordinator turn does not expose its effective permissions")
        mode = sandbox.get("type")
        if mode not in _MODES or (mode == "external-sandbox" and not profile):
            raise ValueError(f"Cannot transfer the coordinator's sandbox mode {mode}")
        if marker and profile and marker != profile:
            raise ValueError("The coordinator's live permission profile differs from the persisted turn")
        # With :workspace the server treats cwd as implicit. Replacing the
        # runtime roots with only the extras also drops the default temp grants.
        policy = _sandbox(sandbox)
        roots = ()
        if profile == ":workspace" and mode == "workspace-write" and policy.get("writableRoots"):
            roots = tuple(dict.fromkeys([str(cwd), *policy["writableRoots"]]))
        return PermissionGrant(profile, mode, policy, approval, _reviewer(context.get("approvals_reviewer")),
                               "coordinator_turn", _disabled_plugins(context), roots)
    if host_mode is None and os.environ.get("CODEX_THREAD_ID"):
        raise ValueError("Cannot verify the current coordinator turn's effective permissions")

    config = request("config/read", {"cwd": str(cwd)})["config"]
    if host_mode is not None and host_mode not in {"read-only", "workspace-write", "danger-full-access"}:
        raise ValueError(f"The DSH chat has an unsupported sandbox mode {host_mode}")
    profile = config.get("default_permissions") if host_mode is None else None
    mode = host_mode or config.get("sandbox_mode") or _PROFILES.get(profile)
    if mode is None:
        # Custom profiles and implicit defaults need an observed sandbox.
        # A non-persistent, turnless probe observes the effective workspace default.
        actual = request("thread/start", {"cwd": str(cwd), "ephemeral": True})
        sandbox = _sandbox(actual.get("sandbox") or {})
        mode = _LEGACY_MODES.get(sandbox.get("type"))
        active_profile = _profile_id(actual.get("activePermissionProfile"))
        approval = actual.get("approvalPolicy")
        if actual.get("thread", {}).get("ephemeral") is not True or not mode or approval is None:
            raise ValueError("Codex did not expose the default permissions for this standalone workspace")
        if mode == "external-sandbox" and not active_profile:
            raise ValueError("Cannot transfer the standalone external sandbox without a named profile")
        if profile is not None:
            grant = PermissionGrant(profile, mode, sandbox, config.get("approval_policy") or approval,
                                    _reviewer(config.get("approvals_reviewer") or actual.get("approvalsReviewer")),
                                    "project_config")
            grant.verify(actual)
            return grant
        return PermissionGrant(active_profile, mode, sandbox, approval, _reviewer(actual.get("approvalsReviewer")),
                               "standalone_defaults")
    if mode is not None and mode not in {"read-only", "workspace-write", "danger-full-access"}:
        raise ValueError(f"Cannot transfer the effective workspace sandbox mode {mode}")
    if mode == "danger-full-access":
        profile = profile or ":danger-full-access"
    sandbox = {"type": _MODES[mode]} if mode else {}
    if mode == "workspace-write" and not profile and host_mode is None:
        sandbox.update(_sandbox(config.get("sandbox_workspace_write") or {}))
    if mode == "read-only" and not profile:
        sandbox["networkAccess"] = False
    return PermissionGrant(profile, mode, sandbox, config.get("approval_policy") or "on-request",
                           _reviewer(config.get("approvals_reviewer")), "dsh_chat" if host_mode else "project_config")
