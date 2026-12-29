# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Check the service reference cases and sampling against a real agent's OTLP output."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import threading

from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from recovery_smoke import Receiver, ThreadingHTTPServer

START = 1_780_000_000_000_000_000


def event(gid, seq, phase, offset, epoch=1, clock="unix"):
    return {"type": "service", "service": "/toy/add", "gid": gid, "sequence": seq,
            "phase": phase, "stamp_ns": START + offset, "clock": clock, "epoch": epoch}


def fixture():
    records = []
    for seq in range(5):
        a, b = seq * 1000, seq * 1000 + 150
        records.extend([event("aa", seq, "request", a), event("bb", seq, "response", b + 20),
                        event("bb", seq, "request", b), event("aa", seq, "request", a),
                        event("aa", seq, "response", a + 10), event("aa", seq, "response", a + 11)])
    records.extend([event("cc", 6, "request", 5), event("cc", 6, "request", 6),
                    event("cc", 6, "response", 7), event("cc", 7, "request", 6),
                    event("cc", 7, "response", 4), event("cc", 8, "request", 1),
                    event("cc", 8, "response", 2, epoch=2),
                    event("cc", 9, "request", 1, clock="unknown"),
                    event("cc", 9, "response", 2, clock="simulated")])
    return "".join(json.dumps(record) + "\n" for record in records).encode()


def check(executable, receiver, rate):
    receiver.signals.clear()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OTEL_", "ROSKVA_"))}
    env.update(OTEL_EXPORTER_OTLP_ENDPOINT=f"http://127.0.0.1:{receiver.server_port}",
               ROSKVA_SAMPLE_RATE=str(rate), NO_PROXY="127.0.0.1")
    subprocess.run([str(executable), "replay"], input=fixture(), env=env, check=True, timeout=30)
    durations = []
    histogram = 0
    reasons = {}
    for route, data in receiver.signals:
        if route == "/v1/traces":
            for resource in ExportTraceServiceRequest.FromString(data).resource_spans:
                for scope in resource.scope_spans:
                    for span in scope.spans:
                        assert span.kind == span.SPAN_KIND_CLIENT and not span.parent_span_id
                        durations.append(span.end_time_unix_nano - span.start_time_unix_nano)
        elif route == "/v1/metrics":
            for resource in ExportMetricsServiceRequest.FromString(data).resource_metrics:
                for scope in resource.scope_metrics:
                    for metric in scope.metrics:
                        if metric.name == "ros2.service.round_trip.duration":
                            histogram = sum(point.count for point in metric.histogram.data_points)
                        elif metric.name == "ros2.collection.events":
                            for point in metric.sum.data_points:
                                reason = next(k.value.string_value for k in point.attributes if k.key == "reason")
                                reasons[reason] = point.as_int
    assert sorted(durations) == sorted(([10] * 5 + [20] * 5) if rate else [])
    assert histogram == 10
    expected = {"service_duplicate": 5, "late_conflict": 5, "service_conflict": 1,
                "invalidated": 1, "service_clock": 4}
    if rate == 0:
        expected["sampled_out"] = 10
    for key, n in expected.items():
        assert reasons.get(key) == n, (key, n, reasons)
    return {"sample_rate": rate, "span_durations_ns": durations,
            "histogram_count": histogram, "health": reasons}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    exe = args.agent.resolve()
    with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as receiver:
        receiver.changed = threading.Condition()
        receiver.signals = []
        thread = threading.Thread(target=receiver.serve_forever, daemon=True)
        thread.start()
        try:
            report = {"fixture_sha256": hashlib.sha256(fixture()).hexdigest(),
                      "agent_sha256": hashlib.sha256(exe.read_bytes()).hexdigest(),
                      "results": [check(exe, receiver, rate) for rate in (1, 0)]}
        finally:
            receiver.shutdown()
            thread.join(timeout=2)
    if args.output:
        args.output.write_text(json.dumps(report, indent=2) + "\n")
    print("PASS: ten valid pairs, isolated overlapping client sequences, clock and conflict cases, 100/0% sampling")
