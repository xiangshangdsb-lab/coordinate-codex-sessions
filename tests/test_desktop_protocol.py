"""No live Desktop or remote calls. Even the Windows child receives no targets."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import develop
import peer_rpc
import test_cleanup


class DesktopProtocol(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows Desktop bridge")
    def test_powershell_empty_batch_and_invalid_target(self):
        self.assertEqual(test_cleanup._sidebar({}), {"removed": [], "remaining": []})
        with self.assertRaises(subprocess.CalledProcessError):
            test_cleanup._sidebar({str(uuid4()): "ordinary chat"})

    def test_registration_keeps_task_id_and_exact_test_marker_on_title_retry(self):
        for label in ("planner", "a" * 64):
            with self.subTest(label=label), TemporaryDirectory() as temp:
                root = str(uuid4())
                marker = f"[CT:{root}] "
                title = develop.worker_title("project" * 7, {"id": label, "title": "校验" * 80, "goal": "check"})
                receipt = {"thread": {"id": root, "sessionId": root, "ephemeral": False}}
                with patch.dict(os.environ, CODEX_HOME=temp, CODEX_TEAM_TEST_RUN=temp), \
                        patch.object(test_cleanup, "record_created", return_value=marker):
                    rpc = peer_rpc.PeerRPC(Path(temp), codex=sys.executable, team_members=True)
                    rejected = peer_rpc._ThreadNameRejected("not yet persisted")
                    with patch.object(rpc, "_request", side_effect=[receipt, rejected, {}]) as send:
                        self.assertEqual(rpc.start_root(title=title), root)
                        saved = json.loads(rpc._pending_title_path(root).read_text(encoding="utf-8"))
                        rpc._retry_pending_title(root)
                    names = [c.args[1]["name"] for c in send.call_args_list if c.args[0] == "thread/name/set"]
                    self.assertEqual(names, [saved["title"]] * 2)
                    self.assertTrue(names[0].startswith(marker))
                    self.assertTrue(names[0].endswith(" [" + label + "]"))
                    self.assertLessEqual(len(names[0]), 120)
                    self.assertFalse(rpc._pending_title_path(root).exists())
