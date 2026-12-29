"""V1 public capability discovery. No thread operations or authorization by inference."""
import json
import os
from pathlib import Path
from queue import Empty
import stat
import time

from peer_rpc import PeerRPC, PeerRPCError, _next_cursor
from worker_models import resolve, V1_PRESETS

ADAPTERS = ("auto", "schema", "stdio", "desktop", "cloud")
METHODS = {
    "ClientRequest": ("initialize", "model/list", "permissionProfile/list", "thread/start", "thread/resume",
                      "turn/start", "turn/steer", "turn/interrupt", "mcpServerStatus/list"),
    "ServerNotification": ("thread/started", "turn/started", "turn/completed", "thread/tokenUsage/updated",
                           "item/completed", "model/rerouted"),
    "ServerRequest": ("item/tool/call", "item/tool/requestUserInput", "item/permissions/requestApproval"),
}


def require_transport(adapter):
    """A catalog, Desktop UI or Cloud task cannot silently take the place of a managed root."""
    if adapter not in ("auto", "stdio"):
        raise PeerRPCError("probe_only: this interface cannot dispatch managed roots")
    # This surface exposes neither a delegated root endpoint nor a verified grant.
    # Refuse before spawning the bundled server or trying to discover local state.
    if os.environ.get("CODEX_INTERNAL_ORIGINATOR_OVERRIDE") == "codex_work_desktop":
        raise PeerRPCError("managed_surface_unverified: use --probe-host --schema-dir with exported schemas")


def _schema(directory):
    declared = {}
    for filename, wanted in METHODS.items():
        path = Path(directory) / (filename + ".json")
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or info.st_size > 16 * 1024 * 1024):
            raise ValueError("Invalid schema file")
        doc = json.loads(path.read_bytes())
        variants = doc["oneOf"]
        if not isinstance(variants, list) or not variants:
            raise ValueError("Missing method declarations")
        found = set()
        for variant in variants:
            method = variant["properties"]["method"]
            values = method.get("enum", [method.get("const")])
            if not isinstance(values, list) or not values or not all(isinstance(v, str) for v in values):
                raise ValueError("Invalid method declaration")
            found.update(values)
        declared.update({method: method in found for method in wanted})
    return declared


class CatalogRPC(PeerRPC):
    """Reuse the bounded stdio lifecycle only, with a separate receive path and outbound allowlist."""

    def __init__(self, cwd, *, codex, deadline=None):
        super().__init__(cwd, codex=codex, team_members=True, register_v1_roots=False, deadline=deadline)
        self._cli_options = ()  # No changes to agent, notification, plugin or sandbox settings.

    def __enter__(self):
        require_transport("stdio")
        return super().__enter__()

    def _send(self, message, *, deadline=None):
        if message.get("method") not in ("initialize", "initialized", "model/list", "permissionProfile/list"):
            raise PeerRPCError("Not a catalog request")
        return super()._send(message, deadline=deadline)

    def _receive(self, deadline, operation="Catalog"):
        try:
            msg = self.messages.get(timeout=self._remaining(min(30, deadline - time.monotonic())))
        except Empty as error:
            raise PeerRPCError("Catalog timed out") from error
        if not isinstance(msg, dict):
            raise PeerRPCError("Catalog stream closed")
        if "method" in msg:
            if "id" in msg:
                raise PeerRPCError("Unexpected server request during discovery")
            return  # Never run notification or approval handlers during discovery.
        if (type(msg.get("id")) is not int or msg["id"] != self.request_id or "error" in msg
                or not isinstance(msg.get("result"), dict)):
            raise PeerRPCError("Invalid catalog response")
        self.responses[msg["id"]] = msg


def _rows(rpc, method, **params):
    cursor, seen = None, set()
    for _ in range(32):
        page = rpc._request(method, dict(params, cursor=cursor, limit=100))
        if not isinstance(page, dict) or not isinstance(page.get("data"), list):
            raise ValueError("Invalid catalog")
        for row in page["data"]:
            if not isinstance(row, dict):
                raise ValueError("Invalid catalog entry")
            yield row
        cursor = _next_cursor(page, seen, "catalog")
        if cursor is None:
            return
    raise ValueError("Catalog page limit exceeded")


def _match(rpc, profile):
    matches = set()
    for row in _rows(rpc, "model/list", includeHidden=True):
        if (not isinstance(row["model"], str) or not isinstance(row["id"], str)
                or not isinstance(row["supportedReasoningEfforts"], list)):
            raise ValueError("Invalid model entry")
        efforts = {entry["reasoningEffort"] for entry in row["supportedReasoningEfforts"]}
        if not all(isinstance(item, str) for item in efforts):
            raise ValueError("Invalid model effort")
        if profile["model"] in (row["model"], row["id"]):
            matches.add((row["model"], frozenset(efforts)))
    if len(matches) > 1:
        raise ValueError("Ambiguous model")
    return bool(matches and profile["effort"] in next(iter(matches))[1])


def probe(adapter, workspace, *, schema_dir=None, authorize_local=False, codex="codex", profile=None, timeout=15):
    """Catalog evidence is never an effective coordinator grant or proof of live execution."""
    if adapter == "auto":
        adapter = "schema" if schema_dir else "stdio"
    report = {
        "adapter": adapter, "status": "blocked", "can_dispatch": False, "tokens": None,
        "capabilities": {k: "unknown" for k in (
            "independent_roots", "effective_grant", "model_parity", "tool_parity", "workspace_isolation",
            "bidirectional_ack", "cross_review", "resume", "overlap")},
    }

    def blocked(reason):
        return dict(report, reason=reason)

    if adapter == "schema":
        if not schema_dir or authorize_local:
            return blocked("expected_offline_schema_directory")
        try:
            report["declared"] = _schema(schema_dir)
        except (OSError, KeyError, TypeError, AttributeError, RecursionError, ValueError):
            return blocked("invalid_protocol_schema")
        return dict(report, status="inspected", reason="declarations_only")
    if schema_dir is not None:
        return blocked("incompatible_schema_option")
    if adapter != "stdio":
        return blocked("no_managed_root_endpoint")
    try:
        require_transport(adapter)
    except PeerRPCError:
        return blocked("managed_surface_unverified")
    if not authorize_local:
        return blocked("local_init_not_authorized")
    phase = "initialize"
    try:
        requested = resolve(profile or {}, presets=V1_PRESETS)
        with CatalogRPC(workspace, codex=codex, deadline=time.monotonic() + min(30, timeout)) as rpc:
            phase = "model_catalog"
            report["profile_supported"] = _match(rpc, requested)
            if not report["profile_supported"]:
                return blocked("profile_not_advertised")
            phase = "permission_catalog"
            allowed = 0
            for row in _rows(rpc, "permissionProfile/list", cwd=str(workspace)):
                if type(row.get("allowed")) is not bool or not isinstance(row.get("id"), str):
                    raise ValueError("Invalid permission profile")
                allowed += row["allowed"]
            report["allowed_profile_count"] = allowed
    except (OSError, KeyError, TypeError, AttributeError, RecursionError, ValueError, PeerRPCError):
        return blocked(phase + "_failed")
    return dict(report, status="inspected", reason="catalog_only")
