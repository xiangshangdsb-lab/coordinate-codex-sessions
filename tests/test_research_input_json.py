"""Malformed CLI JSON returns a receipt before allocating a research run."""

from contextlib import nullcontext
import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from nested_inputs import invalid_arrays

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import auto


class ResearchInputJSON(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)
        self.runs = self.path / "runs"

    def check_input_error(self, arguments, expected, *, stdin=None):
        for team in (False, True):
            with self.subTest(team_members=team, expected=expected):
                stream = (patch.object(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(stdin)))
                          if stdin is not None else nullcontext())
                with stream, patch("peer_rpc.PeerRPC") as transport:
                    code, receipt = auto.main([*arguments, "--runs-root", str(self.runs)], team_members=team)
                self.assertEqual(code, 1)
                self.assertEqual(receipt["status"], "error")
                self.assertIn(expected, receipt["message"])
                self.assertIsNone(receipt["run_dir"])
                transport.assert_not_called()
                self.assertFalse(self.runs.exists())

    def test_deep_plan_file_returns_an_input_error(self):
        path = self.path / "input.json"
        for raw, expected in invalid_arrays("Plan must be a JSON object"):
            path.write_text(raw, encoding="utf-8")
            self.check_input_error(["--plan", str(path)], expected)

    def test_deep_stdin_plan_returns_an_input_error(self):
        for raw, expected in invalid_arrays("Plan must be a JSON object"):
            self.check_input_error(["--plan", "-"], expected, stdin=raw.encode("utf-8"))

    def test_deep_peer_profiles_return_an_input_error(self):
        for raw, expected in invalid_arrays("Provide one profile per research peer"):
            self.check_input_error(["--goal", "Check", "--workspace", str(self.path),
                                    "--peer-profiles", raw], expected)

    def test_large_shallow_json_with_bom_keeps_all_content(self):
        value = {"evidence": "证据\n" * 60_000, "items": [0, True, None, {"kept": "unchanged"}]}
        path = self.path / "large.json"
        path.write_text("\ufeff" + json.dumps(value, ensure_ascii=False), encoding="utf-8")
        self.assertEqual(auto.load(path), value)

    def test_file_read_recursion_is_not_mislabeled_as_json_input(self):
        with patch.object(Path, "read_text", side_effect=RecursionError("File reader failed before parsing")):
            with self.assertRaisesRegex(RecursionError, "File reader failed before parsing"):
                auto.load(self.path / "input.json")


if __name__ == "__main__":
    unittest.main()
