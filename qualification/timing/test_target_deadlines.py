# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""The timer span, deadline counters and independent entry/return witness must agree."""
import base64
from dataclasses import replace
import unittest

try:
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
except ImportError:
    ExportTraceServiceRequest = None
else:
    from target_score import signals, timer_deadlines


@unittest.skipIf(ExportTraceServiceRequest is None, "requires OTLP decoder")
class DeadlineAudit(unittest.TestCase):
    def setUp(self):
        self.witness = {"rows": [[100, 200, 999]], "outside_window_rows": []}
        self.edges = [["entry", 200, 1100, 201], ["return", 1100, 2000, 1101]]
        self.metrics = [("ros2.timer.deadline_" + key, {}, value, 1, 1)
                        for key, value in [("checks", 1), ("misses", 0)]]
        self.request = ExportTraceServiceRequest()
        resource = self.request.resource_spans.add()
        for name in ["ros2.scope", "service.instance.id"]:
            resource.resource.attributes.add(key=name).value.string_value = "trial"
        span = resource.scope_spans.add().spans.add(name="ros2.callback.invoke",
                                                     start_time_unix_nano=1100, end_time_unix_nano=2000)
        for key, value in {"boundary": span.name, "process.instance": "7-abc", "entity": "wheel",
                           "invocation": "1", "runtime": "rclpy", "kind": "timer", "outcome": "ok"}.items():
            span.attributes.add(key="ros2." + key).value.string_value = value
        for key, value in {"start_delay_ns": 100, "release_to_finish_ns": 1000, "deadline_ns": 1000}.items():
            span.attributes.add(key="ros2.timer." + key).value.int_value = value
        self.missed = span.attributes.add(key="ros2.timer.deadline_missed").value
        self.missed.bool_value = False

    def decoded(self):
        row = dict(protobuf_base64=base64.b64encode(self.request.SerializeToString()), status=200,
                   content_type="application/x-protobuf", path="/v1/traces", response_base64="",
                   injected=False, began_ns=1, ended_ns=2)
        _, spans, _, _ = signals([row], {"scope": "trial", "pids": {"wheel": 7}}, current=True)
        return spans[0]

    def check(self, span):
        return timer_deadlines([span], self.metrics, self.witness, self.edges, 1000, [(1, 1)])

    def test_exact_budget_is_on_time(self):
        self.assertEqual(self.check(self.decoded())["checks"], 1)

    def test_wrong_type_is_not_a_false_outcome(self):
        self.missed.string_value = "false"
        with self.assertRaisesRegex(ValueError, "typed timer"):
            self.decoded()

    def test_counter_disagrees_with_correct_span(self):
        self.metrics.pop()
        with self.assertRaisesRegex(ValueError, "counter"):
            self.check(self.decoded())

    def test_later_correct_totals_cannot_hide_an_earlier_miss(self):
        early = [("ros2.timer.deadline_checks", {}, 1, 0, 0), ("ros2.timer.deadline_misses", {}, 1, 0, 0)]
        with self.assertRaisesRegex(ValueError, "cumulative"):
            timer_deadlines([self.decoded()], early + self.metrics, self.witness, self.edges,
                            1000, [(0, 1), (1, 1)])

    def test_arithmetic_budget_and_decision_are_checked(self):
        span = self.decoded()
        for field, value in (("delay_ns", 99), ("finish_ns", 999), ("deadline_ns", 999), ("missed", True)):
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.check(replace(span, schedule=replace(span.schedule, **{field: value})))

    def test_independent_return_just_past_budget_fails_even_inside_tolerance(self):
        self.edges[1][1] += 1
        with self.assertRaisesRegex(ValueError, "witness"):
            self.check(self.decoded())

    def test_late_return_agrees_with_both_span_and_counter(self):
        span = self.decoded()
        self.edges[1][1] += 1
        self.metrics[1] = ("ros2.timer.deadline_misses", {}, 1, 1, 1)
        late = replace(span, end_ns=2001, schedule=replace(span.schedule, finish_ns=1001, missed=True))
        self.assertEqual(self.check(late)["misses"], 1)
