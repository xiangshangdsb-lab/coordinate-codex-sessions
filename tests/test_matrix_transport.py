"""Keep CI inventories intact across the single environment variable boundary."""
import base64
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import verify_matrix as matrix


class MatrixTransport(unittest.TestCase):
    def test_large_inventory_preserves_all_ids_and_rejects_common_skips(self):
        passed = ["test_group.Contract.test_" + "x" * 100 + str(n) for n in range(1600)]
        reports = {}
        for platform in ("linux", "windows"):
            raw = json.dumps(dict(platform=platform, passed=passed, skipped=["test_extra"]))
            encoded = matrix.pack_report(raw)
            self.assertLess(len(encoded), 100000)
            self.assertEqual(matrix.unpack_report(encoded), raw)
            reports[platform.upper() + "_RESULTS"] = encoded
        with patch.dict(os.environ, reports, clear=True), redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(ValueError, "coverage failed"):
                matrix.check()
            os.environ["WINDOWS_RESULTS"] = matrix.pack_report(json.dumps(
                dict(platform="windows", passed=passed + ["test_extra"], skipped=[])))
            matrix.check()

    def test_small_json_and_corruption(self):
        self.assertEqual(matrix.unpack_report(matrix.pack_report("{}")), "{}")
        self.assertEqual(matrix.pack_report("{}"), "{}")
        packed = matrix.pack_report(" " * 150000)
        for invalid in (packed[:-4], packed + "!!!!", "z1:" + base64.b64encode(
                zlib.compress(b"ok") + b"tail").decode("ascii")):
            with self.assertRaises(ValueError):
                matrix.unpack_report(invalid)
