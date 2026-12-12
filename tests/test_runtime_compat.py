"""Run with the oldest supported Python as well as the default interpreter."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))


class RuntimeCompatibility(unittest.TestCase):
    def test_public_scripts_start_from_a_different_directory(self):
        with tempfile.TemporaryDirectory() as workspace:
            for entry in ("install_codex", "install_dsh", "develop", "auto", "test_cleanup"):
                with self.subTest(entry=entry):
                    proc = subprocess.run(
                        [sys.executable, "-B", "-X", "utf8", SCRIPTS / (entry + ".py"), "--help"],
                        cwd=workspace, capture_output=True, timeout=20,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertIn(b"usage:", proc.stdout.lower())

    def test_legacy_host_keeps_permission_paths_and_wrapper_detection(self):
        import dsh_check
        self.assertTrue(dsh_check.wrapper_name(Path("CMD.exe")))
        self.assertFalse(dsh_check.wrapper_name(Path("python.exe")))

        from peer_permissions import read_turn_context
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"CODEX_HOME": tmp}):
            home = Path(tmp).resolve()
            (home / "sessions").mkdir()
            for path in (home / "sessions" / "sample", home / "sessions-extra"):
                path.write_text(json.dumps({"type": "session_meta", "payload": {"id": "root"}}) + "\n"
                                + json.dumps({"type": "turn_context", "payload": {"turn_id": "turn"}}) + "\n",
                                encoding="utf-8")
                expected = {"turn_id": "turn"} if path.parent == home / "sessions" else None
                self.assertEqual(read_turn_context(path, "root", "turn"), expected)
