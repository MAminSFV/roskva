# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""V11: interrupt the release agent while one prebuilt composed wheel keeps running."""
import argparse
import base64
from contextlib import ExitStack
import json
import os
from pathlib import Path
import secrets
import sys
import tempfile
import threading
import time

import rclpy
from composition_interfaces.srv import LoadNode
from rcl_interfaces.msg import Parameter, ParameterType, ParameterValue
from std_srvs.srv import Trigger
from rclpy.utilities import get_rmw_implementation_identifier
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

from evidence import collector, free_port, start
from qualify import call, digest, host_profile
from workload_process import workload_pid
from ament_index_python.packages import get_package_prefix


def attributes(message):
    return {pair.key: pair.value.string_value for pair in message.attributes}


class Sessions:
    def __init__(self, wire):
        self.wire = wire
        self.condition = threading.Condition()
        self.ticks = {}
        self.health = {}

    def record(self, path, body):
        if self.wire:
            self.wire.write(json.dumps({"path": path, "protobuf_base64": base64.b64encode(body).decode()}) + "\n")
            self.wire.flush()

    def ingest(self, body):
        with self.condition:
            self.record("/v1/traces", body)
            for resource in ExportTraceServiceRequest.FromString(body).resource_spans:
                agent = attributes(resource.resource)["service.instance.id"]
                for scope in resource.scope_spans:
                    for span in scope.spans:
                        fields = attributes(span)
                        if span.name == "ros2.executor.dispatch" and fields.get("ros2.entity") == "/wheel/ticks":
                            self.ticks.setdefault(agent, []).append({
                                "process": fields["ros2.process.instance"], "invocation": fields["ros2.invocation"],
                                "start_unix_ns": span.start_time_unix_nano})
            self.condition.notify_all()

    def ingest_metrics(self, body):
        with self.condition:
            self.record("/v1/metrics", body)
            for resource in ExportMetricsServiceRequest.FromString(body).resource_metrics:
                agent = attributes(resource.resource)["service.instance.id"]
                for scope in resource.scope_metrics:
                    for metric in scope.metrics:
                        if metric.name == "ros2.collection.events":
                            counts = self.health.setdefault(agent, {})
                            for point in metric.sum.data_points:
                                counts[attributes(point)["reason"]] = point.as_int
            self.condition.notify_all()

    def until(self, predicate, deadline, message):
        with self.condition:
            if not self.condition.wait_for(predicate, max(0, deadline - time.monotonic())):
                raise AssertionError(message)


def run(agent, bundle, output, wire_output=None):
    container = Path(get_package_prefix("rclcpp_components")) / "lib/rclcpp_components" / (
        "component_container.exe" if os.name == "nt" else "component_container")
    runtime = bundle / "lib" / {"win32": "rclcpp.dll", "linux": "librclcpp.so", "darwin": "librclcpp.dylib"}[sys.platform]
    with ExitStack() as stack:
        wire = stack.enter_context(wire_output.open("x")) if wire_output else None
        sessions = Sessions(wire)
        temp = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        report = temp / "loaded-runtime"
        env = {k: v for k, v in os.environ.items() if not k.startswith(("OTEL_", "ROSKVA_"))}
        env.update(ROSKVA_TOKEN=secrets.token_hex(24), ROSKVA_PORT=str(free_port()), ROSKVA_SAMPLE_RATE="1",
                   ROSKVA_NATIVE_REPORT=str(report), OTEL_EXPORTER_OTLP_ENDPOINT=collector(stack, sessions))
        first = start(stack, [str(agent)], env)
        workload = start(stack, [sys.executable, str(bundle / "launch_profile.py"), "run", "--strict", "--",
                                 "--ros-args", "-r", "__node:=recovery_container"], env)
        pid = workload_pid(stack, workload, container, True)
        rclpy.init()
        stack.callback(rclpy.try_shutdown)
        node = rclpy.create_node("wheel_recovery_test")
        stack.callback(node.destroy_node)
        loader = node.create_client(LoadNode, "/recovery_container/_container/load_node")
        for plugin in ("wheel::Controller", "wheel::Source"):
            req = LoadNode.Request(package_name="roskva_wheel_components", plugin_name=plugin)
            req.extra_arguments = [Parameter(name="use_intra_process_comms",
                value=ParameterValue(type=ParameterType.PARAMETER_BOOL, bool_value=True))]
            call(node, loader, req)
        step, state = [node.create_client(Trigger, f"/wheel/{name}") for name in ("step", "state")]
        for i in (1, 2):
            assert call(node, step, Trigger.Request()).message == str(i)
        sessions.until(lambda: any(len(rows) == 2 for rows in sessions.ticks.values()), time.monotonic() + 15,
                       "missing initial subscription dispatches")
        original, rows = next(iter(sessions.ticks.items()))
        before = rows[-1].copy()
        # Kill only our agent while the third step has an outstanding ROS request.
        pending = step.call_async(Trigger.Request())
        assert not pending.done()
        first.kill()
        first.wait(timeout=5)
        rclpy.spin_until_future_complete(node, pending, timeout_sec=5)
        assert pending.done() and pending.result().message == "3"
        last_offline = 303
        for i in range(4, last_offline + 1):
            assert call(node, step, Trigger.Request()).message == str(i)
        witness = call(node, state, Trigger.Request()).message
        assert f"received={last_offline} last={last_offline} intra=true dispatches={last_offline} " in witness, witness
        began = time.monotonic()
        deadline = began + 15
        second = start(stack, [str(agent)], env)
        sessions.until(lambda: any(key != original and c.get("native_capture_loss", 0) > 0
                                   and c.get("rclcpp_provider_ready", 0) > 0 for key, c in sessions.health.items()),
                       deadline, "replacement agent did not observe the surviving provider and its capture loss")
        restarted = next(key for key, counts in sessions.health.items() if key != original and counts.get("native_capture_loss"))
        cut = time.time_ns()
        assert call(node, step, Trigger.Request()).message == str(last_offline + 1)
        sessions.until(lambda: any(r["start_unix_ns"] >= cut for r in sessions.ticks.get(restarted, [])),
                       deadline, "missing fresh post-recovery invocation")
        fresh = next(r for r in sessions.ticks[restarted] if r["start_unix_ns"] >= cut)
        assert before["process"] == fresh["process"] and fresh["invocation"] != before["invocation"]
        final = call(node, state, Trigger.Request()).message
        assert f"received={last_offline + 1} last={last_offline + 1} intra=true " in final
        actual_pid, loaded = report.read_text().split("\n", 1)
        assert pid == int(actual_pid) and Path(loaded).samefile(runtime)
        assert workload.poll() is None and second.poll() is None and first.pid != second.pid
        gaps = sessions.health[restarted].get("producer_connection_gap", 0)
        results = {"host": host_profile(), "rmw": get_rmw_implementation_identifier(), "executor": "single-threaded", "delivery": "intra",
                   "agent_sha256": digest(agent), "provider_sha256": digest(runtime), "workload_pid": pid,
                   "first_agent_instance": original, "new_agent_instance": restarted,
                   "before": before, "fresh_post_restart": fresh, "known_capture_losses": sessions.health[restarted]["native_capture_loss"],
                   "reported_connection_gaps": gaps,
                   "in_flight_delivery_extent": "unknown" if gaps else "not reported", "offline_witness": witness, "post_restart_witness": final,
                   "recovery_deadline_s": 15, "observed_recovery_s": round(time.monotonic() - began, 4)}
        output.write_text(json.dumps(results, indent=2))
        assert gaps > 0, "replacement agent never exposed the producer connection gap"
        print(f"Live composed C++ recovery passed; saved {output}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", type=Path, required=True)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--wire-output", type=Path, help="new file for original OTLP trace and metric requests")
    args = parser.parse_args()
    run(args.agent.resolve(strict=True), args.bundle.resolve(strict=True), args.output, args.wire_output)
