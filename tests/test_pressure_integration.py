"""End-to-end boundaries of the Windows startup guard, including real checkpoint files."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_rpc_fanout as fanout
from develop_checkpoint import Checkpoint
from peer_rpc import PeerRPC, PeerRPCError


class StartupIntegration(unittest.TestCase):
    def test_real_child_counters_are_read_only_and_small_homes_remain_unpaced(self):
        from launch_pressure import gate_for_process
        with tempfile.TemporaryDirectory() as folder, subprocess.Popen(
                [sys.executable, "-I", "-S", "-B", "-c", "import sys; sys.stdin.read()"],
                stdin=subprocess.PIPE, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as child:
            try:
                home = Path(folder).resolve()
                cache = home / "cache" / "remote_plugin_catalog"
                cache.mkdir(parents=True)
                small = cache / "small.json"
                small.write_bytes(b"{}")
                self.assertIsNone(gate_for_process(child, home))
                large = cache / "large.json"
                with large.open("wb") as stream:
                    stream.truncate(65 * 1024 * 1024)
                stamp = large.stat()
                gate = gate_for_process(child, home)
                if os.name == "nt":
                    self.assertIsNotNone(gate)
                    private, physical, commit = gate.sample()
                    self.assertGreater(private, 0)
                    self.assertGreaterEqual(min(physical, commit), 0)
                else:
                    self.assertIsNone(gate)
                self.assertEqual((large.stat().st_size, large.stat().st_mtime_ns),
                                 (stamp.st_size, stamp.st_mtime_ns))
                self.assertIsNone(child.poll())
            finally:
                child.communicate(timeout=10)
            self.assertEqual(child.returncode, 0)

    def test_only_managed_v1_probes_the_server_once_without_changing_its_options(self):
        import launch_pressure
        for options, eligible in (
            (dict(team_members=True, inherit_permissions=True), True),
            (dict(team_members=True, inherit_permissions=True, register_v1_roots=False), False),
            (dict(team_members=True, host_mode="dsh"), False),
            (dict(team_members=True), False), (dict(team_members=False), False),
        ):
            with self.subTest(options=options):
                rpc = PeerRPC(Path.cwd(), codex=sys.executable, **options)
                args = rpc._cli_options
                with patch("peer_rpc.subprocess.Popen") as start, patch("peer_rpc.Thread"), \
                        patch.object(rpc, "_request", return_value={}), patch.object(rpc, "_send"), \
                        patch.object(rpc, "_verify_no_mcp"), patch.object(rpc, "_mcp_overrides", return_value=[]), \
                        patch.object(rpc, "close"), patch.object(launch_pressure, "gate_for_process") as probe:
                    with rpc:
                        if eligible:
                            probe.assert_called_once_with(start.return_value)
                            self.assertIs(rpc.launch_gate, probe.return_value)
                        else:
                            probe.assert_not_called()
                            self.assertIsNone(rpc.launch_gate)
                        self.assertEqual(args, rpc._cli_options)

    def test_pressure_timeout_before_second_send_replays_only_untouched_roots(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder).resolve()
            prompts = {str(i): "review " + str(i) for i in range(3)}
            issued = []
            for resume in (False, True):
                batch = fanout.Fanout()
                self.addCleanup(batch.doCleanups)
                batch.setUp()
                rpc = batch.rpc
                rpc.roots.update(prompts)
                rpc.rollout_paths = {r: r + ".jsonl" for r in prompts}

                def send(message, *, deadline):
                    self.assertEqual(message["method"], "turn/start")
                    root = message["params"]["threadId"]
                    issued.append(root)
                    rpc.messages.put(dict(id=message["id"], result=dict(
                        threadId=root, turn=dict(id="shared-id"))))
                    batch.terminal(int(root))

                def wait(method, deadline, pump):
                    if not resume and issued:
                        pump(deadline)
                        pump(deadline)
                        raise TimeoutError("memory has not recovered")

                rpc._send = send
                rpc.launch_gate = SimpleNamespace(wait=wait)
                cp = Checkpoint(path, {}, resume=resume)
                if not resume:
                    with self.assertRaises(PeerRPCError):
                        cp.run(rpc, prompts, 10, {}, stage="review")
                    entry = json.loads((path / "dispatch.json").read_bytes())["data"]["batches"][0]
                    self.assertEqual(entry["answers"], {"0": "answer-0"})
                    self.assertEqual(entry["sent"], {"0": "shared-id"})
                else:
                    with patch.object(rpc, "find_dispatch_turn", side_effect=AssertionError("already verified")):
                        replies = cp.run(rpc, prompts, 10, {}, stage="review")
                    self.assertEqual(replies, {r: "answer-" + r for r in prompts})
            self.assertEqual(issued, ["0", "1", "2"])
