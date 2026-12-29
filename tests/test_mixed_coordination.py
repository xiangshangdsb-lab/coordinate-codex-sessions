"""Offline checks only. No performance thresholds on shared CI runners."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import measure_mixed as lab


class MixedCoordination(unittest.TestCase):
    def test_parallel_briefs_keep_all_constraints_with_no_required_paging(self):
        serial, full, grouped = (lab.exercise("long", mode) for mode in ("serial", "full", "batch"))
        for result in serial, full, grouped:
            self.assertEqual((result["outputs"], result["edges"], result["verified"]), (10, 9, 20))
            self.assertEqual(result["candidate"], grouped["candidate"])
            self.assertEqual(result["fetch_bytes"], 0)
            self.assertIsNone(result["tokens"])
        self.assertEqual(serial["batches"], 20)
        self.assertEqual(grouped["batches"], 5)
        self.assertEqual(grouped["wire_bytes"], serial["wire_bytes"])
        self.assertLess(grouped["wire_bytes"], full["wire_bytes"] * .4)

    def test_all_neighbor_reads_and_recovery(self):
        scan = lab.exercise("scan", "batch")
        self.assertEqual(scan["neighbors_read"], 72)
        self.assertGreater(scan["pages"], scan["neighbors_read"])
        self.assertGreater(scan["fetch_bytes"], 0)
        for mode in ("serial", "batch"):
            fault = lab.exercise("recover", mode)
            self.assertEqual(fault["verified"], 34)  # changed 0 -> 4 -> 7 -> 9, two reviews each
            self.assertEqual(fault["restarts"], 1)
            self.assertEqual(fault["acks"], fault["verified"])
            self.assertEqual(fault["candidate"], scan["candidate"])

    def test_low_load_and_two_new_tasks_after_first_eight(self):
        for case, outputs, turns in (("low", 2, 4), ("extend", 10, 20)):
            batch = lab.exercise(case, "batch")
            serial = lab.exercise(case, "serial")
            self.assertEqual(batch["outputs"], outputs)
            self.assertEqual(batch["verified"], turns)
            self.assertEqual(batch["candidate"], serial["candidate"])
            self.assertEqual(batch["wire_bytes"], serial["wire_bytes"])

    def test_appended_wave_survives_partial_delivery_and_rejects_changed_import(self):
        from unittest.mock import patch
        baseline = lab.exercise("extend", "batch")
        restored = lab.exercise("extend_resume", "batch")
        self.assertEqual(restored["candidate"], baseline["candidate"])
        self.assertEqual(restored["wave_turns"], [16, 4])
        self.assertEqual(restored["restarts"], 1)
        self.assertEqual(restored["wire_bytes"], baseline["wire_bytes"])
        self.assertEqual(len(restored["wave_ms"]), 2)
        original = lab.dev.run
        def change(args, root, folder, result):
            if args.resume:
                (root / "t7").write_bytes(b"changed dependency")
            return original(args, root, folder, result)
        with patch.object(lab.dev, "run", change), self.assertRaisesRegex(ValueError, "baseline"):
            lab.exercise("extend_resume", "batch")

    def test_two_task_tail_uses_only_previously_committed_dependencies(self):
        previous = lab.exercise("extend", "batch")
        tail = lab.exercise("tail", "batch")
        self.assertEqual(tail["candidate"], previous["candidate"])
        self.assertEqual(tail["wave_turns"], [4])
        self.assertEqual(tail["outputs"], 2)
        self.assertEqual(tail["edges"], 3)
        self.assertLess(tail["wire_bytes"], previous["wire_bytes"] // 3)
