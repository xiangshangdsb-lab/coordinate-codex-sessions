"""V1 development-only checks for independent root identities."""
from copy import deepcopy
import json
import os
from uuid import UUID

from develop_checkpoint import DispatchHistoryMixin
from host_probe import require_transport
from peer_files import identity
from peer_permissions import _native_path
from peer_rpc import PeerRPC, PeerRPCError, _canonical_uuid
from review_context import REVIEW_TOOL


def workload_size(tasks):
    # Pairing draft items must never relax the large-wave permission checks.
    return sum(len(t["parts"]) if "parts" in t else 1 for t in tasks)


def _indexed_tool():
    tool = deepcopy(REVIEW_TOOL)
    tool["description"] = "Read the task directory, an assignment or a review proposal as JSON text."
    fields = tool["inputSchema"]["properties"]
    fields["sha256"]["description"] = "Use catalog_sha256, index_sha256 or the proposal sha256 as directed."
    fields["offset"]["description"] = "Use 0 for the directory or a neighbor offset for an item, then next_offset until null."
    return tool


class _ProfileReader:
    """Keep only the last matching profile during the existing permission read."""

    def __init__(self, turn, usage_records):
        self.turn = turn
        self.usage_records = usage_records
        self.profile = None

    def read_line(self, line):
        if self.usage_records is not None:
            self.usage_records.read_line(line)
        if '"turn_context"' not in line:
            return
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return  # The shared reader permits an incomplete final line.
        except RecursionError as error:
            raise ValueError("The turn context is nested too deeply") from error
        if isinstance(event, dict) and event.get("type") == "turn_context":
            context = event.get("payload")
            if isinstance(context, dict) and context.get("turn_id") == self.turn:
                self.profile = (context.get("model"), context.get("effort"))


class _ProfileGrant:
    """Delegate the entire grant, adding a check before a successful read can be credited."""

    def __init__(self, grant, profiles):
        self.grant = grant
        self.profiles = profiles

    def __getattr__(self, name):
        return getattr(self.grant, name)

    def verify_turn(self, path, root, turn_id, *, usage_records=None):
        expected = self.profiles.get(root)
        reader = _ProfileReader(turn_id, usage_records)
        if not self.grant.verify_turn(path, root, turn_id, usage_records=reader):
            return False
        if not expected or reader.profile != (expected["model"], expected["effort"]):
            raise ValueError("Unverified development turn model or effort")
        return True


def _child_source(thread):
    source = thread.get("source")
    markers = ("subAgent", "subagent", "sub_agent", "threadSpawn", "thread_spawn")
    path = thread.get("agentPath")
    return (source in markers or (isinstance(source, dict) and any(key in source for key in markers))
            or any(thread.get(key) is not None for key in ("agentNickname", "agentRole", "attachedToThreadId"))
            or (isinstance(path, str) and path.startswith("/root/")))


def _owner():
    try:
        return str(UUID(os.environ.get("CODEX_THREAD_ID", "")))
    except ValueError:
        return None


class DevelopmentRPC(DispatchHistoryMixin, PeerRPC):
    def __enter__(self):
        require_transport("stdio")
        return super().__enter__()

    _stream_methods = PeerRPC._stream_methods | {"model/rerouted"}
    require_root_evidence = False
    indexed_reviews = False

    def _stream_event(self, message):
        # The normal receiver and the final disconnect drain both pass here.
        # A route change is evidence about the actual model, not a new ACK or
        # a terminal event. Wait for its completion and quarantine only that turn.
        if message.get("method") == "model/rerouted" and "id" not in message:
            params = message.get("params")
            if isinstance(params, dict):
                root, turn = params.get("threadId"), params.get("turnId")
                if isinstance(root, str) and root in self.working_roots and isinstance(turn, str):
                    key = root, turn
                    self._rerouted.add(key)
                    if key in self.finished_turns:
                        self._store_finished(key, {"id": turn, "status": "conflict"})
            return True
        return super()._stream_event(message)

    def _conflicting_turn(self, key, params, turn, previous):
        # Match V1 replay checks before a streamed final or snapshot can count.
        # The same hook also sees late duplicates during the transport drain.
        if key in self._rerouted or (turn.get("status") == "completed" and turn.get("error") is not None):
            return True
        return super()._conflicting_turn(key, params, turn, previous)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.root_evidence = {}
        self._rerouted = set()

    def _request(self, method, params, *args, **kwargs):
        # Only V1 wide waves use nonzero starting offsets. Keep the shared
        # transport and the dynamic tools persisted on existing roots intact.
        if method == "thread/start" and self.indexed_reviews and "dynamicTools" in params:
            tools = [_indexed_tool() if t == REVIEW_TOOL else t for t in params["dynamicTools"]]
            params = dict(params, dynamicTools=tools)
        return super()._request(method, params, *args, **kwargs)

    def prepare_wave(self, tasks):
        """Resolve the entire model selection before opening even the first root."""
        self.indexed_reviews = len(tasks) >= 5
        self.require_root_evidence = workload_size(tasks) > 8
        if self.require_root_evidence and not self._managed():
            # An absent coordinator would otherwise allow a standalone permission probe.
            raise PeerRPCError("A Codex coordinator is required for a large development batch")
        profiles = [self._profile(task.get("profile")) for task in tasks]
        if self.require_root_evidence:
            if not all(profiles):
                raise PeerRPCError("Unverified worker profile in a large development batch")
            self._permissions(profiles[0], worker_override=tasks[0].get("profile"))
            if not self._coordinator_grant():
                raise PeerRPCError("Missing coordinator permission or disabled plugin evidence")

    def _managed(self):
        return (_owner() is not None and self.team_members and self.inherit_permissions
                and self.host_mode is None)

    def _coordinator_grant(self):
        plugins = getattr(self.host_permissions, "disabled_plugins", None)
        return (self._managed() and getattr(self.host_permissions, "source", None) == "coordinator_turn"
                and isinstance(plugins, list) and all(isinstance(name, str) for name in plugins))

    def _register_root(self, result, expected=None, profile=None, *, created=False):
        thread = result.get("thread") if isinstance(result, dict) else None
        if not isinstance(thread, dict):
            raise PeerRPCError("Missing development root identity")
        root = _canonical_uuid(thread.get("id"))
        if (root == _owner() or thread.get("threadId", root) != root or result.get("threadId", root) != root
                or thread.get("parentThreadId") is not None or thread.get("forkedFromId") is not None
                or _child_source(thread) or (created and (root in self.roots or thread.get("turns")))):
            raise PeerRPCError("Expected a separate independent development root")

        for row in (thread, result):
            if "cwd" not in row:
                continue
            try:
                path = _native_path(row["cwd"])
                if path != self.cwd or identity(path.stat()) != self.workspace.root:
                    raise ValueError
            except (OSError, TypeError, ValueError) as error:
                raise PeerRPCError("Development root workspace mismatch") from error
        isolation = [row["isolatedDynamicTools"] for row in (result, thread) if "isolatedDynamicTools" in row]
        if any(value is not False for value in isolation):
            raise PeerRPCError("Unexpected isolatedDynamicTools for a development root")
        # ThreadStart can omit isolatedDynamicTools and ThreadResume has no such
        # field. A missing parent is useful only with a known non-agent source.
        source = thread.get("source")
        root_source = source if source in ("cli", "vscode", "exec", "appServer") else None
        coordinator = self._coordinator_grant()
        if self.require_root_evidence and (not coordinator or not profile or "cwd" not in thread
                                           or ("parentThreadId" not in thread and root_source is None)):
            raise PeerRPCError("Incomplete development root evidence for a large batch")

        registered = super()._register_root(result, expected, profile, created=created)
        if self.require_root_evidence and not isinstance(self.host_permissions, _ProfileGrant):
            self.host_permissions = _ProfileGrant(self.host_permissions, self.profiles)
        # Registration only. Never infer that any particular tool actually ran.
        self.root_evidence[root] = {
            "parentless": True if "parentThreadId" in thread else None,
            "root_source": root_source,
            "workspace_match": True if "cwd" in thread else None,
            "coordinator_grant": coordinator,
            "isolated_dynamic_tools": False if isolation else None,
        }
        return registered
