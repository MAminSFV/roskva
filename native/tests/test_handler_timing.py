# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from handler_timing import DISPATCH, KINDS, LIMITS, compare


class HandlerTimingTest(unittest.TestCase):
    def setUp(self):
        self.limits = json.loads(LIMITS.read_bytes())
        self.rows, self.spans = {}, []
        epoch = 1_790_000_000_000_000_000
        for batch, (kind, (delivery, entity)) in enumerate(KINDS.items()):
            self.rows[kind] = []
            for i in range(6):
                invocation = 2 * i + batch + 1
                start = 20_000_000 * invocation
                end = start + (4_000_000 if kind == "timer" else 7_000_000)
                self.rows[kind].append([start, epoch + start + 5, start + 10,
                                        end - 10, epoch + end - 5, end, 1])
                self.spans.append({"name": DISPATCH, "ros2.boundary": DISPATCH, "ros2.kind": kind,
                                   "ros2.runtime": "rclcpp", "ros2.process.instance": "42-trial",
                                   "ros2.entity": entity, "ros2.entity.instance": str(batch + 1),
                                   "ros2.invocation": str(invocation), "ros2.delivery": delivery,
                                   "ros2.outcome": "unknown", "start": epoch + start, "end": epoch + end})

    def score(self):
        lines = [f"{kind} pid=42 dispatches=6 callables=6 steady_resolution_ns=1 system_resolution_ns=1 "
                 "steady_read_p99_ns=8 anchor_read_p99_ns=10 boundary_rows=" +
                 "|".join(",".join(map(str, row)) for row in rows) for kind, rows in self.rows.items()]
        return compare("\n".join(lines), self.spans, self.limits)

    def test_matches_both_entities_across_export_batches(self):
        self.spans.reverse()
        self.spans.append({"ros2.kind": "service", "ros2.entity": "/wheel/probe_witness"})
        report = self.score()
        self.assertEqual(report["verdict"], "pass")
        self.assertEqual([len(kind["dispatches"]) for kind in report["kinds"].values()], [6, 6])

    def test_rejects_shifted_service_and_inner_timer(self):
        self.spans[2]["start"] += 3_000_000
        for key in ("start", "end"):
            self.spans[10][key] += 1_000_000
        report = self.score()
        self.assertEqual(report["verdict"], "fail")
        self.assertEqual(set(report["failures"]), {"timer 3: start exceeds tolerance", "timer 3: duration exceeds tolerance",
                                                   "service 5: start exceeds tolerance", "service 5: end exceeds tolerance"})

    def test_rejects_extra_timer_even_if_six_fit(self):
        self.spans.append(dict(self.spans[0], **{"ros2.entity.instance": "other"}))
        self.assertEqual(self.score()["verdict"], "fail")

    def test_rejects_cross_kind_entity_and_duplicate_invocation(self):
        for span in self.spans:
            span["ros2.entity.instance"] = "one-entity"
        self.assertEqual(self.score()["verdict"], "fail")
        for span in self.spans:
            span["ros2.entity.instance"] = span["ros2.kind"]
        self.spans[0]["ros2.invocation"] = self.spans[6]["ros2.invocation"]
        self.assertEqual(self.score()["verdict"], "fail")

    def test_rejects_another_process_even_with_the_same_interval(self):
        for span in self.spans:
            span["ros2.process.instance"] = "123-different"
        self.assertIn("timer: provider process differs from the independent witness", self.score()["failures"])

    def test_ambiguous_wall_placement_retains_monotonic_duration(self):
        self.rows["service"][0][4] += 5_000_000
        report = self.score()
        self.assertEqual(report["verdict"], "inconclusive")
        row = report["kinds"]["service"]["dispatches"][0]
        self.assertEqual(set(row["absolute_error_bounds_ns"]), {"duration"})
