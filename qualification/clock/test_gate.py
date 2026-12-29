# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""An independently witnessed pair and log cannot pass a missing service OTLP path."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from gate import Gate


class ClockReadinessTest(unittest.TestCase):
    def test_witness_and_log_do_not_mask_missing_rejection_counter(self):
        events = [{"service": "/add", "phase": phase, "gid": "test", "sequence": 1, "stamp_ns": 10}
                  for phase in ("request", "response")]
        sample = {"logs": {"marker": {}}, "health": {}, "histogram_counts": {}, "spans": []}
        with tempfile.TemporaryDirectory() as raw, patch("gate.read_receiver", return_value=sample), \
                patch("gate.GATE_SECONDS", 0.02):
            path = Path(raw) / "gate.json"
            gate = Gate(0, path)
            with self.assertRaisesRegex(RuntimeError, "no OTLP"):
                gate.step("/add", 0, "simulated", 1, lambda _attempt, _until: ("marker", events))
            history = json.loads(path.read_bytes())
            self.assertIsNone(history["baseline"])
            self.assertTrue(history["attempts"])
            self.assertTrue(all(not row["ready"] for row in history["attempts"]))
            self.assertEqual(history["attempts"][0]["witnessed"], events)

    def test_observed_service_and_log_are_both_required_for_readiness(self):
        events = [{"service": "/add", "phase": phase, "gid": "a", "sequence": 1, "stamp_ns": 10}
                  for phase in ("request", "response")]
        before = {"logs": {}, "health": {"service_clock": 4}}
        after = {"logs": {"marker": {}}, "health": {"service_clock": 6}}
        with tempfile.TemporaryDirectory() as raw, patch("gate.read_receiver", side_effect=[before, after]):
            gate = Gate(0, Path(raw) / "gate.json")
            gate.step("/add", 0, "simulated", 1, lambda _attempt, _until: ("marker", events))
            self.assertTrue(gate.history["attempts"][0]["ready"])
