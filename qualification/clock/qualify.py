# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Check live Lyrical service timing, clock provenance and sampling against independent DDS metadata."""

import argparse
import base64
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
from http.server import ThreadingHTTPServer
import platform
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
from zipfile import ZipFile

from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

ROOT = Path(__file__).resolve().parents[2]
from gate import GATE_SECONDS, write_json


def decode(signals, namespace):
    spans, histogram, health, logs = [], {}, {}, {}
    for route, data in signals:
        if route == "/v1/traces":
            for resource in ExportTraceServiceRequest.FromString(data).resource_spans:
                for scope in resource.scope_spans:
                    for span in scope.spans:
                        if span.kind != span.SPAN_KIND_CLIENT:
                            raise AssertionError("unexpected span kind in isolated domain")
                        spans.append((span.name, span.start_time_unix_nano, span.end_time_unix_nano))
        elif route == "/v1/metrics":
            for resource in ExportMetricsServiceRequest.FromString(data).resource_metrics:
                for scope in resource.scope_metrics:
                    for metric in scope.metrics:
                        if metric.name == "ros2.service.round_trip.duration":
                            for point in metric.histogram.data_points:
                                name = next(a.value.string_value for a in point.attributes if a.key == "ros2.service")
                                histogram[name] = point.count
                        if metric.name == "ros2.collection.events":
                            for point in metric.sum.data_points:
                                reason = next(a.value.string_value for a in point.attributes if a.key == "reason")
                                health[reason] = point.as_int
        elif route == "/v1/logs":
            for resource in ExportLogsServiceRequest.FromString(data).resource_logs:
                for scope in resource.scope_logs:
                    for log in scope.log_records:
                        name = log.body.string_value
                        if name.startswith(namespace + "/"):
                            attrs = {a.key: a.value for a in log.attributes}
                            if name in logs:
                                raise AssertionError("duplicate fixture log")
                            logs[name] = {"time_ns": log.time_unix_nano, "observed_ns": log.observed_time_unix_nano,
                                          "clock": attrs["ros2.clock"].string_value,
                                          "source_ns": attrs["ros2.source_stamp_ns"].int_value}
    return {"spans": spans, "histogram_counts": histogram, "health": health, "logs": logs}


def snapshot(receiver):
    with receiver.changed:
        signals = list(receiver.signals)
    values = decode(signals, receiver.namespace)
    values["metrics_exports"] = sum(path == "/v1/metrics" for path, _ in signals)
    return values


def delta(before, after):
    old = Counter(map(tuple, before["spans"]))
    new = Counter(map(tuple, after["spans"]))
    if old - new:
        raise AssertionError("OTLP receiver lost retained spans")
    result = {"spans": list((new-old).elements()),
              "logs": {k:v for k,v in after["logs"].items() if k not in before["logs"]}}
    for field in ("histogram_counts", "health"):
        values = {}
        for key in set(before[field]) | set(after[field]):
            difference = after[field].get(key, 0) - before[field].get(key, 0)
            if difference < 0:
                raise AssertionError("cumulative metric reset: " + key)
            if difference:
                values[key] = difference
        result[field] = values
    return result


def assert_contract(witness, output, mode, namespace, rate, lower, upper, diagnostics):
    events = witness["client_events"]
    pairs = {}
    for event in events:
        key = (event["service"], event["gid"], event["sequence"])
        pair = pairs.setdefault(key, {})
        if event["phase"] in pair:
            raise AssertionError("duplicate independent service event")
        pair[event["phase"]] = event["stamp_ns"]
    assert all(set(pair) == {"request", "response"} for pair in pairs.values())
    expected_events = {"unix": 20, "unknown": 2, "simulated": 6}[mode]
    assert len(events) == expected_events, events
    assert len(witness["workload_replies"]) == {"unix":10, "unknown":2, "simulated":3}[mode]
    if mode == "simulated":
        table = {s.split("/")[-1]: (pair["request"], pair["response"]) for (s, _, _), pair in pairs.items()}
        assert table == {"paused": (80*10**9, 80*10**9), "backward": (80*10**9, 12*10**9),
                         "forward": (12*10**9, 20000*10**9)}, table
    elif mode == "unknown":
        assert [(s, p["request"], p["response"]) for (s, _, _), p in pairs.items()] == [
            (namespace + "/unclassified", 7*10**9, 9*10**9)]
        for case in ("disabled", "idle"):
            text = f"service {namespace}/{case}: service_no_client_evidence"
            assert text in diagnostics and f"service {namespace}/{case}: service_client_events_seen" not in diagnostics
    expected = []
    if mode == "unix":
        gids = {gid for _, gid, _ in pairs}
        assert len(gids) == 2 and len({seq for _, _, seq in pairs}) < len(pairs), "fixture lacked overlapping client IDs"
        for (name, _, _), pair in pairs.items():
            assert lower <= pair["request"] <= pair["response"] <= upper
            expected.append((name, pair["request"], pair["response"]))
    assert sorted(output["spans"]) == sorted(expected if rate else []), output["spans"]
    assert output["histogram_counts"] == ({namespace + "/system": 10} if mode == "unix" else {})
    assert output["health"].get("service_clock", 0) == (0 if mode == "unix" else len(events)), output["health"]
    assert output["health"].get("sampled_out", 0) == (10 if not rate else 0)
    assert set(output["logs"]) == {row["body"] for row in witness["workload_logs"]}
    for row in witness["workload_logs"]:
        log = output["logs"][row["body"]]
        assert log["clock"] == mode and log["source_ns"] == row["stamp_ns"]
        assert log["time_ns"] == (row["stamp_ns"] if mode == "unix" else 0)
        assert lower <= log["observed_ns"] <= upper


def exercise(agent, out, domain, mode, rate, product_root):
    from recovery_smoke import Receiver, start_agent

    class ClockReceiver(Receiver):
        def do_GET(self):
            if self.path != "/clock-evidence":
                self.send_error(404)
                return
            body = json.dumps(snapshot(self.server)).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    out.mkdir()
    namespace = "/clock_wheel_" + secrets.token_hex(4)
    names = {"simulated": ["paused", "backward", "forward"], "unknown": ["unclassified", "disabled", "idle"],
             "unix": ["system"]}[mode]
    options = [sys.executable, "-m", "observer", "--interval", "0.2"]
    for name in names:
        service = namespace + "/" + name
        options.extend(["--service", service + "=example_interfaces/srv/AddTwoInts"])
        if mode != "unknown":
            options.extend(["--" + mode + "-service", service])
    if mode != "unknown":
        options.append("--" + mode + "-logs")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ROSKVA_", "OTEL_"))}
    env.update(ROS_DOMAIN_ID=str(domain), ROS_AUTOMATIC_DISCOVERY_RANGE="LOCALHOST",
               ROSKVA_SAMPLE_RATE=str(rate), ROSKVA_SCOPE=namespace[1:], ROSKVA_TOKEN=secrets.token_hex(32))
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    env["ROSKVA_PORT"] = str(probe.getsockname()[1])
    probe.close()
    with ThreadingHTTPServer(("127.0.0.1", 0), ClockReceiver) as receiver:
        receiver.namespace = namespace
        receiver.signals, receiver.changed = [], threading.Condition()
        threading.Thread(target=receiver.serve_forever, daemon=True).start()
        env["OTEL_EXPORTER_OTLP_ENDPOINT"] = f"http://127.0.0.1:{receiver.server_port}"
        env["NO_PROXY"] = "127.0.0.1"
        started = time.time_ns()
        process = start_agent(agent, env)
        observer = None
        try:
            with (out/"observer.log").open("w") as diagnostics:
                observer = subprocess.Popen(options, cwd=product_root, env=env, stdout=diagnostics, stderr=diagnostics)
                subprocess.run([sys.executable, str(Path(__file__).with_name("scenario.py")), "--mode", mode,
                                "--namespace", namespace, "--witness", str(out/"witness.json"),
                                "--gate-port", str(receiver.server_port), "--sample-rate", str(rate)],
                               cwd=product_root, env=env, timeout=90, check=True)
                before = json.loads((out/"readiness.json").read_bytes())["baseline"]
                if mode != "unix" and (before["histogram_counts"] or before["spans"]):
                    raise AssertionError("a readiness call with an unqualified clock produced physical timing")
                if not rate and before["spans"]:
                    raise AssertionError("a readiness call produced a span with sampling disabled")
                witness = json.loads((out/"witness.json").read_bytes())
                deadline = time.monotonic() + 8
                while True:
                    try:
                        assert_contract(witness, delta(before, snapshot(receiver)), mode, namespace,
                                        rate, started, time.time_ns(), (out/"observer.log").read_text())
                        break
                    except AssertionError:
                        if time.monotonic() >= deadline:
                            raise
                        time.sleep(0.1)
                observer.send_signal(signal.SIGINT)
                if observer.wait(timeout=10) != 0:
                    raise RuntimeError("observer failed")
                process.send_signal(signal.SIGINT)
                if process.wait(timeout=12) != 0:
                    raise RuntimeError("agent failed")
        except Exception as exc:
            write_json(out/"failure.json", {"exception": type(exc).__name__, "message": str(exc)})
            raise
        finally:
            for child in (observer, process):
                if child is not None and child.poll() is None:
                    child.send_signal(signal.SIGINT)
                    try:
                        child.wait(timeout=6)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait()
            receiver.shutdown()
            with (out/"otlp.ndjson").open("w") as raw:
                for path, data in receiver.signals:
                    raw.write(json.dumps({"path": path, "protobuf_base64": base64.b64encode(data).decode()})+"\n")
            final = snapshot(receiver)
            write_json(out/"post-collection.json", final)
        ended = time.time_ns()
        output = delta(before, final)
    result = {"domain": domain, "mode": mode, "sample_rate": rate, "namespace": namespace,
              "agent_command": [str(agent), "serve"], "observer_command": options,
              "start_unix_ns": started, "end_unix_ns": ended, "otlp": output}
    (out/"result.json").write_text(json.dumps(result, indent=2)+"\n")
    assert_contract(json.loads((out/"witness.json").read_bytes()), output, mode, namespace, rate, started, ended,
                    (out/"observer.log").read_text())
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True, help="new evidence directory")
    parser.add_argument("--first-domain", type=int, default=142, help="first of four reserved ROS domains")
    parser.add_argument("--reference-archive", type=Path, help="compare the exercised artifacts with a previous package")
    parser.add_argument("--product-root", type=Path, default=ROOT, help="checkout or unmodified extracted candidate")
    args = parser.parse_args()
    if not 0 <= args.first_domain <= 225:
        parser.error("choose a valid block of four ROS domains")
    if not __debug__:
        parser.error("run with Python assertions enabled")
    from rclpy.utilities import get_rmw_implementation_identifier
    import importlib.metadata

    destination = args.out.resolve()
    destination.mkdir(parents=True, exist_ok=False)
    agent = args.agent.resolve(strict=True)
    product_root = args.product_root.resolve(strict=True)
    sys.path.insert(0, str(product_root/"verification"))
    files = [agent, Path(__file__), Path(__file__).with_name("scenario.py"), Path(__file__).with_name("gate.py"),
             product_root/"verification/recovery_smoke.py", product_root/"observer/__main__.py",
             product_root/"observer/core.py", product_root/"shared_io/roskva_wire.py"]
    manifest = {"utc": datetime.now(timezone.utc).isoformat(), "platform": platform.platform(),
                "machine": platform.machine(), "python": platform.python_version(),
                "ros_distro": os.getenv("ROS_DISTRO"), "rclpy": importlib.metadata.version("rclpy"),
                "rmw": get_rmw_implementation_identifier(), "first_domain": args.first_domain,
                "artifacts_sha256": {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in files},
                "command": [sys.executable, *sys.argv],
                "discovery_timeout_s": 12, "driver_timeout_s": 90, "timestamp_tolerance_ns": 0,
                "gate_timeout_s_per_client": GATE_SECONDS, "gate_quiet_metric_exports": 2, "postscore_deadline_s": 8,
                "observer_cwd": str(product_root)}
    # Preserve relative paths because the compatibility modules share basenames.
    manifest["adapter_sha256"] = {
        p.relative_to(product_root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted((product_root / "adapters").rglob("*.py"))
    }
    if args.reference_archive:
        archive = args.reference_archive.resolve(strict=True)
        with ZipFile(archive) as zipped:
            compared = {}
            for name, tested in [("roskva-agent", agent), ("observer/__main__.py", product_root/"observer/__main__.py"),
                                 ("observer/core.py", product_root/"observer/core.py"),
                                 ("shared_io/roskva_wire.py", product_root/"shared_io/roskva_wire.py"),
                                 *((name, product_root/name) for name in manifest["adapter_sha256"])]:
                old = hashlib.sha256(zipped.read(name)).hexdigest()
                new = hashlib.sha256(tested.read_bytes()).hexdigest()
                compared[name] = {"archived_sha256": old, "tested_sha256": new, "identical": old == new}
        manifest["archive_comparison"] = {"name": archive.name, "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
                                           "entries": compared}
    (destination/"manifest.json").write_text(json.dumps(manifest, indent=2)+"\n")
    for i, (mode, rate) in enumerate([("simulated",1), ("unknown",1), ("unix",1), ("unix",0)]):
        exercise(agent, destination/f"{mode}-{rate}", args.first_domain+i, mode, rate, product_root)
        print(f"PASS: {mode} clock, sampling={rate}", flush=True)


if __name__ == "__main__":
    main()
