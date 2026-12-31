# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Independent observations for the installed ROS-to-Grafana gate."""
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceResponse

from qualification.lgtm.dashboard_promql import DASHBOARD
from qualification.lgtm import profile_ros as gate

ROBOT = "/lab/robot1"
PLANNER = ROBOT + "/planner"
SCAN = ROBOT + "/scan"
PLAN = ROBOT + "/plan"
IDENTITY = dict(ros2_scope="lab", instance="lab", robot_id="navigation")


def phase(poll, state, writers, receipt=None):
    return dict(poll=poll, at=poll + 0.005, state=state, plan_publishers=writers, graph_nodes=4, receipt=receipt)


def entry(value, **labels):
    return dict(metric=dict(IDENTITY, **labels), value=[0, str(value)])


def line(stamp, level):
    logger = "lab.robot1.nav"
    message = "allowed-warning" if level == "WARN" else "allowed-error"
    return dict(stream=dict(ros2_scope="lab", severity_text=level, ros2_logger=logger),
                values=[[str(stamp * gate.NS), f"{level}  {logger}  {message}"]])


class LiveCorrelationTests(unittest.TestCase):
    def setUp(self):
        self.trial = dict(scope="lab", phases=[phase(10, 2, 1), phase(15, 4, 0, 14.2), phase(20, 2, 1, 14.2)],
                          log_times={"allowed-warning": 16 * gate.NS, "allowed-error": 22 * gate.NS})
        self.timeline = dict(metric=dict(IDENTITY, ros2_node=PLANNER),
                             values=[[10.005, "2"], [15.005, "4"], [20.005, "2"], [29.905, "5"]])
        self.ages = [entry(.805, ros2_topic=SCAN)]
        self.lines = [line(16, "WARN"), line(22, "ERROR")]
        self.queries = gate.Queries(SimpleNamespace(grafana="http://127.0.0.1:3000"),
                                    json.loads(DASHBOARD.read_text()), "lab", [])
        self.graph = 4
        self.plan_at_loss = 0

    def backend(self, panel, selections, params, ref="A"):
        t = params.get("time")
        if panel == 22:
            return [self.timeline]
        if panel == 7:
            return self.lines[:1] if "logger" in selections else self.lines
        if panel == 23:
            return self.ages
        if panel == 15:
            return [entry(self.graph)]
        if panel == 18:
            return [entry(0)]
        if t == 30:
            return []
        missing = 15 <= t < 20
        if panel == 20:
            return [entry(int(missing))]
        if panel == 21:
            nodes = [entry(4 if missing else 2, ros2_node=PLANNER)]
            if "node" not in selections:
                nodes.extend([entry(1, ros2_node=ROBOT + "/waiting"), entry(2, ros2_node=ROBOT + "/nav/driver")])
            return nodes
        if panel == 6:
            return [entry(self.plan_at_loss if missing else 1, ros2_topic=PLAN)]
        if panel == 12:
            topic = selections["topic"]
            return [entry(3 if missing and topic == PLAN else 1, ros2_topic=topic)]
        raise AssertionError("unexpected panel")

    def score(self):
        report = {}
        with patch.object(self.queries, "query", side_effect=self.backend):
            gate.score(self.queries, self.trial, 30, report)
        return report

    def test_end_to_end_correlation_needs_the_whole_ordered_incident(self):
        self.assertEqual(self.score(), dict(timeline=[2, 4, 2, 5], graph_nodes=[4, 4, 4],
                                           plan_publishers=[1, 0, 1], scan_received=True, warning=True))
        for values in [[[10, "2"], [15, "4"], [20, "2"]], [[10, "2"], [15, "2"], [20, "2"], [30, "5"]]]:
            with patch.dict(self.timeline, {"values": values}), self.assertRaises(AssertionError):
                self.score()
        for control, value in (("graph", 5), ("plan_at_loss", 1), ("ages", [entry(0, ros2_topic=SCAN)]),
                               ("ages", [entry(.805, ros2_topic=PLAN)]),
                               ("lines", [line(19, "WARN"), line(22, "ERROR")]),
                               ("lines", [*self.lines, line(17, "ERROR")])):
            with self.subTest(control=control), patch.object(self, control, value), self.assertRaises(AssertionError):
                self.score()
        with patch.dict(self.timeline["metric"], ros2_scope="other"), self.assertRaises(AssertionError):
            self.score()

    def test_local_delivery_rejects_wrong_destination_and_partial_acceptance(self):
        for service, wrong in (("grafana:3000", "collector:4318"), ("collector:4318", "grafana:3000")):
            self.assertEqual(gate.local_endpoint("http://" + service, service).netloc, service)
            with self.assertRaises(ValueError):
                gate.local_endpoint("http://" + wrong, service)
        for url in ("https://example.com", "http://127.0.0.1:4318/test", "http://user@127.0.0.1:4318"):
            with self.assertRaises(ValueError):
                gate.local_endpoint(url)
        dashboard = gate.Dashboard.__new__(gate.Dashboard)
        dashboard.gateway = gate.local_endpoint("http://127.0.0.1:4318")
        request = b"unchanged-otlp"
        with patch.object(gate, "HTTPConnection") as connect:
            connection = connect.return_value
            response = connection.getresponse.return_value
            response.status = 200
            response.headers.get_content_type.return_value = "application/x-protobuf"
            response.read.return_value = b""
            dashboard.forward("/v1/metrics", request)
            connection.request.assert_called_once_with("POST", "/v1/metrics", request,
                                                        {"Content-Type": "application/x-protobuf"})
            partial = ExportMetricsServiceResponse()
            partial.partial_success.rejected_data_points = 1
            response.read.return_value = partial.SerializeToString()
            with self.assertRaisesRegex(AssertionError, "partial"):
                dashboard.forward("/v1/metrics", request)
