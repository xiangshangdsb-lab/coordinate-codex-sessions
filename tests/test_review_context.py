"""Large neighboring proposals stay available in full without repeating them in every prompt."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import develop
import dsh_work
from peer_rpc import PeerRPC


class ReviewPayloadTests(unittest.TestCase):
    def test_large_patches_are_complete_for_owner_and_fetchable_for_neighbors(self):
        for driver in (develop, dsh_work):
            with self.subTest(edition=driver.__name__), tempfile.TemporaryDirectory() as tmp:
                directory = Path(tmp)
                labels = list("abcd")
                tasks = [{"id": key, "goal": "Change rule", "files": [key + ".txt"]} for key in labels]
                if driver is develop:
                    tasks[0]["read_files"] = ["b.txt"]
                plan = driver.parse_plan({"goal": "Update rules", "tasks": tasks})
                before = {key + ".txt": b"old" for key in labels}
                ids = {key: str(uuid4()) for key in labels}
                replies = {key: {"outcome": "edit", "summary": "Updated " + key, "edits": [
                    {"path": key + ".txt", "before": "old", "after": key * 20000 + "完整"}]} for key in labels}
                rpc = PeerRPC(directory, codex=sys.executable, team_members=True)
                def start(method, params, **options):
                    if method == "thread/name/set":
                        return {}
                    self.assertEqual(method, "thread/start")
                    self.assertIn("review_read", [t["name"] for t in params["dynamicTools"]])
                    tid = next(roots)
                    return {"thread": {"id": tid, "sessionId": tid, "ephemeral": False}}

                def request(tid, sha, offset):
                    return rpc._tool_response({"threadId": tid, "tool": "review_read",
                                               "arguments": {"sha256": sha, "offset": offset}})

                reads = []
                def turns(prompts, timeout, schema):
                    if schema == driver.PROPOSAL:
                        return {ids[key]: json.dumps(replies[key]) for key in labels}
                    for tid, prompt in prompts.items():
                        self.assertLess(len(prompt), 52000)
                        payload = json.loads(prompt[prompt.index('{"team_plan":'):])
                        own = payload["review_assignment"]["id"]
                        self.assertEqual(payload["proposal"], replies[own])
                        others = payload.get("neighbors", payload.get("other_proposals"))
                        self.assertEqual(set(others), set(labels) - {own})
                        rpc.working_roots.add(tid)
                        try:
                            for label, item in others.items():
                                if driver is develop and own == "a" and label == "b":
                                    self.assertEqual(item, replies[label])
                                    continue
                                self.assertTrue(item["truncated"])
                                self.assertEqual(item["paths"], [label + ".txt"])
                                digest = item["sha256"]
                                offset, body = 0, ""
                                while offset is not None:
                                    page = request(tid, digest, offset)
                                    self.assertTrue(page["success"])
                                    data = json.loads(page["contentItems"][0]["text"])
                                    self.assertEqual(data["offset"], len(body))
                                    body += data["text"]
                                    offset = data["next_offset"]
                                self.assertEqual(hashlib.sha256(body.encode()).hexdigest(), digest)
                                self.assertEqual(json.loads(body), replies[label])
                                reads.append((tid, digest))
                        finally:
                            rpc.working_roots.remove(tid)
                    return dict.fromkeys(prompts, json.dumps({"approved": True, "reason": "Verified"}))

                roots = iter(ids.values())
                kwargs = {"project": "sample"} if driver is develop else {}
                with patch.object(rpc, "_request", side_effect=start), patch.object(rpc, "run_turns", side_effect=turns):
                    result = driver.collaborate(rpc, plan, before, directory, time.monotonic() + 10, {}, **kwargs)
                self.assertEqual(len(result), len(tasks))
                tid, digest = reads[0]
                rpc.working_roots.add(tid)
                self.assertFalse(request(tid, digest, 0)["success"], "Expired review data remained available")
