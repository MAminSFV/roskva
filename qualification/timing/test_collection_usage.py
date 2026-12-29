# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
from threading import Condition
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from collection_usage import CollectionUsage, enable_traffic_counts, note_request


class UsageTest(unittest.TestCase):
    def setUp(self):
        self.gateway = SimpleNamespace(changed=Condition())
        enable_traffic_counts(self.gateway)

    def test_only_window_traffic_and_process_delta_are_counted(self):
        note_request(self.gateway, "/v1/logs", 300)
        with patch("collection_usage.process_reading", side_effect=[(1.5, 2000), (1.75, 3000)]):
            with CollectionUsage({"agent": 11}, self.gateway, 60) as usage:
                for n in (40, 60):
                    note_request(self.gateway, "/v1/metrics", n)
        result = usage.report()
        self.assertEqual(result["processes"]["agent"]["cpu_seconds"], 0.25)
        self.assertEqual(result["processes"]["agent"]["sampled_peak_rss_bytes"], 3000)
        self.assertEqual(result["otlp_request_body_bytes"], {"/v1/metrics": 100})
        self.assertEqual(result["otlp_requests"], {"/v1/metrics": 2})

    def test_lost_process_is_reported_as_unavailable(self):
        with patch("collection_usage.process_reading", side_effect=[(0, 4000), ProcessLookupError()]):
            with CollectionUsage({"observer": 12}, self.gateway, 60) as usage:
                pass
        self.assertIn("unavailable", usage.report()["processes"]["observer"])
