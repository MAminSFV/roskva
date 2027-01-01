# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Forward witnessed live OTLP unchanged and correlate the installed dashboard with ROS."""
import json
import math
import time
from http.client import HTTPConnection, HTTPException
from urllib.parse import urlsplit

from deployment.check import dashboard_contract, read_json
from qualification.lgtm.profile_dashboard import NS, ROBOT, UID, Queries, log_lines, metric_rows, require


def local_endpoint(url, service=None):
    parsed = urlsplit(url)
    allowed = parsed.hostname == "127.0.0.1" or (service and parsed.netloc == service)
    if (parsed.scheme != "http" or not allowed or parsed.port is None
            or parsed.username is not None or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise ValueError("use loopback or the corresponding isolated Compose service")
    return parsed


class Dashboard:
    """Keep the ROS workload independent of the Grafana provisioning and ingestion checks."""

    robot = ROBOT

    def __init__(self, args, install):
        grafana = local_endpoint(args.grafana, "grafana:3000")
        self.gateway = local_endpoint(args.gateway, "collector:4318")
        require((grafana.hostname == "127.0.0.1") == (self.gateway.hostname == "127.0.0.1"),
                "use both loopback addresses or both Compose services")
        self.args = args
        self.dashboard = read_json(args.grafana.rstrip("/"), "/api/dashboards/uid/" + UID)["dashboard"]
        bundled = json.loads((install / "dashboard/grafana/dashboards/ros2.json").read_bytes())
        require(self.dashboard["uid"] == UID and dashboard_contract(self.dashboard) == dashboard_contract(bundled),
                "Grafana must serve the installed dashboard queries")

    def forward(self, path, body):
        # The raw batch has already passed the privacy and identity checks.
        # Bypass ambient proxies and redirects. Fail on partial ingestion.
        from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceResponse
        from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceResponse

        decoder = {"/v1/metrics": ExportMetricsServiceResponse, "/v1/logs": ExportLogsServiceResponse}[path]
        connection = HTTPConnection(self.gateway.hostname, self.gateway.port, timeout=5)
        try:
            connection.request("POST", path, body, {"Content-Type": "application/x-protobuf"})
            response = connection.getresponse()
            require(response.status == 200 and response.headers.get_content_type() == "application/x-protobuf",
                    "Collector rejected live profile telemetry")
            result = decoder.FromString(response.read())
            require(not result.partial_success.ListFields(), "partial live profile telemetry delivery")
        finally:
            connection.close()

    def check(self, trial, report):
        scope = trial["scope"]
        # One-second poll in the dashboard trial. Wait past three complete
        # intervals after shutdown, including sub-second backend alignment.
        stale = math.ceil(time.time()) + 4
        time.sleep(stale - time.time())
        report.update(scope=scope, uid=UID, stale=stale)
        deadline = time.monotonic() + 60
        while True:
            queries = Queries(self.args, self.dashboard, scope, [])
            try:
                score(queries, trial, stale, report)
                break
            except (AssertionError, OSError, HTTPException):
                if time.monotonic() >= deadline:
                    raise
                time.sleep(2)
        # Keep only responses proven to belong to this run and its test inputs.
        report.update(queries=queries.evidence, passed=True)
        print(f"PASS · {scope} · live ROS graph, plan writers, scan receipt, warning, recovery and stale in Grafana")


def score(queries, trial, stale, report):
    scope = trial["scope"]
    robot = f"/{scope}/robot1"
    planner, scan, plan = robot + "/planner", robot + "/scan", robot + "/plan"
    visible, missing, recovered = trial["phases"]
    warning = trial["log_times"]["allowed-warning"]
    error = trial["log_times"]["allowed-error"]
    require(visible["poll"] < missing["receipt"] <= missing["poll"] < warning / NS
            < recovered["poll"] < error / NS < stale, "out-of-order live ROS witnesses")
    # Read the actual timeline, including the silent tail, with enough
    # resolution to compare it against the separately stamped OTLP snapshots.
    rows = queries.query(22, dict(scope=scope, node=planner), dict(start=visible["at"], end=stale, step=0.1))
    lanes = metric_rows(rows, scope, queries.instance, "ros2_node")
    require(lanes.keys() == {planner}, "wrong planner timeline")
    history = [(stamp, float(value)) for stamp, value in lanes[planner]["values"]]
    observed = []
    for phase, state, writers in zip(trial["phases"], (2, 4, 2), (1, 0, 1), strict=True):
        at = phase["at"]
        require((phase["state"], phase["graph_nodes"], phase["plan_publishers"]) == (state, 4, writers),
                "wrong independent snapshot")
        match = [value for stamp, value in history if at - .001 <= stamp < at + .101 and value == state]
        require(match, "planner timeline disagrees with the independent graph")
        observed.append(int(match[0]))
        queries.instant(15, at, scope, 4)
        queries.instant(20, at, scope, int(state == 4))
        queries.instant(21, at, scope, {planner: state, robot + "/waiting": 1, robot + "/nav/driver": 2}, "ros2_node")
        for ref in ("A", "B"):
            queries.instant(6, at, scope, {plan: writers}, "ros2_topic", ref, topic=plan)
        queries.instant(12, at, scope, {plan: 1 if writers else 3}, "ros2_topic", topic=plan)
    require(history and stale - 0.101 <= history[-1][0] <= stale and history[-1][1] == 5,
            "stale observer missing from timeline")
    queries.instant(18, stale, scope, 0)
    queries.instant(20, stale, scope, {})
    queries.instant(21, stale, scope, {}, "ros2_node", "B")
    queries.instant(21, warning / NS, scope, {planner: 4}, "ros2_node", node=planner)
    queries.instant(12, missing["at"], scope, {scan: 1}, "ros2_topic", topic=scan)
    ages = queries.query(23, dict(scope=scope), dict(time=missing["at"]))
    receipts = metric_rows(ages, scope, queries.instance, "ros2_topic")
    require(receipts.keys() == {scan}
            and abs(float(receipts[scan]["value"][1]) - (missing["at"] - missing["receipt"])) <= .001,
            "missing or incorrect scan receipt age")
    logger = scope + ".robot1.nav"
    logs = queries.query(7, dict(scope=scope), dict(start=int(visible["poll"] * NS), end=stale * NS))
    require(sorted(log_lines(logs, scope)) == [(warning, logger, "WARN", "allowed-warning"),
                                               (error, logger, "ERROR", "allowed-error")],
            "unexpected forwarded logs for the live scope")
    focused = queries.query(7, dict(scope=scope, logger=logger, severity="WARN"),
                            dict(start=int(missing["poll"] * NS), end=int(recovered["poll"] * NS)))
    require(list(log_lines(focused, scope)) == [(warning, logger, "WARN", "allowed-warning")],
            "missing warning during planner absence")
    report.update(timeline=observed + [int(history[-1][1])],
                  graph_nodes=[p["graph_nodes"] for p in trial["phases"]],
                  plan_publishers=[p["plan_publishers"] for p in trial["phases"]],
                  scan_received=True, warning=True)
