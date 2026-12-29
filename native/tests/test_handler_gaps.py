# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Distinguish dispatch boundary gaps from wall-clock placement errors."""
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from handler_timing import LIMITS, check_schedule, compare
from test_package import scheduled_handlers


class HandlerGapTest(unittest.TestCase):
    def setUp(self):
        self.witness, self.spans = scheduled_handlers()
        self.limits = json.loads(LIMITS.read_bytes())
        self.first = self.spans[0]

    def score_first(self, *failures):
        result = compare(self.witness, self.spans, self.limits)
        self.assertEqual(result["verdict"], "fail" if failures else "pass")
        self.assertEqual(set(result["failures"]), {f"timer 1: {key} exceeds tolerance" for key in failures})
        return result["kinds"]["timer"]["dispatches"][0]

    def test_first_entry_precedes_witness_with_small_exit_gap(self):
        self.first["start"] -= 563_000
        self.first["ros2.timer.start_delay_ns"] -= 563_000
        self.first["end"] += 10_000
        self.first["ros2.timer.release_to_finish_ns"] += 10_000
        self.spans.reverse()
        record = self.score_first("start", "duration")
        # The reset bracket spans ±1 ns and the scorer allows two clock ticks.
        self.assertEqual(record["steady_gap_bounds_ns"],
                         {"entry": [562_997, 563_003], "exit": [9_997, 10_003]})
        with self.assertRaisesRegex(ValueError, "schedule differs"):
            check_schedule(self.witness, self.spans, self.limits)

    def test_exit_only_gap(self):
        self.first["end"] += 500_000
        self.first["ros2.timer.release_to_finish_ns"] += 500_000
        record = self.score_first("end", "duration")
        self.assertEqual(record["steady_gap_bounds_ns"], {"entry": [-3, 3], "exit": [499_997, 500_003]})

    def test_wall_shift_changes_neither_steady_boundary(self):
        self.first["start"] += 563_000
        self.first["end"] += 563_000
        record = self.score_first("start", "end")
        self.assertEqual(record["steady_gap_bounds_ns"], {"entry": [-3, 3], "exit": [-3, 3]})
        self.assertEqual(check_schedule(self.witness, self.spans, self.limits),
                         {"checks": 6, "misses": 1, "max_error_ns": 3})

    def test_inside_interval_keeps_negative_signs(self):
        self.first["start"] += 2_000
        self.first["ros2.timer.start_delay_ns"] += 2_000
        self.first["end"] -= 5_000
        self.first["ros2.timer.release_to_finish_ns"] -= 5_000
        self.assertEqual(self.score_first()["steady_gap_bounds_ns"],
                         {"entry": [-2_003, -1_997], "exit": [-5_003, -4_997]})

    def test_missing_or_inconsistent_schedule_preserves_interval_verdict(self):
        self.first["ros2.timer.start_delay_ns"] += 1
        self.assertNotIn("steady_gap_bounds_ns", self.score_first())
        del self.first["ros2.timer.start_delay_ns"]
        self.assertNotIn("steady_gap_bounds_ns", self.score_first())

    def test_uncertain_reset_does_not_supply_an_entry_estimate(self):
        self.witness = self.witness.replace("reset_after_ns=50000001", "reset_after_ns=50100000")
        self.assertNotIn("steady_gap_bounds_ns", self.score_first())
