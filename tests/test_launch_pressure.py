"""Deterministic V1 launch admission checks, without an App Server."""
from pathlib import Path
import os
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

MIB = 1 << 20
LARGE = 357 * MIB
HEALTHY = (512 * MIB, 8192 * MIB, 16384 * MIB)
LOW_COMMIT = (7400 * MIB, 8192 * MIB, MIB)
METHODS = ("thread/start", "thread/resume", "turn/start")


class LaunchPressure(unittest.TestCase):
    def setUp(self):
        self.t = 100.0
        self.deadline = self.t + 300
        self.reading = HEALTHY
        self.early = 0
        self.polls = 0
        self.steps = 0
        self.reads = []

    def now(self):
        self.steps += 1
        self.assertLess(self.steps, 100000, "clock spin")
        return self.t

    def sample(self):
        self.assertLess(len(self.reads), 10000, "sampling spin")
        self.reads.append(self.reading)
        return self.reading

    def pump(self, wake_at):
        self.assertGreater(wake_at, self.t)
        self.assertLessEqual(wake_at, self.deadline)
        self.polls += 1
        self.assertLess(self.polls, 10000, "polling spin")
        if self.early:
            self.early -= 1  # unrelated message, no clock progress
        else:
            self.t = wake_at

    def gate(self):
        from launch_pressure import PressureGate
        return PressureGate(LARGE, self.sample, now=self.now)

    def test_large_launches_spread_without_any_turn_completions(self):
        for method in METHODS:
            with self.subTest(method=method):
                gate = self.gate()
                admitted = []
                for _ in range(9):
                    gate.wait(method, self.deadline, self.pump)
                    admitted.append(self.t)
                for previous, current in zip(admitted, admitted[1:]):
                    self.assertGreater(current, previous)
                self.assertLess(admitted[-1], self.deadline)

    def test_turn_does_not_pile_onto_a_private_memory_burst_with_free_ram(self):
        gate = self.gate()
        gate.wait("turn/start", self.deadline, self.pump)
        start = self.t
        # Similar to a real spike. There is still RAM and commit available,
        # so a check of free system memory by itself would admit the next turn.
        high = (2100 * MIB, 2800 * MIB, 6000 * MIB)
        self.reading = high
        def step(wake):
            self.pump(wake)
            if self.t >= start + 3.5:
                self.reading = HEALTHY

        gate.wait("turn/start", self.deadline, step)
        self.assertEqual(self.reads[-1], HEALTHY)
        self.assertLess(self.t, start + 5)

    def test_a_brief_dip_between_two_bursts_is_not_a_free_slot(self):
        gate = self.gate()
        gate.wait("turn/start", self.deadline, self.pump)
        start = self.t
        high = (1700 * MIB, 3500 * MIB, 8000 * MIB)
        self.reading = high

        def step(wake):
            self.pump(wake)
            self.reading = HEALTHY if 1.9 <= self.t - start < 2.1 or self.t - start >= 3.4 else high

        gate.wait("turn/start", self.deadline, step)
        self.assertGreaterEqual(self.t - start, 3.4)
        self.assertLess(self.t - start, 5)

    def test_many_independent_turns_can_start_on_a_large_stable_resident_set(self):
        self.reading = (2900 * MIB, 5600 * MIB, 12000 * MIB)
        gate = self.gate()
        begin = self.t
        for _ in range(9):
            gate.wait("turn/start", self.deadline, self.pump)
        self.assertLess(self.t - begin, 30)

    def test_a_pending_launch_accounts_for_a_just_released_workspace_read(self):
        gate = self.gate()
        gate.wait("turn/start", self.deadline, self.pump)
        first = self.t
        releases = []

        def step(wake):
            self.pump(wake)
            if not releases and self.t >= first + 1.74:
                self.assertEqual(gate.reply_delay(("worker", "turn"), first), 0)
                releases.append(self.t)

        gate.wait("turn/start", self.deadline, step)
        self.assertEqual(len(releases), 1)
        self.assertGreaterEqual(self.t - releases[0], 1)
        self.assertLess(self.t - first, 5)

    def test_workspace_delivery_is_bounded_even_under_continuous_io(self):
        gate = self.gate()
        gate.wait("turn/start", self.deadline, self.pump)
        start = self.t
        self.reading = (2000 * MIB, 4000 * MIB, 7000 * MIB)
        for i in range(100):
            delay = gate.reply_delay(("worker", "turn"), start)
            if not delay:
                break
            self.t += delay
        self.assertEqual(delay, 0)
        self.assertLess(self.t - start, 6)
        self.assertGreater(self.t, start)

    def test_setup_waits_for_headroom_before_a_slow_catalog_read_is_visible(self):
        gate = self.gate()
        gate.wait("thread/start", self.deadline, self.pump)
        gate.registered()
        self.reading = (550 * MIB, 150 * MIB, 5200 * MIB)
        begin = self.t

        def step(wake):
            self.pump(wake)
            if self.t >= begin + 3:
                self.reading = HEALTHY

        gate.wait("thread/resume", self.deadline, step)
        self.assertEqual(self.reads[-1], HEALTHY)
        self.assertLess(self.t - begin, 4)

    def test_low_physical_memory_alone_does_not_prevent_setup(self):
        gate = self.gate()
        gate.registered()
        self.reading = (520 * MIB, 150 * MIB, 5200 * MIB)
        begin = self.t
        gate.wait("thread/start", self.deadline, self.pump)
        self.assertLessEqual(self.t - begin, 6.1)

    def test_early_messages_do_not_end_spacing(self):
        gate = self.gate()
        gate.wait("turn/start", self.deadline, self.pump)
        start = self.t
        self.early = 3
        gate.wait("turn/start", self.deadline, self.pump)
        self.assertGreater(self.t, start)
        self.assertEqual(self.early, 0)

    def test_rechecks_commit_before_admitting_after_relief(self):
        gate = self.gate()
        self.reading = LOW_COMMIT
        self.early = 2

        def recover(wake_at):
            self.pump(wake_at)
            if self.polls == 4:
                self.reading = HEALTHY

        gate.wait("thread/resume", self.deadline, recover)
        self.assertIn(LOW_COMMIT, self.reads)
        self.assertEqual(self.reads[-1], HEALTHY)
        self.assertLess(self.t, self.deadline)

    def test_sustained_commit_shortage_times_out_and_gate_is_reusable(self):
        self.reading = LOW_COMMIT
        gate = self.gate()
        start = self.t
        with self.assertRaises(TimeoutError):
            gate.wait("thread/start", self.deadline, self.pump)
        self.assertGreater(self.t, start)
        self.assertLessEqual(self.t, self.deadline)
        self.reading = HEALTHY
        self.deadline = self.t + 300
        gate.wait("thread/start", self.deadline, self.pump)
        self.assertLess(self.t, self.deadline)

    def test_one_transient_cannot_consume_all_commit_headroom(self):
        self.reading = (512 * MIB, 1024 * MIB, 930 * MIB)
        gate = self.gate()
        with self.assertRaises(TimeoutError):
            gate.wait("turn/start", self.t + 2, self.pump)

    def test_lost_sample_cannot_reverse_an_observed_commit_shortage(self):
        self.reading = LOW_COMMIT

        def unavailable(wake_at):
            self.pump(wake_at)
            self.reading = None

        with self.assertRaises(TimeoutError):
            self.gate().wait("thread/start", self.t + 1, unavailable)

    def test_soft_pressure_clears_early_and_does_not_serialize_the_turn(self):
        self.reading = (2300 * MIB, 200 * MIB, 8000 * MIB)
        def relieve(wake_at):
            self.pump(wake_at)
            self.reading = HEALTHY

        before = self.t
        self.gate().wait("turn/start", self.deadline, relieve)
        self.assertGreater(self.t, before)
        self.assertLess(self.t, before + 1)

    def test_short_deadline_cannot_be_extended_by_messages(self):
        self.reading = LOW_COMMIT
        self.deadline = self.t + 0.001
        self.early = 3
        with self.assertRaises(TimeoutError):
            self.gate().wait("turn/start", self.deadline, self.pump)
        self.assertLessEqual(self.t, self.deadline)

    def test_missing_sample_does_not_block_launches(self):
        self.reading = None
        gate = self.gate()
        for method in METHODS:
            gate.wait(method, self.deadline, self.pump)
        self.assertLess(self.t, self.deadline)

    def test_small_home_needs_no_gate(self):
        from launch_pressure import gate_for_process
        with TemporaryDirectory() as directory:
            home = Path(directory)
            (home / "models_cache.json").write_bytes(b"{}")
            self.assertIsNone(gate_for_process(SimpleNamespace(pid=os.getpid()), home=home))
