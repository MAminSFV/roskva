# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
import unittest

from callable_audit import audit


class CallableAuditTest(unittest.TestCase):
    def setUp(self):
        self.wheel = {"rows": [[8, 100, 400]], "outside_window_rows": []}
        self.edges = {"pid": 57, "events": [["entry", 80, 1081, 82], ["return", 430, 1431, 432]],
                      "ros_anchors_before": [[10, 11, 12]], "ros_anchors_after": [[500, 501, 502]]}
        self.spans = [{"invocation": 1, "process": "57-trial", "runtime": "rclpy", "outcome": "ok",
                       "duration_ns": 366, "start": 1074, "end": 1440}]

    def test_partitions_excess_using_monotonic_clocks(self):
        result = audit(self.wheel, self.edges, self.spans, 65, 25)
        row, = result["rows"]
        self.assertEqual(result["duration_outliers"], [])
        self.assertEqual(result["body_outliers"], [1])
        self.assertEqual([row["entry_to_body_ns"], row["body_to_return_ns"], row["provider_minus_python_ns"]],
                         [20, 30, 16])
        self.assertEqual(row["entry_minus_span_start_bounds_ns"], [5, 7])
        self.assertEqual(row["span_end_minus_return_bounds_ns"], [9, 11])

    def test_body_length_span_can_hide_a_wrong_invocation(self):
        self.spans[0].update(duration_ns=300, end=1374)
        result = audit(self.wheel, self.edges, self.spans, 49, 25)
        self.assertEqual(result["duration_outliers"], [1])
        self.assertEqual(result["body_outliers"], [])

    def test_wall_clock_step_preserves_monotonic_evidence(self):
        self.edges["events"][1][2] += 400
        result = audit(self.wheel, self.edges, self.spans, 65, 25)
        self.assertEqual(result["unix_placement_unavailable"], [1])
        self.assertEqual(result["rows"][0]["provider_minus_body_ns"], 66)

    def test_rejects_unmatched_interpreter_event(self):
        self.edges["events"].pop()
        with self.assertRaises(ValueError):
            audit(self.wheel, self.edges, None, 65, 25)

    def test_rejects_incomparable_steady_clocks(self):
        self.edges["ros_anchors_after"] = [[500, 600, 502]]
        with self.assertRaises(ValueError):
            audit(self.wheel, self.edges, self.spans, 65, 25)
