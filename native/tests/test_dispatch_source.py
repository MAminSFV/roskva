# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Exercise source attribution independently of interval placement and span counts."""
import json
from pathlib import Path
import unittest

from dispatch_timing import LIMITS, compare
from workload_process import dispatch_source

# Byte-for-byte copy of the approved Ubuntu 26.04 ARM64 dispatch-timing input.
CONTROL = Path(__file__).resolve().parent / "fixtures/multi-threaded-intra.json"


class DispatchSourceTest(unittest.TestCase):
    def test_another_process_with_identical_intervals(self):
        trial = json.loads(CONTROL.read_bytes())
        wrong = [{**s, "ros2.process.instance": "123-other"} for s in trial["spans"]]
        result = compare(trial["witness"], wrong, trial["delivery"], json.loads(LIMITS.read_bytes()))
        self.assertEqual(result["verdict"], "pass")
        with self.assertRaisesRegex(ValueError, "launched wheel PID"):
            dispatch_source(wrong, 456)

    def test_duplicate_invocation_across_handler_kinds(self):
        service = {"name": "ros2.executor.dispatch", "ros2.boundary": "ros2.executor.dispatch",
                   "ros2.runtime": "rclcpp", "ros2.outcome": "unknown", "ros2.process.instance": "35-890",
                   "ros2.kind": "service", "ros2.invocation": "6"}
        timer = {**service, "ros2.kind": "timer", "ros2.invocation": "7"}
        self.assertEqual(dispatch_source([service, timer], 35)["matched_dispatches"], 2)
        with self.assertRaisesRegex(ValueError, "process-wide"):
            dispatch_source([service, {**timer, "ros2.invocation": "6"}], 35)
