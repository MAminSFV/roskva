# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Compare stock and packaged rclcpp timer/service runtime behavior in one native trial."""

import argparse
import base64
from collections import Counter
from contextlib import ExitStack
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import secrets
import shutil
import socket
import sys
import tempfile
import time
import xml.etree.ElementTree as ET

import rclpy
from ament_index_python.packages import get_package_prefix
from composition_interfaces.srv import LoadNode
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from rclpy.utilities import get_rmw_implementation_identifier
from std_srvs.srv import Trigger

from evidence import Evidence, collector, free_port, send_health_marker, start
from handler_timing import DEADLINE_NS, LIMITS, check_schedule, compare, parse_witness, reset_bracket
from qualify import call, digest
from workload_process import mapped_files, workload_pid
from launch_profile import host_profile, select_launch

ARM = "/wheel/probe_arm"
PROBE = "/wheel/probe_service"
WITNESS = "/wheel/probe_witness"


class HandlerEvidence(Evidence):
    """Keep the whole-process per-kind histograms and the full decoded dispatch stream."""

    def __init__(self, wire=None):
        super().__init__(entity=None)
        self.histograms = {}
        self.health = {}
        self.export_count = 0
        self.wire = wire
        self.trace_ids = []
        self.resource = {}

    def record_body(self, route, body):
        if self.wire is not None:
            encoded = base64.b64encode(body).decode("ascii")
            with self.lock:
                self.wire.write(json.dumps({"path": route, "protobuf_base64": encoded}) + "\n")
                self.wire.flush()

    def ingest(self, body):
        self.record_body("/v1/traces", body)
        super().ingest(body)
        if self.wire is None:
            return
        request = ExportTraceServiceRequest.FromString(body)
        with self.lock:
            for resource in request.resource_spans:
                for scope in resource.scope_spans:
                    for span in scope.spans:
                        attributes = {kv.key: kv.value.string_value for kv in span.attributes}
                        self.trace_ids.append({"trace_id": span.trace_id.hex(), "span_id": span.span_id.hex(),
                                               "kind": attributes.get("ros2.kind"), "entity": attributes.get("ros2.entity"),
                                               "invocation": attributes.get("ros2.invocation"),
                                               "start_ns": span.start_time_unix_nano, "end_ns": span.end_time_unix_nano})

    def ingest_metrics(self, body):
        self.record_body("/v1/metrics", body)
        request = ExportMetricsServiceRequest.FromString(body)
        with self.lock:
            self.export_count += 1
            for resource in request.resource_metrics:
                self.resource = {a.key:a.value.string_value for a in resource.resource.attributes}
                for scope in resource.scope_metrics:
                    for metric in scope.metrics:
                        if metric.name == "ros2.callback.duration":
                            for point in metric.histogram.data_points:
                                dims = {a.key: a.value.string_value for a in point.attributes}
                                expected = {"ros2.boundary", "ros2.runtime", "ros2.kind"}
                                if (dims.keys() == expected and dims["ros2.runtime"] == "rclcpp"
                                        and dims["ros2.boundary"] == "ros2.executor.dispatch"):
                                    self.histograms[dims["ros2.kind"]] = point.count
                        elif metric.name == "ros2.collection.events":
                            for point in metric.sum.data_points:
                                reason = next(a.value.string_value for a in point.attributes if a.key == "reason")
                                self.health[reason] = point.as_int

    def state(self):
        with self.lock:
            return {"spans": list(self.spans), "histogram_counts_by_kind": dict(self.histograms),
                    "agent_health": dict(self.health), "metric_export_count": self.export_count}


def wait_until(check, label, seconds=12):
    deadline = time.monotonic() + seconds
    while not check():
        if time.monotonic() >= deadline:
            raise TimeoutError(label)
        time.sleep(0.05)


def health_marker(env, evidence, reason):
    # Demonstrate that the agent and metrics receiver are connected even on a stock run.
    deadline = time.monotonic() + 8
    while True:
        try:
            with socket.create_connection(("127.0.0.1", int(env["ROSKVA_PORT"])), timeout=0.4) as peer:
                send_health_marker(peer, env["ROSKVA_TOKEN"], reason)
            break
        except ConnectionRefusedError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)
    wait_until(lambda: evidence.state()["agent_health"].get(reason, 0) == 1, reason)


def verify_ledger(text, pid, expected):
    for kind, (identity, _, rows) in parse_witness(text).items():
        if identity["pid"] != pid:
            raise AssertionError(f"{kind} reported a different workload PID")
        if (identity["dispatches"], identity["callables"], len(rows)) != (expected, expected, expected):
            raise AssertionError(f"unexpected {kind} dispatch, callable or witness count")
        for row in rows:
            if (row.calls != 1 or not 0 < row.entry_before <= row.entry_after <= row.exit_before <= row.exit_after
                    or min(row.entry_unix, row.exit_unix) <= 0):
                raise AssertionError(f"{kind} witness has invalid call count or timestamps")


def tracked_service(spans, name):
    return [span for span in spans if span.get("ros2.kind") == "service" and span.get("ros2.entity") == name]


def process_coverage(state, pid, calls):
    spans = state["spans"]
    if not spans:
        return False
    kinds = Counter(span.get("ros2.kind") for span in spans)
    if kinds["timer"] != 6 or any(len(tracked_service(spans, k)) != n for k, n in calls.items()):
        return False
    if dict(kinds) != state["histogram_counts_by_kind"]:
        return False
    processes = {span.get("ros2.process.instance", "") for span in spans}
    ids = {span.get("ros2.invocation") for span in spans}
    if len(processes) != 1 or not next(iter(processes)).startswith(str(pid)+"-") or len(ids) != len(spans):
        raise AssertionError("dispatch stream mixed processes or repeated an invocation")
    target_timers = {span.get("ros2.entity.instance") for span in spans if span.get("ros2.kind") == "timer"}
    target_services = {span.get("ros2.entity.instance") for span in tracked_service(spans, PROBE)}
    if (len(target_timers) != 1 or len(target_services) != 1 or not all(target_timers | target_services)
            or target_timers & target_services):
        raise AssertionError("fixture timer and service require distinct stable entity instances")
    return True


def run(args):
    if os.getenv("ROS_DISTRO") != "lyrical":
        raise ValueError("activate a Lyrical runtime")
    output = args.output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    manifest_path = output.with_name(output.stem + ".manifest.json")
    if output.exists() or manifest_path.exists():
        raise ValueError("choose a new output path for each run")
    wire_path = args.wire_output.resolve() if args.wire_output else None
    if wire_path in (output, manifest_path) or (wire_path and wire_path.exists()):
        raise ValueError("choose a fresh wire-output path separate from the result and manifest")
    agent = Path(shutil.which(str(args.agent)) or args.agent).resolve(strict=True)
    stock = args.stock_runtime.absolute()
    provider = args.provider.resolve(strict=True)
    executable = "component_container.exe" if os.name == "nt" else "component_container"
    container = Path(get_package_prefix("rclcpp_components")) / "lib/rclcpp_components" / executable
    fixture_prefix = Path(get_package_prefix("roskva_wheel_components"))
    libraries = [p for p in fixture_prefix.rglob("*wheel_components*")
                 if p.is_file() and p.suffix in (".so", ".dll", ".dylib")]
    if len(libraries) != 1:
        raise ValueError(f"expected one stock-built wheel fixture, found {libraries}")
    domain = int(os.getenv("ROS_DOMAIN_ID", "197"))
    paths = {"agent": agent, "container": container, "fixture": libraries[0], "stock": stock,
             "provider": provider, "runner": Path(__file__), "scorer": Path(__file__).with_name("handler_timing.py"),
             "limits": args.limits.resolve(strict=True)}
    if args.bundle:
        paths.update(launcher=args.bundle/"launch_profile.py", profile=args.bundle/"profile.json")
    fingerprints = {name: digest(path) for name, path in paths.items()}
    limits = json.loads(paths["limits"].read_bytes())
    manifest = {"utc": datetime.now(timezone.utc).isoformat(), "command": [sys.executable, *sys.argv],
                "host": host_profile(), "os": platform.platform(), "rmw": get_rmw_implementation_identifier(),
                "rclcpp": ET.parse(Path(get_package_prefix("rclcpp"))/"share/rclcpp/package.xml").findtext("version"),
                "domain": domain, "ordinary": args.ordinary, "executor": args.executor, "sample_rate": 1,
                "limits": limits, "expected_timer_calls": 6, "expected_service_calls": 6,
                "schedule_deadline_ns": DEADLINE_NS if args.check_schedule else None,
                "wait_for_service_seconds": 30, "service_response_deadline_seconds": 5,
                "export_deadline_seconds": 12, "paths": {k: str(v) for k,v in paths.items()},
                "scope": args.scope, "wire_output": str(wire_path) if wire_path else None,
                "hashes_before": fingerprints}
    if args.bundle:
        manifest["runtime_profile"] = json.loads(paths["profile"].read_bytes())["runtime"]
    manifest_path.write_text(json.dumps(manifest, indent=2)+"\n")
    result = {"run_manifest": manifest_path.name, "ordinary_launch": args.ordinary,
              "executor": args.executor, "responses": [], "witness": None}
    if wire_path:
        wire_path.parent.mkdir(parents=True, exist_ok=True)
    wire = wire_path.open("x", encoding="utf-8") if wire_path else None
    evidence = HandlerEvidence(wire)
    try:
        with ExitStack() as stack:
            env = {k:v for k,v in os.environ.items() if not k.startswith(("ROSKVA_", "OTEL_"))}
            env.update(ROS_DOMAIN_ID=str(domain), ROS_AUTOMATIC_DISCOVERY_RANGE="LOCALHOST",
                       ROSKVA_SAMPLE_RATE="1", ROSKVA_SCOPE=args.scope,
                       ROSKVA_TOKEN=secrets.token_hex(32), ROSKVA_PORT=str(free_port()),
                       OTEL_EXPORTER_OTLP_ENDPOINT=collector(stack,evidence), NO_PROXY="127.0.0.1")
            start(stack, [str(agent),"serve"],env)
            health_marker(env,evidence,"handler_trial_started")
            directory = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            report = directory / "loaded-runtime"
            env["ROSKVA_NATIVE_REPORT"] = str(report)
            launch = ([str(container)] if args.ordinary else
                      [sys.executable, str(paths["launcher"]), "run", "--strict", "--"])
            arguments = ["--executor-type",args.executor, "--ros-args", "-r","__node:=wheel_container"]
            if args.check_schedule:
                env["ROSKVA_TEST_STALL_ARM"] = "1"
                if not args.ordinary:
                    # Probe a dispatch-qualified candidate before issuing deadline
                    # capability. Never mark an untested operator profile as verified.
                    launch, env = select_launch(paths["profile"], container, stock, provider,
                                                arguments, environment=env)
                    env["ROSKVA_TIMER_DEADLINE_NS"] = str(DEADLINE_NS)
            workload = start(stack,[*launch, *arguments],env)
            pid = workload_pid(stack,workload,container,not args.ordinary)
            result["workload_pid"] = pid
            rclpy.init(args=[], domain_id=domain)
            stack.callback(rclpy.try_shutdown)
            node = rclpy.create_node("qualify_handlers", enable_rosout=False, start_parameter_services=False)
            stack.callback(node.destroy_node)
            loader = node.create_client(LoadNode,"/wheel_container/_container/load_node")
            req = LoadNode.Request()
            req.package_name, req.plugin_name = "roskva_wheel_components","wheel::BoundaryProbe"
            loaded = call(node, loader, req)
            result["component"] = loaded.full_node_name
            maps = mapped_files(pid)
            mapping = {name:any(p.exists() and paths[name].samefile(p) for p in maps)
                       for name in ("stock","provider","fixture","container")}
            result["mapped_files_verified"] = mapping
            if not (mapping["container"] and mapping["fixture"] and mapping["stock"] == args.ordinary
                    and mapping["provider"] != args.ordinary):
                raise RuntimeError("workload module mappings disagree with the requested runtime and fixture")
            clients = {name:node.create_client(Trigger,name) for name in (ARM,PROBE,WITNESS)}
            calls = Counter()
            def trigger(name):
                calls[name] += 1
                response = call(node,clients[name],Trigger.Request())
                result["responses"].append({"service":name,"success":bool(response.success),"message":response.message})
                return response.message

            verify_ledger(trigger(WITNESS),pid,0)
            if not args.ordinary:
                wait_until(lambda: len(tracked_service(evidence.snapshot(), WITNESS)) == 1,
                           "pre-arm dispatch did not reach the OTLP receiver")
            if trigger(ARM) != "armed":
                raise AssertionError("unexpected one-shot arm reply")
            for sequence in range(1,7):
                if trigger(PROBE) != str(sequence):
                    raise AssertionError(f"unexpected probe_service reply for {sequence}")
            deadline = time.monotonic()+5
            while True:
                witness = trigger(WITNESS)
                result["witness"] = witness
                fields = parse_witness(witness)
                if all(identity["dispatches"] >= 6 for identity, _, _ in fields.values()):
                    break
                if time.monotonic() >= deadline:
                    raise TimeoutError("fixture did not complete its six handlers")
                time.sleep(0.04)
            verify_ledger(witness,pid,6)
            result["driver_call_counts"] = dict(calls)
            if not args.ordinary:
                wait_until(lambda: process_coverage(evidence.state(),pid,calls),
                           "missing exact timer/service spans or whole-process histogram counts")
                report_pid, name = report.read_text().split("\n",1)
                result["reported_runtime"] = {"pid":int(report_pid),"path":name}
                if int(report_pid) != pid or not provider.samefile(Path(name)):
                    raise RuntimeError("reported provider differs from the mapped workload")
            elif report.exists():
                raise AssertionError("ordinary stock launch produced a provider load marker")
            # The marker round trip gives stock and traced launches a bounded, observed flush.
            health_marker(env,evidence,"handler_trial_drained")
        state = evidence.state()
        if args.ordinary:
            if state["spans"] or state["histogram_counts_by_kind"]:
                raise AssertionError("stock trial produced callback telemetry")
            if args.check_schedule:
                reset_bracket(result["witness"], limits)
        else:
            if not process_coverage(state,pid,calls):
                raise AssertionError("final spans and kind histogram counts disagree")
            result["outer_timing"] = compare(result["witness"], state["spans"], limits)
            if result["outer_timing"]["verdict"] != "pass":
                raise AssertionError("timer/service outer timing did not pass")
            if args.check_schedule:
                result["timer_schedule"] = check_schedule(result["witness"], state["spans"], limits)
        result["verdict"] = "pass"
    except BaseException as error:
        result.update(verdict="fail", error={"type":type(error).__name__,"detail":str(error)})
        raise
    finally:
        if wire is not None:
            wire.close()
            result.update(trace_ids=evidence.trace_ids, resource=evidence.resource, wire_sha256=digest(wire_path))
        result["finished_at_utc"] = datetime.now(timezone.utc).isoformat()
        result.update(evidence.state())
        result["hashes_after"] = {name: digest(path) if path.is_file() else None for name,path in paths.items()}
        result["unchanged_hashes_verified"] = result["hashes_after"] == fingerprints
        if not result["unchanged_hashes_verified"]:
            result.update(verdict="fail", integrity_error="trial input changed")
        output.write_text(json.dumps(result, indent=2)+"\n")
    if result["verdict"] != "pass":
        raise RuntimeError(str(output))
    print("PASS: verified",args.executor,"ordinary stock" if args.ordinary else "packaged provider",output)


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", required=True, type=Path)
    parser.add_argument("--executor", choices=["single-threaded","multi-threaded"], required=True)
    parser.add_argument("--stock-runtime", required=True, type=Path)
    parser.add_argument("--provider", required=True, type=Path)
    mode=parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--ordinary", action="store_true")
    mode.add_argument("--bundle", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--wire-output", type=Path, help="fresh NDJSON file with exact OTLP metrics and traces")
    parser.add_argument("--check-schedule", action="store_true", help="require steady timer deadline evidence")
    parser.add_argument("--scope", default="native-handler-trial", help="ros2.scope on all agent outputs")
    parser.add_argument("--limits", type=Path, default=LIMITS)
    opts=parser.parse_args()
    if not __debug__:
        parser.error("enable Python assertions for a qualification run")
    run(opts)
