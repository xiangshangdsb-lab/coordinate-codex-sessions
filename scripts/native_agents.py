"""Run-local native agent evidence. Never retain messages or tool arguments."""
import json
import time
from uuid import UUID

from auto import write_json


def valid(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        return False


class NativeAgents:
    def __init__(self, path, roots):
        self.path, self.roots = path, roots
        self._refresh_queue = None
        self.agents = json.loads(path.read_text(encoding="utf-8"))["agents"] if path.exists() else {}
        if not isinstance(self.agents, dict):
            raise ValueError("Invalid native agent receipt")

    def root(self, thread):
        seen = set()
        while valid(thread) and thread not in self.roots:
            if thread in seen or thread not in self.agents:
                return None
            seen.add(thread)
            thread = self.agents[thread]["parent"]
        if valid(thread) and all(self.agents[key]["root"] == thread for key in seen):
            return thread

    def update(self, parent, child, source, turn, status, item, *, create=False, reopen=False):
        root = self.root(parent)
        if not root or not valid(child) or child in self.roots or child == parent:
            return
        row = self.agents.get(child)
        if row is None:
            if not create:
                return
            row = self.agents[child] = dict(parent=parent, root=root, seen=[], turns=[])
        elif row["parent"] != parent or self.root(child) != root:
            return
        if self._refresh_queue is not None and source != "turn/completed" and status != "pending":
            # A parent history can contain both start and completion. Neither
            # proves the new child's lineage or rules out a deeper branch.
            if "status" in row:
                return
            status = "pending"
        if source == "turn/completed" and (turn == row.get("previous")
                                           or row.get("active", turn) != turn):
            return
        token = [source, item.get("id") or turn, status]
        if token in row["seen"]:
            return
        row["seen"].append(token)
        if source == "turn/completed":
            if turn in row["turns"]:
                return
            row["turns"].append(turn)
        old = row.get("status", "pending")
        if reopen and old != "pending":
            # A parent completion may have supplied no child turn ID.
            row["reopened"] = True
            row["previous"] = row.get("finished")
            row.pop("active", None)
            row.pop("finished", None)
        if source == "turn/completed":
            row["finished"] = turn
        if reopen or old == "pending" or (old == "completed" and status in ("failed", "interrupted")):
            row.update(status=status, source=source, turn=turn)
            if status == "pending" and self._refresh_queue is not None:
                self._refresh_queue.append(child)
        for key in ("model", "reasoningEffort", "agentPath"):
            if isinstance(item.get(key), str):
                row.setdefault(key, item[key])
        write_json(self.path, {"agents": self.agents}, ensure_ascii=True)

    def item(self, parent, turn, item):
        if not isinstance(item, dict) or not self.root(parent):
            return
        kind = item.get("type")
        activity = item.get("kind")
        if kind == "subAgentActivity" and activity in ("started", "interacted", "interrupted", "completed"):
            status = "pending" if activity in ("started", "interacted") else activity
            self.update(parent, item.get("agentThreadId"), kind, turn, status, item,
                        create=activity == "started", reopen=status == "pending")
        elif kind == "collabAgentToolCall" and item.get("senderThreadId", parent) == parent:
            tool = item.get("tool")
            states = item.get("agentsStates") or {}
            targets = item.get("receiverThreadIds") or []
            if not isinstance(states, dict) or not isinstance(targets, list) or item.get("status") != "completed":
                return
            for child in {t for t in targets if valid(t)} | set(states):
                info = states.get(child)
                state = info.get("status") if isinstance(info, dict) else None
                if state == "errored":
                    state = "failed"
                status = state if state in ("completed", "failed", "interrupted", "shutdown") else "pending"
                follow = tool in ("sendInput", "resumeAgent", "followup", "followupTask", "followup_task")
                self.update(parent, child, tool, turn, status, item,
                            create=tool == "spawnAgent" and child in targets,
                            reopen=follow and status == "pending")

    def turn(self, thread, turn):
        if (not isinstance(turn, dict) or turn.get("threadId", thread) != thread
                or not isinstance(turn.get("id"), str) or not self.root(thread)):
            return
        for item in turn.get("items") or []:
            self.item(thread, turn["id"], item)
        if thread in self.roots:
            return
        row = self.agents[thread]
        status = turn.get("status")
        if status in ("completed", "failed", "interrupted"):
            self.update(row["parent"], thread, "turn/completed", turn["id"], status, turn)

    def latest(self, child, turn):
        row = self.agents[child]
        if (not isinstance(turn, dict) or turn.get("threadId", child) != child
                or row["status"] != "pending"):
            return
        tid = turn.get("id")
        if not isinstance(tid, str) or not tid or tid in row["turns"]:
            return
        if row.get("reopened"):
            if turn.get("status") == "inProgress":
                row["active"] = tid
                write_json(self.path, {"agents": self.agents}, ensure_ascii=True)
            elif row.get("active") != tid:
                # Without a baseline, the first terminal result could predate
                # the follow-up. Require a later ID or direct live evidence.
                if not row.get("previous"):
                    row["previous"] = tid
                    write_json(self.path, {"agents": self.agents}, ensure_ascii=True)
                    return
                if tid == row["previous"] or row.get("active"):
                    return
        self.turn(child, turn)

    def refresh(self, rpc, deadline):
        """Inspect pending histories without resuming a thread or taking its writer lock."""
        pending = [key for key, row in self.agents.items() if row["status"] == "pending"]
        self._refresh_queue = pending
        try:
            self._refresh_pending(rpc, deadline, pending)
        finally:
            self._refresh_queue = None

    def _refresh_pending(self, rpc, deadline, pending):
        # Parent links are fixed for a thread. Share verified ancestors only
        # within this pass, so a later refresh still checks the host afresh.
        verified = set()
        inspected = set()
        # update() appends newly pending children as histories are consumed.
        for child in pending:
            if child in inspected or self.agents[child]["status"] != "pending" or not self.root(child):
                continue
            inspected.add(child)
            # Verify each edge against the host, including any intermediates.
            current = child
            while current not in self.roots and current not in verified:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                meta = rpc._request("thread/read", {"threadId": current}, remaining)["thread"]
                parent = self.agents[current]["parent"]
                if meta.get("id") != current or meta.get("parentThreadId") != parent:
                    raise ValueError("The host did not confirm native agent lineage")
                verified.add(current)
                current = parent
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            page = rpc._request("thread/turns/list", {
                "threadId": child, "limit": 1, "itemsView": "full", "sortDirection": "desc",
            }, remaining)
            if page.get("threadId", child) != child:
                raise ValueError("Unexpected native agent thread in history")
            if page.get("data"):
                self.latest(child, page["data"][0])

    def settle(self, rpc, roots, deadline):
        from peer_rpc import PeerRPCError

        end = min(deadline, time.monotonic() + 2)
        while time.monotonic() < end:
            pending = [key for key, row in self.agents.items()
                       if row["status"] == "pending" and self.root(key) in roots]
            if not pending or time.monotonic() >= end:
                return
            try:
                rpc._receive(end, poll=True)
                # Consume the current burst before polling history. Bound the
                # drain so continuous notifications cannot starve lookups.
                for _ in range(rpc.messages.qsize()):
                    if not any(self.agents[key]["status"] == "pending" for key in pending):
                        break
                    rpc._receive(end, poll=True)
            except PeerRPCError:
                return
            for key in pending:
                if self.agents[key]["status"] != "pending":
                    continue
                remaining = end - time.monotonic()
                if remaining <= 0:
                    return
                try:
                    page = rpc._request("thread/turns/list", {
                        "threadId": key, "limit": 1, "itemsView": "full", "sortDirection": "desc",
                    }, min(remaining, 0.5))
                except PeerRPCError:
                    continue
                if isinstance(page, dict) and page.get("threadId", key) == key and page.get("data"):
                    self.latest(key, page["data"][0])
            if any(self.agents[key]["status"] == "pending" for key in pending):
                time.sleep(min(0.15, max(0, end - time.monotonic())))
