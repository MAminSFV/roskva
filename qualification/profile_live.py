# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Check installed profile collection against real readers and decoded loopback OTLP."""
import argparse
from contextlib import ExitStack
import hashlib
import json
import math
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from uuid import uuid4

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def coverage_sequence(rmw):
    # Zenoh can match the mixed reliability pair. Require the live endpoint
    # counts and observed coverage to agree for each writer population.
    if rmw == "rmw_zenoh_cpp":
        return ((1, 1, 1), (2, 2, 1), (1, 1, 1))
    return ((1, 0, 3), (2, 1, 2), (1, 1, 1))


def attributes(values):
    return {v.key: v.value.string_value for v in values}


def gauge_seconds(unix_ns):
    # Match Rust Duration::as_secs_f64. Converting a Unix nanosecond count
    # to float before division can make a status time older than its own poll.
    seconds, nanos = divmod(unix_ns, 10**9)
    return seconds + nanos / 1e9


class ProfileEvidence:
    """Keep whole, separate OTLP snapshots. Never combine gauges from different polls."""
    def __init__(self, robot, logs, plan=None, interval=0.25):
        self.planner = robot + "/planner"
        self.waiting = robot + "/waiting"
        self.driver = robot + "/nav/driver"
        self.logs = logs
        self.interval = interval
        self.plan = plan
        self.selected = {self.planner, self.waiting, self.driver} if logs else set()
        self.polls = []
        self.samples = {}

    def capture(self, metrics):
        gauges, rows, publishers = {}, {}, {}
        latest_ns = 0
        for metric in metrics:
            if self.plan and metric.name in ("ros2.topic.publishers.visible", "ros2.topic.publishers.matched",
                                             "ros2.topic.coverage"):
                for point in metric.gauge.data_points:
                    if attributes(point.attributes).get("ros2.topic") == self.plan:
                        if metric.name in publishers or point.WhichOneof("value") != "as_int":
                            raise AssertionError("invalid or duplicate plan gauge")
                        publishers[metric.name] = point.as_int
                        latest_ns = max(latest_ns, point.time_unix_nano)
                continue
            if not (metric.name.startswith(("ros2.node.", "ros2.observer."))
                    or metric.name in ("ros2.graph.nodes", "ros2.topic.last_receipt")):
                continue
            if metric.WhichOneof("data") != "gauge":
                raise AssertionError("expected a gauge")
            for point in metric.gauge.data_points:
                latest_ns = max(latest_ns, point.time_unix_nano)
                dest = gauges
                if metric.name.startswith("ros2.node."):
                    name = attributes(point.attributes).get("ros2.node")
                    if name not in self.selected or len(point.attributes) != 1:
                        raise AssertionError("unselected node or unexpected label")
                    dest = rows.setdefault(name, {})
                number = point.WhichOneof("value")
                if number is None or not math.isfinite(getattr(point, number)) or metric.name in dest:
                    raise AssertionError("missing, invalid or duplicate gauge")
                dest[metric.name] = getattr(point, number)
        if (gauges.get("ros2.observer.fresh") == 1 and gauges.get("ros2.observer.graph_available") == 1
                and gauges.get("ros2.observer.poll_interval") == self.interval
                and gauges.get("ros2.observer.deferred_nodes") == 0
                and gauges.get("ros2.observer.logs_enabled") == int(self.logs)
                and gauges.get("ros2.observer.log_min_severity") == (30 if self.logs else 0)
                and gauges.get("ros2.graph.nodes") == (4 if self.logs else 2)
                and rows.keys() == self.selected):
            poll = gauges.get("ros2.observer.last_poll", 0)
            receipt = gauges.get("ros2.topic.last_receipt")
            if self.plan:
                state = rows[self.planner].get("ros2.node.presence")
                expected = int(state == 2)
                if (publishers.get("ros2.topic.publishers.visible") != expected
                        or publishers.get("ros2.topic.publishers.matched") != expected
                        or publishers.get("ros2.topic.coverage") != (1 if expected else 3)):
                    return
                # Domain and topic gauges are stamped slightly after the node
                # poll. Query only once the complete snapshot is in range.
                self.samples[poll] = dict(poll=poll, state=state, graph_nodes=gauges["ros2.graph.nodes"],
                                          at=math.ceil(latest_ns / 1e6) / 1000, receipt=receipt,
                                          plan_publishers=publishers["ros2.topic.publishers.visible"])
            self.polls.append((poll, rows, receipt))

    def matches(self, poll, rows, missing):
        if rows.keys() != self.selected:
            return False
        if not self.logs:
            return True

        def visible(name):
            row = rows[name]
            return (row.get("ros2.node.presence") == 2 and row.get("ros2.node.instances") == 1
                    and row.get("ros2.node.last_seen") == poll)

        waiting = rows[self.waiting]
        if (waiting.get("ros2.node.presence") != 1 or waiting.get("ros2.node.instances") != 0
                or "ros2.node.last_seen" in waiting or not visible(self.driver)):
            return False
        planner = rows[self.planner]
        if missing:
            return (planner.get("ros2.node.presence") == 4 and planner.get("ros2.node.instances") == 0
                    and 0 < planner.get("ros2.node.last_seen", 0) < poll)
        return visible(self.planner)

    def sample(self, after, missing=False, receipt_since=None):
        for poll, rows, receipt in reversed(self.polls):
            if receipt_since is not None and (receipt is None or not receipt_since <= receipt <= poll):
                continue
            if after < poll <= time.time() and self.matches(poll, rows, missing):
                return poll, rows.get(self.planner, {}).get("ros2.node.last_seen")
        return None

    def check_status(self, status, scope, after, missing=False):
        obs = status["observation"]
        poll = gauge_seconds(obs["observed_unix_ns"])
        rows = {}
        for item in obs["nodes"]:
            name = item["name"]
            if name not in self.selected or name in rows:
                raise AssertionError("unexpected status node")
            row = {"ros2.node.presence": {"waiting": 1, "visible": 2, "missing": 4}.get(item["state"]),
                   "ros2.node.instances": item["instances"]}
            if item["last_seen_unix_ns"] is not None:
                row["ros2.node.last_seen"] = gauge_seconds(item["last_seen_unix_ns"])
            rows[name] = row
        if (status["profile_protocol"] != 1 or status["resource"]["ros2.scope"] != scope
                or not obs["fresh"] or not obs["graph_available"] or obs["deferred_nodes"]
                or obs["interval_ns"] != int(self.interval * 1e9) or obs["logs_enabled"] != self.logs
                or obs["log_min_severity"] != (30 if self.logs else 0)
                or not after <= poll <= time.time() or not self.matches(poll, rows, missing)):
            raise AssertionError("inconsistent profile status")


class Evidence:
    """Score every batch, including those flushed after the observer stops."""
    def __init__(self, scope, topic, logger, secrets, logs, profile=None, forward=None):
        self.scope = scope
        self.topic = topic
        self.logger = logger
        self.forbidden = [text.encode() for text in secrets]
        self.expected = {"allowed-warning": (13, "WARN"), "allowed-error": (17, "ERROR")} if logs else {}
        self.seen = set()
        self.log_times = {}
        self.counts = {}
        self.consumed = 0
        self.profile = profile
        self.forward = forward

    def check_private(self, data):
        if any(marker in data for marker in self.forbidden):
            raise AssertionError("a forbidden marker reached status, diagnostics or OTLP")

    def consume(self, path, body):
        from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
        from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest

        self.check_private(body)
        if path == "/v1/logs":
            for resource in ExportLogsServiceRequest.FromString(body).resource_logs:
                self.check_scope(resource)
                for scope in resource.scope_logs:
                    for record in scope.log_records:
                        key = record.body.string_value
                        if (key in self.seen or self.expected.get(key) != (record.severity_number, record.severity_text)
                                or attributes(record.attributes).get("ros2.logger") != self.logger):
                            raise AssertionError("unexpected or duplicate log, severity or logger")
                        self.seen.add(key)
                        self.log_times[key] = record.time_unix_nano or record.observed_time_unix_nano
        elif path == "/v1/metrics":
            for resource in ExportMetricsServiceRequest.FromString(body).resource_metrics:
                self.check_scope(resource)
                for scope in resource.scope_metrics:
                    if self.profile is not None:
                        self.profile.capture(scope.metrics)
                    for metric in scope.metrics:
                        for point in getattr(metric, metric.WhichOneof("data")).data_points:
                            attrs = attributes(point.attributes)
                            if metric.name.startswith("ros2.topic.") and attrs.get("ros2.topic") != self.topic:
                                if not self.profile or not self.profile.plan or attrs.get("ros2.topic") != self.profile.plan:
                                    raise AssertionError("unselected topic series")
                                if (metric.name == "ros2.topic.last_receipt"
                                        or metric.name == "ros2.topic.observed.messages" and point.as_int):
                                    raise AssertionError("unexpected receipt on silent plan topic")
                                continue
                            if metric.name == "ros2.collection.events":
                                self.counts[attrs["reason"]] = point.as_int
                            elif metric.name in ("ros2.graph.nodes", "ros2.topic.observed.messages",
                                                 "ros2.topic.publishers.visible", "ros2.topic.publishers.matched",
                                                 "ros2.topic.coverage"):
                                self.counts[metric.name] = point.as_int
        else:
            raise AssertionError("unexpected OTLP route")

    def check_scope(self, resource):
        if attributes(resource.resource.attributes).get("ros2.scope") != self.scope:
            raise AssertionError("unexpected observation scope")

    def coverage(self, visible, matched, code):
        return (self.counts.get("ros2.topic.publishers.visible") == visible
                and self.counts.get("ros2.topic.publishers.matched") == matched
                and self.counts.get("ros2.topic.coverage") == code)

    def drain(self, receiver):
        with receiver.changed:
            new = receiver.signals[self.consumed:]
            self.consumed = len(receiver.signals)
        for path, body in new:
            self.consume(path, body)
            if self.forward:
                self.forward(path, body)

    def finish(self):
        if self.counts.get("ros2.topic.observed.messages") != 1:
            raise AssertionError("expected one receipt on the late topic")
        if self.seen != self.expected.keys() or self.counts.get("profile_log_accepted", 0) != len(self.seen):
            raise AssertionError("missing record or inconsistent acceptance counter")
        filtered = self.counts.get("profile_log_filtered", 0)
        if (self.expected and filtered < 3) or (not self.expected and filtered):
            raise AssertionError("missing filtered log evidence")


def loopback(stack, scope):
    """Allocate an isolated receiver and local agent environment for this trial."""
    from qualification.recovery_smoke import Receiver, ThreadingHTTPServer

    receiver = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
    receiver.changed = threading.Condition()
    receiver.signals = []
    threading.Thread(target=receiver.serve_forever, daemon=True).start()
    stack.callback(receiver.server_close)
    stack.callback(receiver.shutdown)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OTEL_", "ROSKVA_"))}
    env.update(ROSKVA_SCOPE=scope, ROSKVA_PORT=str(port), ROSKVA_TOKEN=uuid4().hex, NO_PROXY="127.0.0.1",
               OTEL_EXPORTER_OTLP_ENDPOINT=f"http://127.0.0.1:{receiver.server_port}")
    return receiver, env


def check_config(output, domain, rmw, *, interval=0.25, logs=False):
    configs = []
    for line in output.splitlines():
        if line.startswith(b"{"):
            event = json.loads(line)
            if event.get("event") == "observer_config":
                configs.append(event)
    expected = dict(domain_id=domain, rmw=rmw, topic_qos="reliable", interval_s=interval, rosout=logs)
    if len(configs) != 1 or not expected.items() <= configs[0].items():
        raise AssertionError("observer configuration differs from the witness")


def shutdown(process):
    if process.poll() is None:
        process.send_signal(signal.SIGINT)
        try:
            process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            raise
    # A crashed CLI may have orphaned its observer and agent.
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    raise AssertionError("observation left children running")


def trial(cli, logs, rmw, dashboard=None):
    import rclpy
    from rcl_interfaces.msg import Log
    from rclpy.qos import QoSProfile, ReliabilityPolicy
    from std_msgs.msg import String

    scope = "live_" + uuid4().hex[:10]
    root = "/" + scope
    robot = root + "/robot1"
    topic = robot + "/scan"
    blocked = [robot + "/private/scan", root + "/robot10/scan"]
    logger = scope + ".robot1.nav"
    denied = logger + ".private.worker"
    other = scope + ".robot10.nav"
    secret = "drop_" + uuid4().hex
    outside = root + "/robot10"
    private = "private_" + uuid4().hex
    replacement = "replacement_" + uuid4().hex
    plan = robot + "/plan" if logs else None
    policy = ProfileEvidence(robot, logs, plan, 1.0 if dashboard else 0.25)
    evidence = Evidence(scope, topic, logger, [*blocked, outside, denied, other, secret, private, replacement],
                        logs, policy, dashboard.forward if dashboard else None)
    phases, coverage = [], []

    def create(stack, name, namespace):
        participant = rclpy.create_node(name, namespace=namespace, enable_rosout=False, start_parameter_services=False)
        stack.callback(participant.destroy_node)
        return participant

    with ExitStack() as stack:
        node = create(stack, "driver", robot + "/nav")
        sibling = create(stack, "driver", outside + "/nav")
        slot = stack.enter_context(ExitStack())
        node_rules = ""
        if logs:
            create(stack, private, robot + "/nav/private")
            planner = create(slot, "planner", robot).create_publisher(String, plan, 10)
            node_rules = f"""nodes:
  include: ["{policy.planner}", "{policy.waiting}", "{root}/*/nav/**"]
  exclude: ["{robot}/nav/private/**"]
"""
        excluded = [owner.create_publisher(String, name, 10) for owner, name in zip((node, sibling), blocked)]
        # A single writer avoids delivery ambiguity between logger test cases.
        writer = node.create_publisher(Log, "/rosout", 10)

        def publish_log(name, level, text):
            record = Log(name=name, level=level, msg=text)
            record.stamp.sec, record.stamp.nanosec = divmod(time.time_ns(), 10**9)
            writer.publish(record)

        receiver, env = loopback(stack, scope)
        if dashboard:
            env.update(ROSKVA_INSTANCE=scope, ROSKVA_ROBOT=dashboard.robot)
        profile = Path(stack.enter_context(tempfile.TemporaryDirectory())) / "live.yaml"
        topics = [root + "/**/scan", robot + "/*"]
        if plan:
            topics.append(plan)
        profile.write_text(f"""version: 1
namespaces: {{include: ["{robot}"]}}
{node_rules}topics:
  include: {json.dumps(topics)}
  exclude: ["{robot}/private/**"]
logs:
  enabled: true
  min_severity: WARN
  loggers:
    include: ["{scope}.robot1.**"]
    exclude: ["{logger}.private.**"]
""")
        cmd = [cli, "observe", "--config", profile, "--interval", str(policy.interval), "--topic-qos", "reliable"]
        cmd.append("--unix-logs" if logs else "--no-logs")
        console = stack.enter_context(tempfile.TemporaryFile())
        started = time.time()
        proc = stack.enter_context(subprocess.Popen(cmd, env=env, start_new_session=True,
                                                   stdout=console, stderr=subprocess.STDOUT))

        def readers(name):
            return sum(ep.node_name.startswith("roskva_observer_")
                       for ep in node.get_subscriptions_info_by_topic(name))

        def wait(label, ready):
            deadline = time.monotonic() + 15
            while True:
                if proc.poll() is not None:
                    raise RuntimeError(f"observer exited during {label}, code {proc.returncode}")
                if any(pub.get_subscription_count() for pub in excluded) or any(map(readers, blocked)):
                    raise AssertionError("attached to an excluded topic")
                if readers(topic) > 1 or readers("/rosout") > int(logs) or (plan and readers(plan) > 1):
                    raise AssertionError("duplicate or unauthorized reader")
                evidence.drain(receiver)
                result = ready()
                if result:
                    return result
                if time.monotonic() > deadline:
                    raise TimeoutError(f"no evidence for {label}")
                time.sleep(0.05)

        def witness(after, missing=False):
            expected = {policy.driver, outside + "/nav/driver"}
            if logs:
                expected.update([robot + "/nav/private/" + private,
                                 robot + "/" + replacement if missing else policy.planner])

            def confirmed():
                names = [ns.rstrip("/") + "/" + name for name, ns in node.get_node_names_and_namespaces()
                         if not name.startswith("roskva_observer_")]
                if plan and (readers(plan) != 1 or node.count_publishers(plan) != int(not missing)
                             or (not missing and planner.get_subscription_count() != 1)):
                    return False
                return sorted(names) == sorted(expected) and policy.sample(after, missing)

            poll, seen = wait("planner disappearance" if missing else "observer graph and presence", confirmed)
            status = subprocess.run([cli.with_name("roskva-agent"), "status"], env=env,
                                    capture_output=True, timeout=6)
            evidence.check_private(status.stdout + status.stderr)
            status.check_returncode()
            policy.check_status(json.loads(status.stdout), scope, poll, missing)
            return poll, seen

        try:
            first_poll, first_seen = witness(started)
            # Editing the original file must not alter the active session.
            profile.write_text("version: 1\n")

            def check_writers(*writers):
                visible, matched, code = coverage_sequence(rmw)[len(coverage)]
                wait(f"{visible} visible, {matched} matched writers",
                     lambda: readers(topic) == 1 and sum(w.get_subscription_count() for w in writers) == matched
                     and evidence.coverage(visible, matched, code))
                coverage.append(tuple(evidence.counts["ros2.topic." + field] for field in
                                      ("publishers.visible", "publishers.matched", "coverage")))

            weak = node.create_publisher(String, topic,
                                         QoSProfile(depth=10, reliability=ReliabilityPolicy.BEST_EFFORT))
            check_writers(weak)
            pub = node.create_publisher(String, topic, 10)
            check_writers(weak, pub)
            if not node.destroy_publisher(weak):
                raise AssertionError("incompatible publisher removal failed")
            check_writers(pub)
            if logs:
                # Keep the aggregate node count fixed across stable phases.
                # Discovery of the old participant may outlive its destruction.
                changed = time.time()
                slot.close()
                create(slot, replacement, robot)
                missing_poll, last_seen = witness(changed, missing=True)
            published = time.time()
            for blocked_writer in excluded:
                blocked_writer.publish(String(data=secret))
            pub.publish(String(data=secret))
            receipt_poll, retained = wait("receipt and node presence", lambda:
                                          evidence.counts.get("ros2.topic.observed.messages") == 1
                                          and policy.sample(published, missing=logs, receipt_since=published))
            if logs:
                if last_seen < first_seen or retained != last_seen:
                    raise AssertionError("last seen advanced or regressed while missing")
                wait("log reader", lambda: readers("/rosout") == 1 and writer.get_subscription_count() > 0)
                publish_log(logger, 30, "allowed-warning")
                wait("warning during planner absence", lambda: "allowed-warning" in evidence.seen)
                changed = time.time()
                slot.close()
                planner = create(slot, "planner", robot).create_publisher(String, plan, 10)
                recovered_poll, recovered = witness(changed)
                if recovered <= last_seen:
                    raise AssertionError("recovery did not advance last seen")
                phases = [policy.samples[poll] for poll in (first_poll, receipt_poll, recovered_poll)]
                print(f"PASS · {scope} · graph nodes 4 → 4 → 4 · planner visible {first_seen:.3f}, "
                      f"missing {missing_poll:.3f} (last seen {last_seen:.3f}), visible {recovered:.3f} · "
                      "waiting, wildcard, receipt and warning verified", flush=True)
            if not node.destroy_publisher(pub):
                raise AssertionError("fixture publisher removal failed")
            wait("wildcard retirement", lambda: readers(topic) == 0)
            if logs:
                for name, severity in [(logger, 20), (denied, 50), (other, 40)]:
                    before = evidence.counts.get("profile_log_filtered", 0)
                    publish_log(name, severity, secret)
                    wait("rejected log", lambda: evidence.counts.get("profile_log_filtered", 0) > before)
                publish_log(logger, 40, "allowed-error")
                wait("accepted log counters", lambda: evidence.counts.get("profile_log_accepted") == 2
                     and "allowed-error" in evidence.seen)
        finally:
            shutdown(proc)
            console.seek(0)
            output = console.read()
            evidence.check_private(output)
            evidence.drain(receiver)
        if proc.returncode not in (0, 130):
            raise RuntimeError(f"observer shutdown failed, code {proc.returncode}")
        check_config(output, int(env["ROS_DOMAIN_ID"]), rmw, interval=policy.interval, logs=logs)
        evidence.finish()
        print(f"PASS · {scope} · logs={logs} · {coverage}, one receipt, wildcard detached, "
              f"{len(evidence.seen)} logs accepted, {evidence.counts.get('profile_log_filtered', 0)} filtered")
        visible, matched, codes = map(list, zip(*coverage))
        summary = dict(scope=scope, logs=logs, accepted=len(evidence.seen),
                       filtered=evidence.counts.get("profile_log_filtered", 0),
                       receipts=evidence.counts["ros2.topic.observed.messages"],
                       visible=visible, matched=matched, coverage=codes, phases=phases,
                       retired=readers(topic) == 0, log_times=evidence.log_times)
        return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--roskva", type=Path, required=True)
    parser.add_argument("--domain", type=int, required=True, help="unused isolated ROS domain")
    parser.add_argument("--out", type=Path, help="write the measured phases and final result as JSON")
    parser.add_argument("--grafana", help="query these local Grafana panels after the live trial")
    parser.add_argument("--gateway", default="http://127.0.0.1:4318", help="local Collector for --grafana")
    args = parser.parse_args()
    if not 0 <= args.domain <= 230 or os.getenv("ROS_DISTRO") != "lyrical":
        parser.error("source ROS 2 Lyrical and specify an unused domain in 0–230")
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        if args.out.exists():
            parser.error("use a fresh evidence path")
    os.environ.update(ROS_DOMAIN_ID=str(args.domain), ROS_AUTOMATIC_DISCOVERY_RANGE="LOCALHOST")
    result = dict(passed=False, domain=args.domain, trials=[])
    try:
        import rclpy
        from rclpy.utilities import get_rmw_implementation_identifier

        cli = args.roskva.resolve(strict=True)
        result["agent_sha256"] = hashlib.sha256(cli.with_name("roskva-agent").read_bytes()).hexdigest()
        dashboard = None
        if args.grafana:
            from qualification.lgtm.profile_ros import Dashboard
            dashboard = Dashboard(args, cli.parent)
        with rclpy.init(args=[]):
            rmw = get_rmw_implementation_identifier()
            result["rmw"] = rmw
            print(f"Domain {args.domain} · {rmw}", flush=True)
            for logs in (False, True):
                result["trials"].append(trial(cli, logs, rmw, dashboard if logs else None))
        if dashboard:
            result["grafana"] = {"passed": False}
            dashboard.check(result["trials"][1], result["grafana"])
        result["passed"] = True
    except Exception as error:
        result["error"] = type(error).__name__
        raise
    finally:
        if args.out:
            with args.out.open("x") as output:
                json.dump(result, output, indent=2, allow_nan=False)
                output.write("\n")


if __name__ == "__main__":
    main()
