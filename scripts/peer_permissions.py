"""Carry the coordinator's observed Codex or DSH grant into peer requests."""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import json
import os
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
    return {_SANDBOX_KEYS.get(key, key): _MODES.get(item, item) if key == "type" else item
            for key, item in value.items()}


def _reviewer(value):
    return "auto_review" if value == "guardian_subagent" else value or "user"


def read_turn_context(file, thread_id, turn_id=None):
    """Read only settings for the exact persisted session and, when given, turn."""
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
        except json.JSONDecodeError:
            return None  # The rollout header may not have been flushed yet.
        if first.get("type") != "session_meta" or first.get("payload", {}).get("id") != thread_id:
            return None
        for line in stream:
            if '"turn_context"' not in line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue  # A writer may be appending the final line.
            if event.get("type") == "turn_context":
                context = event["payload"]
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
        reported = result.get("sandbox")
        if reported is None:
            reported = result.get("sandboxPolicy")
        if not isinstance(reported, dict) or not isinstance(reported.get("type"), str):
            raise ValueError("Codex did not confirm an effective sandbox object and type")
        sandbox = _sandbox(reported)
        expected, actual = self.sandbox.get("type"), sandbox.get("type")
        if (expected and expected != actual) or actual not in _MODES.values():
            raise ValueError(f"Expected {expected or 'an effective sandbox'}; Codex reported {actual or 'unknown'}")
        for key, required in self.sandbox.items():
            default = [] if key == "writableRoots" else False
            if key == "networkAccess" and actual == "externalSandbox":
                default = "restricted"
            granted = sandbox.get(key, default)
            if key == "writableRoots":
                if not isinstance(granted, list) or any(not isinstance(path, str) for path in granted):
                    raise ValueError("Codex did not confirm the requested writableRoots")
                required = {os.path.normcase(os.path.normpath(path)) for path in required}
                granted = {os.path.normcase(os.path.normpath(path)) for path in granted}
                matches = required == granted
            else:
                matches = same_json(required, granted)
            if not matches:
                raise ValueError(f"Codex did not confirm the requested {key}")
        profile = _profile_id(result.get("activePermissionProfile"))
        if self.profile and profile != self.profile:
            raise ValueError(f"Expected permission profile {self.profile}; Codex reported {profile or 'unknown'}")
        reviewer = result.get("approvalsReviewer")
        if not same_json(result.get("approvalPolicy"), self.approval_policy) or reviewer is None:
            raise ValueError("Codex did not confirm the coordinator's approval policy and reviewer")
        if not isinstance(reviewer, str) or not reviewer or _reviewer(reviewer) != self.reviewer:
            raise ValueError("Codex did not confirm the coordinator's approval reviewer")

    def verify_turn(self, path, root, turn_id):
        try:
            context = read_turn_context(path, root, turn_id)
        except FileNotFoundError:
            return False
        if not context:
            return False
        self.verify({"sandbox": context.get("sandbox_policy"), "approvalPolicy": context.get("approval_policy"),
                     "approvalsReviewer": context.get("approvals_reviewer"),
                     "activePermissionProfile": context.get("active_permission_profile")})
        if self.disabled_plugins is not None and sorted(context.get("disabled_plugin_ids", [])) != sorted(self.disabled_plugins):
            raise ValueError("Codex did not confirm the coordinator's disabled plugins for the turn")
        return True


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
                               "coordinator_turn", context.get("disabled_plugin_ids"), roots)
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
