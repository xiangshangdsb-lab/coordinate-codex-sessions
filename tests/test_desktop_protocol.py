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

    @unittest.skipUnless(os.name == "nt", "Windows PowerShell module loading")
    def test_sidebar_without_module_autoloading(self):
        shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        command = (
            "$ErrorActionPreference = 'Stop'; $PSModuleAutoLoadingPreference = 'None'; "
            "& $env:CT_SIDEBAR_SCRIPT -RecentsScope; exit $LASTEXITCODE"
        )

        def run_helper(titles):
            return subprocess.run(
                [str(shell), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "RemoteSigned",
                 "-Command", command],
                env=dict(os.environ, CT_SIDEBAR_SCRIPT=str(test_cleanup.SIDEBAR_SCRIPT)),
                input=json.dumps(titles).encode("ascii"), capture_output=True,
                creationflags=subprocess.CREATE_NO_WINDOW, timeout=30,
            )

        empty = run_helper({})
        self.assertEqual(empty.returncode, 0, (empty.stdout, empty.stderr))
        self.assertEqual(json.loads(empty.stdout), {"removed": [], "remaining": []})
        invalid = run_helper({str(uuid4()): "ordinary chat"})
        self.assertNotEqual(invalid.returncode, 0, (invalid.stdout, invalid.stderr))

    @unittest.skipUnless(os.name == "nt", "Windows PowerShell provider")
    def test_offline_sidebar_lists_and_identity(self):
        tests = Path(__file__).resolve().parent
        helper = tests / "fixtures" / "sidebar_cases.ps1"
        source = tests.parent / "scripts" / "desktop_recents.ps1"
        shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        child = subprocess.run(
            [str(shell), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "RemoteSigned",
             "-File", str(helper), "-Source", str(source)],
            capture_output=True, stdin=subprocess.DEVNULL, timeout=40,
        )
        self.assertEqual(child.returncode, 0, (child.stdout, child.stderr))
        results = json.loads(child.stdout)
        self.assertEqual(len({case["case"] for case in results}), 150)
        self.assertTrue(all(case["pass"] for case in results))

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
