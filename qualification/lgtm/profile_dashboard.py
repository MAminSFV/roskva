# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Replay profile polls through Rust and score provisioned Grafana queries on the local LGTM stack."""
import argparse
from contextlib import contextmanager
from http.client import HTTPException
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from urllib.error import HTTPError
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from deployment.check import read_json, write_evidence
from qualification.lgtm.dashboard_promql import expression

UID = "ros2-observation"
PROXY = "/api/datasources/proxy/uid/"
NS = 10**9
INTERVAL = 2
PHASES = ("visible", "pending", "missing", "unknown", "recovered")
PLANNER = "/robot1/planner"
WAITING = "/robot1/waiting"
SIBLING = "/robot10/planner"
RETIRED = "/robot1/retired"
SCAN = "/robot1/scan"
ODOM = "/robot1/odom"
ROBOT = "navigation"
LOGGER = "robot1.nav.planner"
OTHER = "robot1Xnav.planner"


def frames(phase, times, control):
    """Both scopes intentionally share instance, node, topic and logger names."""
    at = times[phase] * NS
    state = "visible" if control or phase == "recovered" else phase
    available = state != "unknown"
    enabled = not (control and phase == "recovered")

    def node(name, status, last):
        return dict(name=name, state=status if available else "unknown",
                    instances=int(status == "visible") if available else None,
                    last_seen_unix_ns=last)

    nodes = [node(PLANNER, state, at if state == "visible" else times["visible"] * NS),
             node(WAITING, "waiting", None),
             node(SIBLING, "visible", at if available else times["missing"] * NS)]
    if phase == "visible" and not control:
        # A wildcard whose grace period expires before the following snapshot.
        nodes.append(node(RETIRED, "missing", at - 300 * NS))
    yield dict(type="profile_poll", observed_unix_ns=at, interval_ns=INTERVAL * NS,
               graph_available=available, deferred_nodes=0, nodes=nodes,
               logs_enabled=enabled, log_min_severity=30 if enabled else 0)
    if phase == "visible":
        # Keep this warning outside the incident window. Let the enabled
        # profile poll establish the counter baseline without invented events.
        yield dict(type="log", stamp_ns=at, observed_unix_ns=at, clock="unix",
                   logger=LOGGER, body="baseline", severity=30)
    if phase in ("missing", "recovered"):
        for topic in (SCAN, ODOM, "/robot10/scan"):
            yield dict(type="topic", topic=topic, count=int(phase == "missing"), coverage="full",
                       visible=1, matched=1, receipt_unix_ns=at if phase == "missing" else None)
    if phase != "missing":
        return
    messages = [(LOGGER, 30, "control")] if control else [
        (LOGGER, 30, "warning"), (LOGGER, 40, "error"), (OTHER, 30, "other")]
    for logger, severity, body in messages:
        yield dict(type="log", stamp_ns=at, observed_unix_ns=at, clock="unix",
                   logger=logger, body=body, severity=severity)
    yield dict(type="health", reason="profile_log_accepted", count=len(messages))
    yield dict(type="health", reason="profile_log_filtered", count=2)


@contextmanager
def replay_agent(args, scope, instance):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OTEL_", "ROSKVA_"))}
    env.update(OTEL_EXPORTER_OTLP_ENDPOINT=args.gateway, ROSKVA_SCOPE=scope, ROSKVA_INSTANCE=instance,
               ROSKVA_ROBOT=ROBOT)
    with subprocess.Popen([str(args.agent.resolve()), "replay"], env=env,
                          stdin=subprocess.PIPE, text=True) as agent:
        try:
            yield agent.stdin
            agent.wait(timeout=65)
            if agent.returncode:
                raise subprocess.CalledProcessError(agent.returncode, agent.args)
        finally:
            if agent.poll() is None:
                agent.kill()


def replay(args, scope, control, instance, times):
    with replay_agent(args, scope, instance) as primary, replay_agent(args, control, instance) as sibling:
        for phase in PHASES:
            # Keep each snapshot past the Rust agent's one-second export tick.
            times[phase] = int(time.time())
            for stream in (primary, sibling):
                for frame in frames(phase, times, stream is sibling):
                    print(json.dumps(frame), file=stream)
                stream.flush()
            if phase != "recovered":
                time.sleep(INTERVAL)
        # Signal EOF to both agents before waiting on either exporter.
        primary.close()
        sibling.close()
    # Both agents have stopped. Only read-time freshness can detect this silence.
    times["stale"] = times["recovered"] + 3 * INTERVAL
    time.sleep(max(0, times["stale"] + 1 - time.time()))


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def metric_rows(rows, scope, instance, label=None):
    indexed = {}
    for row in rows:
        labels = row["metric"]
        require((labels["ros2_scope"], labels["instance"], labels["robot_id"]) == (scope, instance, ROBOT),
                f"unexpected metric identity {labels}")
        key = labels[label] if label else None
        require(key not in indexed, f"duplicate series for {key}")
        indexed[key] = row
    return indexed


def check_timeline(rows, scope, instance, times):
    indexed = metric_rows(rows, scope, instance, "ros2_node")
    require(set(indexed) == {PLANNER}, f"unexpected timeline nodes {list(indexed)}")
    phases = [(times[p], code) for p, code in zip((*PHASES, "stale"), (2, 3, 4, 0, 2, 5))]
    expected = [(t, next(code for start, code in reversed(phases) if start <= t))
                for t in range(times["visible"], times["stale"] + 2)]
    actual = [(t, float(v)) for t, v in indexed[PLANNER]["values"]]
    require(actual == expected, f"expected planner timeline {expected}, got {actual}")


def check_decisions(rows, scope, instance):
    counts = metric_rows(rows, scope, instance, "reason")
    decisions = {"profile_log_accepted", "profile_log_filtered"}
    # increase() extrapolates fractional counts at the edges of the selected window.
    require(counts.keys() == decisions | {"profile_log_unclassified"}
            and all(float(counts[key]["value"][1]) > 0 for key in decisions)
            and float(counts["profile_log_unclassified"]["value"][1]) == 0,
            "missing log increase or incorrect unclassified subset")


def log_lines(rows, scope):
    """Read the exact timestamp, metadata and rendered message from the ROS panel."""
    for row in rows:
        labels = row["stream"]
        require(labels["ros2_scope"] == scope, "log scope leaked")
        for t, body, *_ in row["values"]:
            severity, logger, message = body.split(maxsplit=2)
            require((severity, logger) == (labels["severity_text"], labels["ros2_logger"]),
                    "formatted log disagrees with structured metadata")
            yield int(t), logger, severity, message


def check_logs(rows, scope, stamp, expected):
    actual = []
    for t, logger, severity, message in log_lines(rows, scope):
        require(t == stamp * NS, "log outside disappearance")
        actual.append((logger, severity, message))
    require(sorted(actual) == sorted(expected), f"unexpected log selection {actual}")


class Queries:
    def __init__(self, args, dashboard, instance, evidence):
        self.grafana = args.grafana.rstrip("/")
        self.dashboard = dashboard
        self.instance = instance
        self.evidence = evidence

    def query(self, panel, variables, params, ref="A", range_seconds=30):
        query = expression(self.dashboard, panel, ref, variables, range_seconds=range_seconds)
        if panel == 7:
            route, kind = "loki/loki/api/v1/query_range", "streams"
        elif panel == 28:
            route, kind = "loki/loki/api/v1/query", "vector"
        elif "step" in params:
            route, kind = "mimir/api/v1/query_range", "matrix"
        else:
            route, kind = "mimir/api/v1/query", "vector"
        entry = dict(panel=panel, ref=ref, route=route, params=dict(params, query=query))
        self.evidence.append(entry)
        try:
            result = read_json(self.grafana, PROXY + route, entry["params"])
        except HTTPError as error:
            entry["error"] = error.read(4096).decode(errors="replace")
            raise
        require(result["status"] == "success" and result["data"]["resultType"] == kind,
                f"invalid response for panel {panel}{ref}")
        entry["rows"] = result["data"]["result"]
        return entry["rows"]

    def instant(self, panel, stamp, scope, expected, label=None, ref="A", **filters):
        rows = self.query(panel, dict(scope=scope, **filters), {"time": stamp}, ref)
        indexed = metric_rows(rows, scope, self.instance, label)
        values = {key: float(row["value"][1]) for key, row in indexed.items()}
        if not isinstance(expected, dict):
            expected = {None: expected}
        require(values == expected, f"panel {panel}{ref} at {stamp} expected {expected}, got {values}")

    def logs(self, scope, stamp, expected, **filters):
        selection = dict(scope=scope, **filters)
        window = dict(start=(stamp - 1) * NS, end=(stamp + 1) * NS)
        rows = self.query(7, selection, window)
        check_logs(rows, scope, stamp, expected)
        counts = self.query(28, selection, dict(time=window["end"]), range_seconds=2)
        require(len(counts) == 1 and float(counts[0]["value"][1]) == len(expected),
                f"matching log count disagrees with the log panel for {selection}")


def score(queries, scope, control, times):
    instant = queries.instant
    node, topic = "ros2_node", "ros2_topic"
    namespace = "/robot1"
    missing, unknown, recovered, stale = (times[p] + 1 for p in ("missing", "unknown", "recovered", "stale"))
    rows = queries.query(22, dict(scope=scope, namespace=namespace, node=PLANNER),
                         dict(start=times["visible"], end=stale, step=1))
    check_timeline(rows, scope, queries.instance, times)
    # Prove each negative control is present before checking narrower filters.
    instant(21, times["visible"] + 1, scope, {PLANNER: 2, WAITING: 1, RETIRED: 4, SIBLING: 2}, node)
    instant(21, missing, control, {PLANNER: 2}, node, node=PLANNER)
    instant(21, missing, scope, {PLANNER: 4, WAITING: 1}, node, namespace=namespace)
    instant(21, missing, scope, {PLANNER: 0, WAITING: 0}, node, "B", namespace=namespace)
    instant(21, missing, scope, {PLANNER: times["visible"] * 1000}, node, "C", namespace=namespace)
    instant(21, unknown, scope, {}, node, "B")
    instant(21, recovered, scope, {PLANNER: 2}, node, node=PLANNER)
    instant(21, recovered, scope, {PLANNER: 1}, node, "B", node=PLANNER)
    instant(21, recovered, scope, {PLANNER: times["recovered"] * 1000}, node, "C", node=PLANNER)
    instant(21, stale, scope, {PLANNER: 5, WAITING: 5}, node, namespace=namespace)
    instant(21, stale, scope, {}, node, "B")
    for stamp, health, count in ((missing, 2, 1), (unknown, 1, {}), (recovered, 2, 0), (stale, 0, {})):
        instant(18, stamp, scope, health)
        instant(20, stamp, scope, count, namespace=namespace)
    instant(19, recovered, scope, 1)
    instant(19, stale, scope, stale - times["recovered"])
    age = recovered - times["missing"]
    instant(23, recovered, scope, {SCAN: age, ODOM: age, "/robot10/scan": age}, topic)
    instant(23, recovered, scope, {SCAN: age, ODOM: age}, topic, namespace=namespace)
    instant(23, recovered, scope, {SCAN: age}, topic, topic=SCAN)
    instant(23, unknown, scope, {}, topic)
    instant(23, stale, scope, {}, topic)
    for ref in ("A", "B"):
        rows = queries.query(6, dict(scope=scope, namespace=namespace, topic=SCAN),
                             dict(start=times["unknown"], end=stale, step=1), ref)
        indexed = metric_rows(rows, scope, queries.instance, topic)
        require(set(indexed) == {SCAN}, f"unexpected publisher selection {list(indexed)}")
        samples = [(t, float(v)) for t, v in indexed[SCAN]["values"]]
        require(samples == [(t, 1) for t in range(times["recovered"], times["stale"])],
                f"unexpected publisher history for {ref}: {samples}")
    instant(25, recovered, scope, 30)
    instant(25, recovered, control, 0)
    instant(25, stale, scope, -1)
    rows = queries.query(26, dict(scope=scope), dict(time=recovered))
    check_decisions(rows, scope, queries.instance)

    incident = times["missing"]
    warning, error = (LOGGER, "WARN", "warning"), (LOGGER, "ERROR", "error")
    queries.logs(control, incident, [(LOGGER, "WARN", "control")])
    queries.logs(scope, incident, [warning, error, (OTHER, "WARN", "other")])
    queries.logs(scope, incident, [warning, error], logger=LOGGER)
    queries.logs(scope, incident, [warning], logger=LOGGER, severity="WARN")
    queries.logs(scope, incident, [], logger=LOGGER, severity="FATAL")
    queries.logs(control, recovered, [])


def run(args, scope, report):
    dashboard = read_json(args.grafana.rstrip("/"), "/api/dashboards/uid/" + UID)["dashboard"]
    require(dashboard["uid"] == UID, "wrong dashboard")
    control = scope.replace(".", "X")
    instance = "profile-" + uuid4().hex[:12]
    times = {}
    report.update(uid=UID, version=dashboard["version"], control=control, instance=instance, times=times)
    replay(args, scope, control, instance, times)
    deadline = time.monotonic() + args.timeout
    while True:
        report["queries"] = []
        try:
            score(Queries(args, dashboard, instance, report["queries"]), scope, control, times)
            return
        except (OSError, HTTPException, AssertionError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", type=Path, default=ROOT / "target/debug/roskva-agent")
    parser.add_argument("--gateway", default="http://127.0.0.1:4318")
    parser.add_argument("--grafana", default="http://127.0.0.1:3000")
    parser.add_argument("--timeout", type=int, default=60, help="seconds to allow backend ingestion")
    parser.add_argument("--out", type=Path, default=Path("results/profile-dashboard.json"))
    args = parser.parse_args()
    if not args.agent.is_file() or args.timeout < 1:
        parser.error("build the Rust agent or supply --agent and a positive timeout")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    scope = "lab-" + uuid4().hex[:12] + ".1"
    report = {"passed": False}
    try:
        run(args, scope, report)
        report["passed"] = True
    except Exception as error:
        report["error"] = repr(error)
        raise
    finally:
        write_evidence(args.out, args.agent, scope, report)
    print("Verified provisioned profile dashboard through Grafana for", scope)


if __name__ == "__main__":
    main()
