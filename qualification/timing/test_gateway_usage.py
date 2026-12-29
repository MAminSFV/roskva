# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Adversarial snapshots for a cumulative, identity-bound process and NIC measurement."""
import copy
import unittest

from gateway_usage import bracket, check_limits, summarize


def reading(t, count):
    return {"begin_ns": t, "end_ns": t + 5, "errors": [],
            "process": {"identity": {"start_ticks": 10}, "cpu_user": count, "cpu_system": 20,
                        "cpu_units_per_second": 100, "rss_bytes": count + 10},
            "interfaces": {"eth0": {"identity": {"index": 3}, "rx_bytes": count, "rx_packets": count,
                                    "tx_bytes": count, "tx_packets": count}}}


class GatewaySampler(unittest.TestCase):
    def test_delta_and_window(self):
        rows = [reading(t * 10_000_000, t + 1) for t in range(5)]
        w = {"first_release_ns": 10_000_002, "period_ns": 10_000_000, "anchor_error_ns": 1, "rows": []}
        indices = bracket(rows, w, {"periods": 2})
        self.assertEqual((indices["first_sample_index"], indices["last_sample_index"]), (0, 4))
        report, issues = summarize(rows, ["eth0"])
        self.assertFalse(issues)
        self.assertEqual(report["gateway_sampled_peak_rss_bytes"], 15)
        self.assertEqual(report["gateway_cpu_percent_one_core"], 100)
        self.assertEqual(report["interfaces"]["eth0"]["tx_packets"], 4)
        with self.assertRaises(ValueError):
            bracket(rows[:-1], w, {"periods": 2})

    def test_reappearing_pid_reset_and_missing(self):
        clean = [reading(t + 1, t + 1) for t in range(3)]
        breaks = [(("process", "identity", "start_ticks"), 22), (("process", "cpu_user"), 0),
                  (("interfaces", "eth0", "identity", "index"), 33), (("interfaces", "eth0", "tx_bytes"), 0),
                  (("errors",), ["interfaces missing"])]
        for path, value in breaks:
            rows = copy.deepcopy(clean)
            point = rows[1]
            for key in path[:-1]:
                point = point[key]
            point[path[-1]] = value
            with self.subTest(path=path):
                summary, issues = summarize(rows, ["eth0"])
                self.assertIsNone(summary)
                self.assertTrue(issues)

    def test_partial_budget_rejected(self):
        with self.assertRaises(ValueError):
            check_limits({"gateway_cpu_percent_one_core": 20}, ["eth0"])
