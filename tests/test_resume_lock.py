"""A competing research launcher must leave the active run untouched."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import auto


def resume_in_child(directory):
    program = """
import json, sys
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
import auto
with patch("peer_rpc.PeerRPC", side_effect=RuntimeError("Offline transport guard")) as transport:
    code, receipt = auto.main(["--resume", sys.argv[2]])
    print(json.dumps([code, receipt, transport.call_count]))
"""
    child = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-c", program, str(SCRIPTS), str(directory)],
        cwd=directory, stdin=subprocess.DEVNULL, capture_output=True, timeout=25, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return json.loads(child.stdout)


class ResumeLock(unittest.TestCase):
    def test_busy_resume_preserves_observations_and_progress_across_processes(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp).resolve()
            thread = "88888888-8888-4888-8888-888888888888"
            auto.write_json(directory / "request.json", {
                "format": 1, "goal": "Keep the accepted work", "cwd": str(directory),
                "peers": [{"alias": "a"}, {"alias": "b"}],
            })
            auto.write_json(directory / "progress.json", {"status": "integrating", "owner": "original"})
            auto.write_json(directory / "planner-turn.json", {
                "thread": thread, "marker": f"plan-{directory.name}-1",
            })
            auto.write_json(directory / "summary-turn.json", {
                "thread": thread, "marker": f"coordination-summary-{directory.name}-2",
            })

            def snapshot():
                return {p.name: (p.read_bytes(), p.stat().st_mtime_ns)
                        for p in directory.iterdir() if p.name != "launcher.lock"}

            with auto.run_lock(directory):
                before = snapshot()
                code, receipt, connections = resume_in_child(directory)
                self.assertEqual((code, receipt["status"], connections), (1, "error", 0))
                self.assertIn("Another launcher", receipt["message"])
                self.assertEqual(snapshot(), before)

            # The same request can reach transport as soon as the owner releases the lock.
            code, receipt, connections = resume_in_child(directory)
            self.assertEqual((code, receipt["message"], connections), (1, "Offline transport guard", 1))


if __name__ == "__main__":
    unittest.main()
