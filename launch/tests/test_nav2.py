# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Replay the response shape returned by the pilot's Grafana data sources."""
import contextlib
import io
from pathlib import Path
import runpy
import unittest
from unittest.mock import patch

VERIFY = runpy.run_path(str(Path(__file__).resolve().parents[2] / "examples/nav2/pilot_check.py"))["verify"]


class PilotTests(unittest.TestCase):
    def setUp(self):
        self.samples, self.traces = [], []
        for i in range(1, 18):
            delay = 30_000_000 if i == 16 else 500_000
            self.samples.append([delay - 10000, delay + 1000, delay + 4000])
            attrs = {"ros2.invocation": {"stringValue": str(i)},
                     "ros2.timer.start_delay_ns": {"intValue": str(delay)},
                     "ros2.timer.release_to_finish_ns": {"intValue": str(delay + 5000)},
                     "ros2.timer.deadline_ns": {"intValue": "20000000"},
                     "ros2.timer.deadline_missed": {"boolValue": i == 16}}
            span = {"durationNanos": "5000", "attributes": [
                {"key": k, "value": v} for k, v in attrs.items()]}
            self.traces.insert(0, {"spanSet": {"spans": [span]}})
        self.checks = [15, 17]

    def query(self, base, route, **params):
        if route.startswith("tempo"):
            return {"traces": self.traces}
        if route.startswith("loki"):
            return {"data": {"result": [{}]}}
        metric = params["query"].split("{")[0]
        n = 17
        if metric == "ros2_timer_deadline_checks":
            n = self.checks.pop(0)
        elif metric == "ros2_timer_deadline_misses":
            n = 1
        elif metric == "ros2_topic_observed_messages":
            n = 3
        return {"data": {"result": [{"value": [0, str(n)]}]}}

    def verify(self):
        with patch.dict(VERIFY.__globals__, query=self.query), patch("time.sleep"), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            VERIFY("grafana", "example", 0, self.samples)
        return output.getvalue()

    def test_waits_for_final_count_and_checks_injection(self):
        self.assertIn("deadline checks 17", self.verify())
        self.assertFalse(self.checks)

    def test_rejects_wrong_callback_despite_equal_miss_total(self):
        self.samples[15], self.samples[16] = self.samples[16], self.samples[15]
        with self.assertRaisesRegex(RuntimeError, "callback 16"):
            self.verify()

    def test_rejects_finish_before_client_even_within_tolerance(self):
        self.samples[2][2] = 510000
        with self.assertRaisesRegex(RuntimeError, "callback 3"):
            self.verify()

    def test_rejects_duplicate_invocations(self):
        self.traces[0] = self.traces[2]
        with self.assertRaisesRegex(RuntimeError, "duplicate"):
            self.verify()
