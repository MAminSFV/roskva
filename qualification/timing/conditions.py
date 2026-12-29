# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Run V5 graph, selected-topic and gateway-outage cases against an existing baseline."""
import argparse
import hashlib
from collections import Counter
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import threading
import time

from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "verification"))
from recovery_smoke import Receiver, start_agent, wait_for
from ros_lifecycle import terminate
from timing.collection_usage import CollectionUsage, enable_traffic_counts, note_request
from timing.saturation import InputPressure


class Gateway(Receiver):
    def do_POST(self):
        note_request(self.server, self.path, int(self.headers["Content-Length"]))
        if not self.server.refusing.is_set():
            return super().do_POST()
        self.rfile.read(int(self.headers["Content-Length"]))
        with self.server.changed:
            self.server.rejected[self.path] += 1
        self.send_response(503)
        self.send_header("Content-Length", "0")
        self.end_headers()


def metric_values(receiver, metric_name, labels):
    with receiver.changed:
        blobs = [data for path, data in receiver.signals if path == "/v1/metrics"]
    values = []
    for blob in blobs:
        for resource in ExportMetricsServiceRequest.FromString(blob).resource_metrics:
            for scope in resource.scope_metrics:
                for metric in scope.metrics:
                    if metric.name == metric_name:
                        for point in getattr(metric, metric.WhichOneof("data")).data_points:
                            attrs = {a.key: a.value.string_value for a in point.attributes}
                            if all(attrs.get(k) == v for k, v in labels.items()):
                                values.append(point.as_int)
    return values


def run_case(mode, agent, out, base, profile, limits, run_timeout):
    directory = out / mode
    checks = {}
    report = {"mode": mode, "checks": checks}
    with ExitStack() as stack:
        receiver = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
        receiver.changed = threading.Condition()
        enable_traffic_counts(receiver)
        receiver.signals = []
        receiver.refusing = threading.Event()
        receiver.rejected = Counter()
        threading.Thread(target=receiver.serve_forever, daemon=True).start()
        stack.callback(receiver.server_close)
        stack.callback(receiver.shutdown)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        env = {k: v for k, v in os.environ.items() if not k.startswith(("OTEL_", "ROSKVA_"))}
        env.update(ROSKVA_TOKEN=secrets.token_hex(32), ROSKVA_PORT=str(port),
                   OTEL_EXPORTER_OTLP_ENDPOINT=f"http://127.0.0.1:{receiver.server_port}", NO_PROXY="127.0.0.1")
        process = start_agent(agent, env)
        observed_processes = {"agent": process.pid, "gateway_harness": os.getpid()}
        stack.callback(terminate, process)
        cmd = [sys.executable, str(ROOT / "verification/timing/bench.py"), "--limits", str(limits),
               "--baseline", str(base), "--out", str(directory)]
        if mode in ("outage", "saturated"):
            if mode == "outage":
                receiver.refusing.set()
            else:
                from rclpy.clock import Clock, ClockType
                clock = Clock(clock_type=ClockType.STEADY_TIME)
                pressure = InputPressure(env, receiver, json.loads(limits.read_bytes())["periods"],
                                         lambda: clock.now().nanoseconds)
                pressure.thread.start()
                stack.callback(pressure.close)
            regime = "gateway-outage" if mode == "outage" else "saturated"
            cmd += ["--mode", "callback", "--regime", regime, "--launcher-argv", json.dumps([
                sys.executable, str(ROOT / "launch/roskva.py"), "run", "--strict", "--profile", str(profile)])]
        else:
            observer_args = [sys.executable, "-m", "observer", "--interval", "0.2"]
            if mode == "selected":
                observer_args.extend(["--topic", "/timing/ticks=std_msgs/msg/Int64"])
            observer = subprocess.Popen(observer_args, env=env, cwd=ROOT)
            observed_processes["observer"] = observer.pid
            stack.callback(terminate, observer)
            wait_for(receiver, "/v1/metrics", "ros2.graph.nodes")
            cmd += ["--mode", mode]
        with CollectionUsage(observed_processes, receiver) as usage:
            checks["workload_budgets"] = subprocess.run(cmd, env=env, timeout=run_timeout).returncode == 0
        report["collection_usage"] = usage.report()
        if mode == "saturated":
            witness_path = directory / "witness.json"
            raw = json.loads(witness_path.read_bytes()) if witness_path.is_file() else {}
            pressure_checks, report["input_pressure"] = pressure.finish(raw, metric_values)
            checks.update(pressure_checks)
            report["experimental_condition"] = (
                "Four authenticated loopback streams offer fixed 1,024-record bursts. "
                "Each admitted fixture record increments its OTLP counter once. A later fence follows socket drain. "
                "input_full covers all producers, including workload telemetry. The fixture sends no further load "
                "during the tail of the timed workload.")
        elif mode == "outage":
            receiver.refusing.clear()
            with receiver.changed:
                assert receiver.changed.wait_for(
                    lambda: max(metric_values(receiver, "ros2.collection.events", {"reason": "export_failed"}),
                                default=0) > 0, timeout=15
                ), "no positive loss counter after gateway recovery"
            checks["callback_trace_requests_refused"] = receiver.rejected["/v1/traces"] > 0
            checks["metric_export_recovers"] = True
            report["http_503_responses"] = dict(receiver.rejected)
            report["experimental_condition"] = "The local agent ran throughout. The gateway returned HTTP 503 for every request during the workload and HTTP 200 after it exited."
        else:
            graph = metric_values(receiver, "ros2.graph.nodes", {})
            report["graph_nodes_max"] = max(graph, default=0)
            # The observer deliberately excludes itself from graph counts.
            checks["observed_live_wheel"] = report["graph_nodes_max"] == 1
            counts = metric_values(receiver, "ros2.topic.observed.messages", {"ros2.topic": "/timing/ticks"})
            if mode == "selected":
                # Allow the observer and exporter to deliver the final cumulative count.
                expected = len(json.loads((directory / "witness.json").read_bytes())["rows"])
                deadline = time.monotonic() + 5
                while max(counts, default=0) < expected and time.monotonic() < deadline:
                    time.sleep(0.1)
                    counts = metric_values(receiver, "ros2.topic.observed.messages", {"ros2.topic": "/timing/ticks"})
                checks["all_published_ticks_observed"] = max(counts, default=0) == expected
                report["witness_publications"] = expected
                report["observed_receipts_max"] = max(counts, default=0)
            else:
                checks["graph_only_unselected_topic"] = not counts
    (directory / "capture-evidence.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report))
    return all(checks.values())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limits", type=Path, default=ROOT / "verification/timing/example-limits.json",
                        help="same predeclared workload limits as the baseline")
    for name in ("agent", "out", "baseline", "profile"):
        parser.add_argument("--" + name, required=True, type=Path)
    parser.add_argument("--modes", nargs="+", choices=("graph", "selected", "outage", "saturated"),
                        default=("graph", "selected", "outage"))
    args = parser.parse_args()
    limits_bytes = args.limits.read_bytes()
    baseline = json.loads(args.baseline.read_bytes())
    if hashlib.sha256(limits_bytes).hexdigest() != baseline["identity"]["limits_sha256"]:
        parser.error("workload limits differ from the recorded baseline")
    args.out.mkdir(parents=True, exist_ok=False)
    limits = args.out.resolve() / "workload-limits.json"
    limits.write_bytes(limits_bytes)
    run_timeout = 70 + json.loads(limits_bytes)["periods"] * 0.01
    results = [run_case(mode, args.agent.resolve(), args.out.resolve(), args.baseline.resolve(),
                        args.profile.resolve(), limits, run_timeout)
               for mode in dict.fromkeys(args.modes)]
    sys.exit(int(not all(results)))
