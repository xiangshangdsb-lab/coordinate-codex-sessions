"""Exercise workspace tool paging and native assistant RPC costs offline."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from native_agents import NativeAgents
from peer_files import SPEC, handle
from peer_rpc import PeerRPC


class WorkspacePaging(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.directory = Path(scratch.name)

    def test_short_read_uses_character_offsets_and_full_file_digest(self):
        data = "one茶🍵二".encode("utf-16")
        (self.directory / "notes.txt").write_bytes(data)
        args = {"path": "notes.txt", "offset": 3, "limit": 2}
        page = json.loads(handle("workspace_read", args, self.directory))
        self.assertEqual(page["text"], "茶🍵")
        self.assertEqual(page["next_offset"], 5)
        self.assertEqual(page["sha256"], hashlib.sha256(data).hexdigest())
        args["offset"] = page["next_offset"]
        tail = json.loads(handle("workspace_read", args, self.directory))
        self.assertEqual(tail["text"], "二")
        self.assertIsNone(tail["next_offset"])

    def test_short_listing_uses_entry_offsets_and_compact_payloads(self):
        for name in ("b", "a", "C"):
            (self.directory / name).touch()
        args = {"path": ".", "limit": 2}
        raw = handle("workspace_list", args, self.directory)
        page = json.loads(raw)
        self.assertLess(len(raw), len(json.dumps(page)))
        self.assertEqual([entry["name"] for entry in page["entries"]], ["a", "b"])
        self.assertEqual(page["next_offset"], 2)
        args["offset"] = page["next_offset"]
        tail = json.loads(handle("workspace_list", args, self.directory))
        self.assertEqual(tail["entries"], [{"name": "C", "type": "file"}])
        self.assertIsNone(tail["next_offset"])

    def test_default_page_sizes_and_optional_limits_match_tool_schemas(self):
        (self.directory / "notes.txt").write_bytes(b"x" * 16001)
        for index in range(150):
            (self.directory / str(index)).touch()
        for name, path, maximum in (("workspace_read", "notes.txt", 16000), ("workspace_list", ".", 150)):
            page = json.loads(handle(name, {"path": path}, self.directory))
            self.assertEqual(page["next_offset"], maximum)
            schema = next(tool["inputSchema"] for tool in SPEC if tool["name"] == name)
            self.assertEqual(schema["required"], ["path"])
            self.assertEqual(schema["properties"]["limit"]["maximum"], maximum)
            for limit in (None, False, True, -1, 0, 1.5, "1", maximum + 1):
                with self.subTest(name=name, limit=limit), self.assertRaisesRegex(ValueError, "[Ll]imit"):
                    handle(name, {"path": path, "limit": limit}, self.directory)


class NativeAgentEfficiency(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.directory = Path(scratch.name)
        self.root = str(uuid4())
        self.ledger = NativeAgents(self.directory / "native-agents.json", {self.root})

    def spawn(self, parent):
        child = str(uuid4())
        self.ledger.item(parent, "turn", {"type": "subAgentActivity", "kind": "started",
                                          "id": str(uuid4()), "agentThreadId": child})
        return child

    def test_refresh_checks_shared_ancestors_once_and_rechecks_next_time(self):
        parent = self.spawn(self.root)
        children = [self.spawn(parent) for _ in range(3)]
        parents = {child: parent for child in children}
        parents[parent] = self.root
        reads, histories = [], []

        def request(method, params, timeout):
            thread = params["threadId"]
            if method == "thread/read":
                reads.append(thread)
                return {"thread": {"id": thread, "parentThreadId": parents[thread]}}
            self.assertEqual(method, "thread/turns/list")
            histories.append(thread)
            return {"data": []}

        rpc = Mock()
        rpc._request.side_effect = request
        self.ledger.refresh(rpc, time.monotonic() + 5)
        self.assertCountEqual(reads, [parent, *children])
        self.assertCountEqual(histories, [parent, *children])
        parents[parent] = str(uuid4())
        with self.assertRaisesRegex(ValueError, "lineage"):
            self.ledger.refresh(rpc, time.monotonic() + 5)
        self.assertCountEqual(histories, [parent, *children])

    def test_queued_completions_need_no_history_lookup_or_backoff(self):
        children = [self.spawn(self.root) for _ in range(3)]
        rpc = PeerRPC(self.directory, codex=sys.executable, team_members=True,
                      interaction_dir=self.directory / "interactions")
        rpc.roots.add(self.root)
        rpc.messages.put({"id": 1, "result": {"turn": {"id": "root-turn"}}})
        for thread in [self.root, *children]:
            rpc.messages.put({"method": "turn/completed", "params": {
                "threadId": thread, "turn": {
                    "id": "root-turn" if thread == self.root else str(uuid4()), "status": "completed",
                    "items": [{"type": "agentMessage", "phase": "final_answer", "text": "done"}],
                },
            }})
        with patch.object(rpc, "_send") as send, patch("native_agents.time.sleep") as sleep:
            self.assertEqual(rpc.run_turns({self.root: "review"}, timeout=5), {self.root: "done"})
        receipt = NativeAgents(self.ledger.path, {self.root})
        self.assertEqual([receipt.agents[child]["status"] for child in children], ["completed"] * 3)
        self.assertEqual([call.args[0]["method"] for call in send.call_args_list], ["turn/start"])
        sleep.assert_not_called()
