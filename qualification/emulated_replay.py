# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Run a cross-built ELF through QEMU and decode three OTLP/HTTP replay signals."""

import argparse
from datetime import datetime, timezone
import hashlib
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import threading
import time

from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

from recovery_smoke import Receiver

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from deployment.check import fixture


def decode(signals):
    metrics, logs, spans = [], [], []
    for route, payload in signals:
        if route == "/v1/metrics":
            request = ExportMetricsServiceRequest.FromString(payload)
            for resource in request.resource_metrics:
                for scope in resource.scope_metrics:
                    for metric in scope.metrics:
                        if metric.name == "ros2.graph.nodes":
                            metrics.extend(point.as_int for point in metric.gauge.data_points)
        elif route == "/v1/logs":
            request = ExportLogsServiceRequest.FromString(payload)
            for resource in request.resource_logs:
                for scope in resource.scope_logs:
                    logs.extend([record.body.string_value, record.severity_number] for record in scope.log_records)
        elif route == "/v1/traces":
            request = ExportTraceServiceRequest.FromString(payload)
            for resource in request.resource_spans:
                for scope in resource.scope_spans:
                    spans.extend([span.name, span.end_time_unix_nano - span.start_time_unix_nano]
                                 for span in scope.spans)
    return {"graph_nodes": metrics, "logs_body_and_severity": logs, "spans_name_and_duration_ns": spans}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", type=Path, required=True)
    parser.add_argument("--qemu", type=Path, required=True)
    parser.add_argument("--sysroot", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    binary = args.agent.resolve(strict=True)
    qemu = args.qemu.resolve(strict=True)
    sysroot = args.sysroot.resolve(strict=True)
    invocation = [str(qemu), "-L", str(sysroot), str(binary)]
    version = subprocess.check_output([*invocation, "--version"], text=True, timeout=15).strip()
    marker = "cross-replay-observation"
    records = fixture(time.time_ns(), marker)
    with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as receiver:
        receiver.changed = threading.Condition()
        receiver.signals = []
        thread = threading.Thread(target=receiver.serve_forever, daemon=True)
        thread.start()
        env = {k: v for k, v in os.environ.items() if not k.startswith(("ROSKVA_", "OTEL_"))}
        env.update(OTEL_EXPORTER_OTLP_ENDPOINT=f"http://127.0.0.1:{receiver.server_port}", NO_PROXY="127.0.0.1")
        try:
            subprocess.run([*invocation, "replay"], check=True, timeout=60, env=env,
                           input="".join(json.dumps(row) + "\n" for row in records), text=True)
        finally:
            receiver.shutdown()
            thread.join(timeout=2)
        observed = decode(receiver.signals)
    if observed != {"graph_nodes": [2], "logs_body_and_severity": [[marker, 13]],
                    "spans_name_and_duration_ns": [["ros2.executor.dispatch", 2_000_000]]}:
        raise SystemExit(f"unexpected decoded OTLP results: {observed}")
    elf = subprocess.check_output(["file", "-b", str(binary)], text=True).strip()
    evidence = {"scope": "emulated Linux agent replay", "utc": datetime.now(timezone.utc).isoformat(),
                "guest": platform.platform(), "architecture": elf, "sysroot": sysroot.name,
                "qemu": subprocess.check_output([str(qemu), "--version"], text=True).splitlines()[0],
                "agent_version": version, "agent_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
                "request_routes": sorted(route for route, _ in receiver.signals), "decoded": observed}
    args.out.write_text(json.dumps(evidence, indent=2) + "\n")
    print(elf, version, observed)


if __name__ == "__main__":
    main()
