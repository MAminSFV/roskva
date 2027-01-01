# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Evaluate the provisioned dashboard's PromQL offline with promtool test rules."""
import argparse
import json
from pathlib import Path
import re
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
DASHBOARD = ROOT / "deployment/grafana/dashboards/ros2.json"
OBSERVER = dict(ros2_scope="lab.1", instance="a", robot_id="robot1")
PLANNER = "/robot1/nav/planner"
WAITING = "/robot1/waiting"
RETIRED = "/robot1/retired"
SCAN = "/robot1/scan"


def expression(dashboard, panel_id, ref, selected, *, range_seconds=30):
    """Render the qualification fixtures' exact selections and Grafana time macros."""
    panel, = [p for p in dashboard["panels"] if p["id"] == panel_id]
    target, = [t for t in panel["targets"] if t["refId"] == ref]
    source = target.get("datasource", panel["datasource"])["uid"]
    if source != ("loki" if panel_id in (7, 28) else "mimir"):
        raise ValueError(f"Unexpected data source {source} for panel {panel_id}{ref}")
    return interpolate(dashboard, target["expr"], selected, range_seconds)


def interpolate(dashboard, template, selected, range_seconds=30):
    variables = {v["name"]: v for v in dashboard["templating"]["list"]}

    def replace(match):
        name = match[1] or match[2]
        if name == "__range":
            return f"{range_seconds}s"
        if name == "__rate_interval":
            return "30s"
        variable = variables[name]
        if name not in selected:
            return variable["allValue"]
        # A period is the only regex metacharacter in the fixture values.
        # Escape it for both the quoted PromQL/LogQL string and the matcher.
        return selected[name].replace(".", r"\\.")

    return re.sub(r"\$\{(\w+)(?::regex)?\}|\$(__\w+)", replace, template)


def labels(observer, extra):
    fields = {**observer, **extra}
    return "{" + ",".join(f"{k}={json.dumps(v)}" for k, v in fields.items()) + "}"


def sample(value, observer=OBSERVER, **extra):
    return dict(labels=labels(observer, extra), value=value)


class Scenario:
    """One promtool group. Input samples start at 3s and repeat every 3s."""

    def __init__(self, dashboard, name):
        self.dashboard = dashboard
        self.group = dict(name=name, interval="3s", input_series=[], promql_expr_test=[])

    def series(self, metric, values, observer=OBSERVER, **extra):
        series = "ros2_" + metric + labels(observer, extra)
        self.group["input_series"].append(dict(series=series, values="_ " + values))

    def expect(self, panel, at, *samples, ref="A", **filters):
        query = expression(self.dashboard, panel, ref, filters)
        self.check(query, at, samples)

    def check(self, query, at, samples):
        check = dict(expr=query, eval_time=f"{at}s", exp_samples=samples)
        self.group["promql_expr_test"].append(check)


def empty(dashboard):
    """With no telemetry only the timeline's empty-state band may appear."""
    case = Scenario(dashboard, "No telemetry")
    for panel in dashboard["panels"]:
        for target in panel["targets"]:
            if target.get("datasource", panel["datasource"])["uid"] == "mimir":
                ref = target["refId"]
                rows = [sample(-1, {})] if (panel["id"], ref) == (22, "B") else []
                case.expect(panel["id"], 15, *rows, ref=ref)
    return case.group


def lifecycle(dashboard):
    case = Scenario(dashboard, "Observed, absent, discovery failure, recovery and agent silence")
    add, expect = case.series, case.expect
    add("observer_last_poll", "3.0005 6 9 12 15")
    add("observer_poll_interval", "3x4")
    add("observer_fresh", "1x4")
    add("observer_graph_available", "1 1 1 0 1")
    add("observer_deferred_nodes", "0 0 2 0 1")
    add("observer_logs_enabled", "0 1 1 1 1")
    add("observer_log_min_severity", "0 30 30 30 30")
    add("node_presence", "2 3 4 0 2", ros2_node=PLANNER)
    add("node_instances", "2 0 0 _ 1", ros2_node=PLANNER)
    add("node_last_seen", "3 3 3 3 15", ros2_node=PLANNER)
    add("node_presence", "1 1 1 0 1", ros2_node=WAITING)
    add("node_instances", "0 0 0 _ 0", ros2_node=WAITING)
    # The retired wildcard remains in backend lookback without a tombstone.
    add("node_presence", "4", ros2_node=RETIRED)
    add("node_instances", "0", ros2_node=RETIRED)
    add("node_last_seen", "1", ros2_node=RETIRED)
    add("node_presence", "4 4 4 0 4", ros2_node="/robot10/planner")
    add("node_presence", "2 2 2 0 2", ros2_node="/root")
    add("graph_nodes", "15 15 15 _ 15")
    add("topic_coverage", "1 1 1 0 1", ros2_topic=SCAN)
    add("topic_last_receipt", "3 6 9 9 9", ros2_topic=SCAN)
    for at, code in ((3, 2), (6, 3), (9, 4), (12, 0), (15, 2), (23, 2), (24, 5)):
        for panel in (21, 22):
            expect(panel, at, sample(code, ros2_node=PLANNER), node=PLANNER)
    for at, health, count in ((3, 2, 1), (6, 2, 0), (9, 2, 1), (12, 1, None),
                              (15, 2, 0), (23, 2, 0), (24, 0, None)):
        expect(18, at, sample(health))
        rows = [] if count is None else [sample(count)]
        expect(20, at, *rows, namespace="/robot1")
    expect(19, 3, sample(0))
    expect(19, 24, sample(9))
    expect(20, 9, sample(2))
    expect(20, 9, sample(0), node=WAITING)
    expect(21, 3, sample(2, ros2_node=PLANNER), ref="B", node=PLANNER)
    expect(21, 9, sample(4, ros2_node=PLANNER), sample(1, ros2_node=WAITING), namespace="/robot1")
    expect(21, 9, sample(0, ros2_node=PLANNER), sample(0, ros2_node=WAITING), ref="B")
    expect(21, 9, sample(3000, ros2_node=PLANNER), ref="C")
    expect(21, 12, ref="B")
    expect(21, 12, sample(3000, ros2_node=PLANNER), ref="C")
    expect(21, 15, sample(15000, ros2_node=PLANNER), ref="C")
    expect(21, 24, ref="B")
    # Replacement by an unrelated participant can hide loss in domain totals.
    for at in (3, 9, 15):
        expect(15, at, sample(15, __name__="ros2_graph_nodes"))
    expect(22, 9, sample(2, ros2_node="/root"), node="/root")
    expect(22, 24, ref="B")
    expect(22, 24, ref="B", node=PLANNER)
    expect(22, 24, sample(-1, {}), ref="B", node="/unselected")
    # The last poll at 15 s precedes the entire 30 s zoom. Its live row
    # persists in lookback, while the retired wildcard cannot supply a lane.
    expect(22, 46, sample(5, ros2_node=PLANNER), node=PLANNER)
    expect(22, 46, ref="B", node=PLANNER)
    expect(22, 46, sample(-1, {}), ref="B", node=RETIRED)
    expect(22, 316, sample(-1, {}), ref="B", node=PLANNER)
    expect(23, 15, sample(6, ros2_topic=SCAN))
    for panel in (12, 15, 23):
        expect(panel, 12)
        expect(panel, 24)
    expect(25, 3, sample(0))
    expect(25, 9, sample(30))
    expect(25, 24, sample(-1))
    expect(27, 9, sample(2, __name__="ros2_observer_deferred_nodes"))
    expect(27, 12)
    expect(27, 24)
    # A continued lack of samples eventually leaves Prometheus's five-minute lookback.
    for panel in (18, 19, 20, 21, 22, 25, 27):
        expect(panel, 316)
    return case.group


def identity(dashboard):
    case = Scenario(dashboard, "Independent observer identities sharing node names")
    other_scope = dict(OBSERVER, ros2_scope="labX1")
    silent_agent = dict(OBSERVER, instance="b")
    stale_robot = dict(OBSERVER, robot_id="robot2")
    # A producer's explicit stale transition takes precedence even when
    # timestamp truncation leaves the computed age just below the deadline.
    for observer, poll, fresh, graph, node in (
        (OBSERVER, "_ 6 9 12 15", "_ 1 1 1 1", "_ 1 1 1 1", "_ 2 3 4 4"),
        (other_scope, "_ 6 9 12 15", "_ 1 1 1 1", "_ 1 1 1 1", "_ 2 2 2 2"),
        (silent_agent, "_ 6", "_ 1", "_ 1", "_ 4"),
        (stale_robot, "_ 6.0005", "_ 1 _ _ 0", "_ 1 _ _ 0", "_ 2 _ _ 5"),
    ):
        case.series("observer_last_poll", poll, observer)
        case.series("observer_poll_interval", "_ 3", observer)
        case.series("observer_fresh", fresh, observer)
        case.series("observer_graph_available", graph, observer)
        case.series("node_presence", node, observer, ros2_node=PLANNER)
    selected = OBSERVER["ros2_scope"]
    case.expect(18, 15, sample(2), sample(0, silent_agent), sample(0, stale_robot), scope=selected)
    case.expect(20, 15, sample(1), scope=selected)
    case.expect(20, 15, sample(1), sample(0, other_scope))
    for panel in (21, 22):
        case.expect(panel, 15, sample(4, ros2_node=PLANNER), sample(5, silent_agent, ros2_node=PLANNER),
                    sample(5, stale_robot, ros2_node=PLANNER), scope=selected)
        case.expect(panel, 15, sample(2, other_scope, ros2_node=PLANNER), scope="labX1")
    return case.group


def context(dashboard):
    case = Scenario(dashboard, "Domain, topic and log context")
    add, expect = case.series, case.expect
    add("node_presence", "2", ros2_node=PLANNER)
    for topic in (SCAN, "/robot10/scan", "/robot1/nav/plan"):
        add("topic_coverage", "2", ros2_topic=topic)
        add("topic_last_receipt", "2", ros2_topic=topic)
        add("topic_publishers_visible", "3", ros2_topic=topic)
        add("topic_publishers_matched", "2", ros2_topic=topic)
    variable, = [v for v in dashboard["templating"]["list"] if v["name"] == "namespace"]
    query = interpolate(dashboard, variable["query"]["query"], {})
    inner = re.fullmatch(r"query_result\((.+)\)", query).group(1)
    case.check(inner, 6, [sample(3, {}, ns="/robot1"), sample(2, {}, ns="/robot1/nav"),
                          sample(1, {}, ns="/robot10")])
    expect(23, 6, sample(4, ros2_topic=SCAN), sample(4, ros2_topic="/robot1/nav/plan"), namespace="/robot1")
    expect(23, 6, sample(4, ros2_topic=SCAN), topic=SCAN)
    expect(12, 6, sample(2, ros2_topic=SCAN, __name__="ros2_topic_coverage"), topic=SCAN)
    for ref, suffix, count in (("A", "visible", 3), ("B", "matched", 2)):
        row = sample(count, ros2_topic=SCAN, __name__="ros2_topic_publishers_" + suffix)
        expect(6, 6, row, ref=ref, topic=SCAN)
    # Legacy observers have domain and topic samples without profile health.
    for panel, ref, metric, value in ((15, "A", "nodes", 5), (16, "B", "publishers", 12),
                                       (17, "C", "subscriptions", 7)):
        add("graph_" + metric, str(value))
        row = sample(value, __name__="ros2_graph_" + metric)
        expect(1, 6, row, ref=ref, namespace="/robot1")
        expect(panel, 32, row)
        expect(panel, 33)
    expect(23, 33)
    # Ten messages a second on scan and one on its confusable sibling.
    # All gaps fall in the first finite bucket, with a known interpolated p95.
    for topic, step, bound in ((SCAN, 30, "0.1"), ("/robot10/scan", 3, "1")):
        values = f"0+{step}x10"
        add("topic_observed_messages", values, ros2_topic=topic)
        for le in (bound, "+Inf"):
            add("topic_observed_gap_bucket", values, ros2_topic=topic, le=le)
    for panel, rate, sibling in ((2, 10, 1), (24, 0.095, 0.95)):
        expect(panel, 33, sample(rate, ros2_topic=SCAN), namespace="/robot1")
        expect(panel, 33, sample(sibling, ros2_topic="/robot10/scan"), topic="/robot10/scan")
        expect(panel, 33, namespace="/robot1", topic="/robot10/scan")
    decisions = []
    for reason, count in (("accepted", 2), ("filtered", 5), ("unclassified", 1)):
        label = "profile_log_" + reason
        add("collection_events", f"0 {count}", reason=label)
        decisions.append(sample(count, reason=label))
    add("collection_events", "0 7", reason="graph_unavailable")
    expect(26, 6, *decisions)
    return case.group


def suite(dashboard):
    # Allow one last-bit difference from rate extrapolation in Prometheus.
    return dict(evaluation_interval="1s", fuzzy_compare=True, tests=[
        group(dashboard) for group in (empty, lifecycle, identity, context)
    ])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dashboard", type=Path, default=DASHBOARD)
    parser.add_argument("--promtool", default="promtool", help="path to Prometheus promtool")
    parser.add_argument("--out", type=Path, help="retain the rendered test rules for inspection")
    args = parser.parse_args()
    rules = suite(json.loads(args.dashboard.read_text()))
    with tempfile.TemporaryDirectory() as folder:
        path = args.out or Path(folder) / "dashboard.yml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(rules, indent=2) + "\n")
        try:
            subprocess.run([args.promtool, "test", "rules", str(path)], check=True)
        except FileNotFoundError:
            parser.error("promtool not found. Use --promtool with a local Prometheus promtool executable")
        except subprocess.CalledProcessError as error:
            raise SystemExit(error.returncode) from error
    count = sum(len(t["promql_expr_test"]) for t in rules["tests"])
    print(f"Passed {count} dashboard PromQL checks")


if __name__ == "__main__":
    main()
