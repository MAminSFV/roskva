# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
import json
from pathlib import Path
import unittest

from bench import score


class TimingScoreTest(unittest.TestCase):
    def test_missing_release_counts_when_no_callback_can_report_it(self):
        limits = json.loads(Path(__file__).with_name("example-limits.json").read_text())
        limits["periods"] = 3
        raw = {"period_ns": 10000000, "first_release_ns": 10000000, "anchor_error_ns": 25,
               "rows": [[10000000, 10100000, 10200000], [30000000, 30100000, 40500000]],
               "cpu_percent_one_core": 15, "peak_rss_bytes": 100000}
        summary, issues = score(raw, limits)
        self.assertTrue(issues)
        self.assertEqual(summary["missing"], 1)
        self.assertEqual(summary["deadline_misses"], 2)
        self.assertEqual(summary["p99_start_jitter_us"], 100)
        raw["rows"].insert(1, [20000000, 20100000, 20200000])
        raw["rows"][2][-1] = 30200000
        summary, issues = score(raw, limits)
        self.assertEqual(issues, [])
        self.assertEqual(summary["completed_hz"], 100)

    def test_duplicate_and_bad_epoch_prevent_qualification(self):
        limits = json.loads(Path(__file__).with_name("example-limits.json").read_text())
        limits["periods"] = 2
        raw = {"period_ns": 10000000, "first_release_ns": 10000000, "anchor_error_ns": 100,
               "rows": [[9999990, 10000000, 10010000], [9999990, 10000000, 10010000],
                        [20001000, 20100000, 20200000]], "cpu_percent_one_core": 10, "peak_rss_bytes": 1}
        _, issues = score(raw, limits)
        self.assertIn("duplicate or out-of-range release", issues)
        self.assertIn("witness timestamps disagree with the release grid", issues)
