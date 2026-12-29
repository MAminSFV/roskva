# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from dispatch_timing import LIMITS, compare


class DispatchTimingTest(unittest.TestCase):
    def setUp(self):
        self.limits = json.loads(LIMITS.read_text())
        self.rows, self.spans = [], []
        epoch = 1_790_000_000_000_000_000
        for i in range(6):
            steady = 100_000_000 * (i + 1)
            wall = epoch + steady
            elapsed = 18_000_000
            self.rows.append([steady, wall + 5, steady + 10,
                              steady + elapsed - 10, wall + elapsed - 5, steady + elapsed, int(i < 5)])
            self.spans.append({"start": wall - 25, "end": wall + elapsed + 25,
                               "ros2.invocation": str(4 + i), "ros2.process.instance": "wheel-1",
                               "ros2.entity.instance": "sub-1", "ros2.entity": "/wheel/ticks",
                               "name": "ros2.executor.dispatch", "ros2.runtime": "rclcpp",
                               "ros2.kind": "subscription", "ros2.delivery": "intra"})

    def score(self):
        fields = ["steady_resolution_ns=1", "system_resolution_ns=1", "steady_read_p99_ns=20",
                  "anchor_read_p99_ns=60",
                  "boundary_rows=" + "|".join(",".join(map(str, row)) for row in self.rows)]
        return compare(" ".join(fields), self.spans, "intra", self.limits)

    def test_serial_pairing_survives_export_order_and_skipped_callable(self):
        self.spans.reverse()
        result = self.score()
        self.assertEqual(result["verdict"], "pass")
        self.assertEqual([r["callable_count"] for r in result["dispatches"]], [1]*5 + [0])

    def test_plausible_inner_time_does_not_validate_outer_dispatch(self):
        # Both the erroneous 14 ms interval and the real 18 ms interval exceed
        # the old 12 ms callable lower bound. Only the latter brackets dispatch.
        self.spans[2]["end"] = self.spans[2]["start"] + 14_000_000
        result = self.score()
        self.assertEqual(result["verdict"], "fail")
        self.assertIn("step 3: duration exceeds tolerance", result["failures"])

    def test_equal_duration_at_wrong_time_fails_placement(self):
        for key in ("start", "end"):
            self.spans[5][key] += 2_000_000
        result = self.score()
        self.assertEqual(result["verdict"], "fail")
        self.assertIn("step 6: start exceeds tolerance", result["failures"])
        self.assertIn("step 6: end exceeds tolerance", result["failures"])

    def test_clock_step_prevents_placement_but_preserves_duration(self):
        self.rows[-1][4] += 10_000_000
        result = self.score()
        self.assertEqual(result["verdict"], "inconclusive")
        self.assertEqual(set(result["dispatches"][-1]["absolute_error_bounds_ns"]), {"duration"})

    def test_tolerance_overlap_is_inconclusive(self):
        self.spans[5]["end"] = self.spans[5]["start"] + 18_000_000 + self.limits["max_error_ns"]
        result = self.score()
        self.assertEqual(result["verdict"], "inconclusive")
        self.assertIn("step 6: duration error straddles tolerance", result["uncertainties"])

    def test_skipped_callable_still_needs_a_precise_anchor(self):
        self.rows[-1][2] = self.rows[-1][0] + 97_542
        result = self.score()
        self.assertEqual(result["verdict"], "inconclusive")
        self.assertIn("step 6: clock step or insufficient Unix anchor precision", result["uncertainties"])

    def test_skipped_callable_still_requires_a_prompt_return(self):
        self.spans[-1]["end"] = self.rows[-1][4] + 406_919
        result = self.score()
        self.assertEqual(result["verdict"], "fail")
        for field in ("duration", "end"):
            self.assertIn(f"step 6: {field} exceeds tolerance", result["failures"])

    def test_duplicate_and_unwitnessed_dispatches_cannot_pass(self):
        self.spans[4]["ros2.invocation"] = self.spans[0]["ros2.invocation"]
        self.assertEqual(self.score()["verdict"], "fail")
        self.rows.pop()
        self.assertEqual(self.score()["verdict"], "inconclusive")

    def test_wrong_callable_count_fails(self):
        self.rows[-1][-1] = 1
        self.assertIn("step 6: independent callable count 1", self.score()["failures"])


if __name__ == "__main__":
    unittest.main()
