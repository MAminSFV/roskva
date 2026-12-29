# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from nested_timing import CALIBRATION, DISPATCH, LIMITS, OUTER_SERVICE, compare


class NestedTimingTests(unittest.TestCase):
    def setUp(self):
        self.limits = json.loads(LIMITS.read_bytes())
        self.witness = {"pid": 42, "calibration": dict.fromkeys(CALIBRATION, 1), "steps": []}
        self.spans = []
        unix = 1_790_000_000_000_000_000
        for step in range(1, 4):
            start = step * 20_000_000
            fault = step == 2
            row = {"step": step, "outer_thread": step, "inner_thread": step,
                   "caught_type": "WheelFault" if fault else "", "caught_message": "nested wheel fault" if fault else "",
                   "reply": f"{step}:caught" if fault else f"{step}:ok"}
            for label, kind, entity, ident, left, right in (
                    ("inner", "timer", "", 1, start + 3_000_000, start + 7_000_000),
                    ("outer", "service", OUTER_SERVICE, 2, start, start + 10_000_000)):
                row[label] = [left, unix + left + 4, left + 8, right - 8, unix + right - 4, right, 1]
                seq = len(self.spans) + 1
                error = fault and label == "inner"
                self.spans.append({"name": DISPATCH, "ros2.boundary": DISPATCH, "ros2.kind": kind,
                                   "ros2.runtime": "rclcpp", "ros2.delivery": "local" if label == "inner" else "rmw",
                                   "ros2.entity": entity, "ros2.entity.instance": str(ident),
                                   "ros2.process.instance": "42-session", "ros2.invocation": str(seq),
                                   "trace_id": f"{seq:032x}", "span_id": f"{seq:016x}", "span_kind": 1,
                                   "status": 2 if error else 0, "ros2.outcome": "error" if error else "unknown",
                                   "start": unix + left, "end": unix + right})
            self.witness["steps"].append(row)

    def score(self):
        return compare(self.witness, self.spans, self.limits, ordinary=False)["verdict"]

    def test_errors_correlate_through_independently_clocked_nesting(self):
        self.spans.reverse()
        self.assertEqual(self.score(), "pass")
        self.assertEqual(compare(self.witness, [], self.limits, ordinary=True)["verdict"], "pass")
        self.assertEqual(compare(self.witness, self.spans, self.limits, ordinary=True)["verdict"], "fail")

    def test_error_at_wrong_boundary(self):
        self.spans[2]["status"], self.spans[3]["status"] = 0, 2
        self.assertEqual(self.score(), "fail")

    def test_enclosing_span_cannot_borrow_inner_times(self):
        self.spans[1].update(start=self.spans[0]["start"], end=self.spans[0]["end"])
        self.assertEqual(self.score(), "fail")

    def test_same_duration_shifted_inside_outer_remains_wrong(self):
        self.spans[4]["start"] += 500_000
        self.spans[4]["end"] += 500_000
        self.assertEqual(self.score(), "fail")

    def test_uncertain_anchoring(self):
        self.witness["steps"][1]["inner"][4] += 2_000_000
        self.assertEqual(self.score(), "inconclusive")

    def test_concurrent_threads_do_not_establish_nested_execution(self):
        self.witness["steps"][1]["inner_thread"] += 1
        self.assertEqual(self.score(), "fail")

    def test_completion_order_matches_unwind(self):
        self.spans[2]["ros2.invocation"], self.spans[3]["ros2.invocation"] = "4", "3"
        self.assertEqual(self.score(), "fail")

    def test_witness_scope_is_required_for_all_three_steps(self):
        self.witness["steps"][2]["inner"][-1] = 0
        self.assertEqual(self.score(), "fail")


if __name__ == "__main__":
    unittest.main()
