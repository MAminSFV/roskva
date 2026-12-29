# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Compare OTLP timer spans with the 100 Hz wheel witness using a native ROS runtime."""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import threading
import time
from http.server import ThreadingHTTPServer

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

from startup_smoke import adapter_files

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "verification"))
from recovery_smoke import Receiver, start_agent
from timing.bench import DEFAULT_TOLERANCE_NS
from timing.callable_audit import CLOCK_BUDGET_NS, audit
from timing.collection_usage import CollectionUsage, enable_traffic_counts, note_request



class CountingReceiver(Receiver):
    def do_POST(self):
        note_request(self.server, self.path, int(self.headers["Content-Length"]))
        super().do_POST()


def decoded_spans(receiver):
    records = []
    with receiver.changed:
        messages = list(receiver.signals)
    for route, data in messages:
        if route != "/v1/traces":
            continue
        request = ExportTraceServiceRequest.FromString(data)
        for resource in request.resource_spans:
            for scope in resource.scope_spans:
                for span in scope.spans:
                    attrs = {a.key: a.value.string_value for a in span.attributes}
                    if span.name != "ros2.callback.invoke" or attrs.get("ros2.kind") != "timer":
                        raise ValueError(f"unexpected span {span.name}")
                    records.append({"invocation": int(attrs["ros2.invocation"]),
                                    "process": attrs["ros2.process.instance"], "entity": attrs["ros2.entity"],
                                    "runtime": attrs["ros2.runtime"], "outcome": attrs["ros2.outcome"],
                                    "trace_id": span.trace_id.hex(), "span_id": span.span_id.hex(),
                                    "start": span.start_time_unix_nano, "end": span.end_time_unix_nano,
                                    "duration_ns": span.end_time_unix_nano - span.start_time_unix_nano})
    return sorted(records, key=lambda span: span["invocation"])


def experiment(agent_path, output, tolerance_ns, limits_path, *, product=None):
    output.mkdir(parents=True, exist_ok=False)
    limits = output / "workload-limits.json"
    limits.write_bytes(limits_path.read_bytes())
    run_timeout = 60 + json.loads(limits.read_bytes())["periods"] * 0.01
    runtime = product or ROOT
    launcher = [sys.executable, str(runtime / "launch/roskva.py")]
    profile = output / "profile.json"
    profile.write_bytes(subprocess.check_output([*launcher, "profile"]))
    bench = [sys.executable, str(runtime / "verification/timing/bench.py"), "--limits", str(limits)]
    # An installed archive must pass its shipped strict profile selection.
    traced = [*launcher, "run", "--strict"] + ([] if product else ["--profile", str(profile)])
    identity = {"agent_sha256": hashlib.sha256(agent_path.read_bytes()).hexdigest(),
                "duration_tolerance_ns": tolerance_ns, "ros_domain_id": os.getenv("ROS_DOMAIN_ID"),
                "sample_rate": 1, "export_deadline_s": 15}
    probe = ROOT / "verification/timing/callable_probe.py"
    baseline_options = ["--launcher-argv", json.dumps([sys.executable, str(probe), str(output / "off-edges.json")])]
    traced.extend([str(probe), str(output / "callback-edges.json")])
    paths = [probe, Path(__file__), ROOT / "verification/timing/callable_audit.py",
             runtime / "verification/timing/bench.py", runtime / "verification/timing/wheel.py",
             Path(launcher[1]), runtime / "launch/rclpy_provider.py", runtime / "shared_io/roskva_wire.py",
             *adapter_files(runtime), *sorted((runtime / "launch/profiles").glob("*.json"))]
    identity.update(clock_budget_ns=CLOCK_BUDGET_NS, duration_boundary="callable", python_probe="CPython local PY_START/PY_RETURN for wheel.tick",
                    inputs_sha256={str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths})
    (output / "duration-limits.json").write_text(json.dumps(identity, indent=2) + "\n")
    baseline = subprocess.run([*bench, "--mode", "off", "--out", str(output / "off"), *baseline_options], timeout=run_timeout)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    receiver = ThreadingHTTPServer(("127.0.0.1", 0), CountingReceiver)
    receiver.changed = threading.Condition()
    enable_traffic_counts(receiver)
    receiver.signals = []
    drain = threading.Thread(target=receiver.serve_forever, daemon=True)
    drain.start()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ROSKVA_", "OTEL_"))}
    env.update(ROSKVA_PORT=str(port), ROSKVA_TOKEN=secrets.token_hex(32),
               OTEL_EXPORTER_OTLP_ENDPOINT=f"http://127.0.0.1:{receiver.server_port}", NO_PROXY="127.0.0.1")
    agent = None
    try:
        agent = start_agent(agent_path, env)
        with CollectionUsage({"agent": agent.pid, "gateway_harness": os.getpid()}, receiver) as usage:
            callback = subprocess.run([*bench, "--mode", "callback", "--out", str(output / "callback"),
                                       "--baseline", str(output / "off/result.json"), "--launcher-argv",
                                       json.dumps(traced)],
                                      env=env, timeout=run_timeout)
        (output / "collection-usage.json").write_text(json.dumps(usage.report(), indent=2) + "\n")
        witness = json.loads((output / "callback/witness.json").read_bytes())
        expected = len(witness["rows"]) + len(witness["outside_window_rows"])
        until = time.monotonic() + identity["export_deadline_s"]
        while len(decoded_spans(receiver)) < expected and time.monotonic() < until:
            time.sleep(0.1)
        spans = decoded_spans(receiver)
    finally:
        if agent is not None:
            agent.terminate()
            try:
                agent.wait(timeout=8)
            except subprocess.TimeoutExpired:
                agent.kill()
                agent.wait(timeout=5)
        receiver.shutdown()
        receiver.server_close()
        drain.join(timeout=2)
    ids = [s["invocation"] for s in spans]
    (output / "otlp-timer-spans.json").write_text(json.dumps(spans, separators=(",", ":")) + "\n")
    with (output / "otlp.ndjson").open("x") as stream:
        for route, body in receiver.signals:
            stream.write(json.dumps({"path": route, "protobuf_base64": base64.b64encode(body).decode()}) + "\n")
    differences = []
    audit_errors = {}
    for mode, selected in (("off", None), ("callback", spans)):
        try:
            edges = json.loads((output / f"{mode}-edges.json").read_bytes())
            body = json.loads((output / mode / "witness.json").read_bytes())
            result = audit(body, edges, selected, tolerance_ns, CLOCK_BUDGET_NS)
        except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
            audit_errors[mode] = str(exc)
            continue
        (output / f"{mode}-audit.json").write_text(json.dumps(result, separators=(",", ":")) + "\n")
        if mode == "callback":
            differences = [abs(row["provider_minus_python_ns"]) for row in result["rows"]]
    checks = {"workload_off": baseline.returncode == 0, "workload_callback": callback.returncode == 0,
              "callable_witness": not audit_errors,
              "count": len(spans) == expected > 0, "consecutive_ids": ids == list(range(1, len(ids) + 1)),
              "single_entity_and_process": len({(s["process"], s["entity"]) for s in spans}) == 1,
              "runtime_outcome": all(s["runtime"] == "rclpy" and s["outcome"] == "ok" for s in spans),
              "duration_within_tolerance": bool(differences) and max(differences) <= tolerance_ns}
    report = {"checks": checks, "audit_errors": audit_errors, "measured_invocations": len(witness["rows"]),
              "outside_window_invocations": len(witness["outside_window_rows"]), "spans": len(spans),
              "max_duration_error_ns": max(differences, default=None)}
    (output / "duration-result.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))
    return int(not all(checks.values()))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", type=Path, required=True)
    parser.add_argument("--limits", type=Path, default=ROOT / "verification/timing/example-limits.json",
                        help="predeclared workload limits for the target hardware")
    parser.add_argument("--out", type=Path, required=True, help="new evidence directory")
    parser.add_argument("--tolerance-ns", type=int, default=DEFAULT_TOLERANCE_NS)
    parser.add_argument("--product-root", type=Path, help="use an extracted release and its shipped rclpy profile")
    parser.add_argument("--callable-probe", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.tolerance_ns < 0:
        parser.error("duration tolerance must be nonnegative")
    if args.product_root:
        args.product_root = args.product_root.resolve(strict=True)
        if args.agent.resolve() != (args.product_root / "roskva-agent").resolve():
            parser.error("--agent must select the executable in the extracted product")
    sys.exit(experiment(args.agent.resolve(), args.out.resolve(), args.tolerance_ns, args.limits,
                        product=args.product_root))
