# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Rescore nested native dispatch and count successful Linux workload execs from retained trials."""
import argparse
import base64
import hashlib
import json
from pathlib import Path
import re
import sys

from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "native/tests"))
from nested_timing import compare


def read(path):
    return json.loads(path.read_bytes())


def audit_nested(folder):
    checked = {}
    plan = read(folder / "plan.json")
    matrix = read(folder / "matrix.json")
    assert len(matrix) == 4 and not any(matrix.values())
    for name in matrix:
        run = folder / name
        report = read(run / "result.json")
        assert report["verdict"] == "pass" and report["hashes_after"] == plan["hashes"]
        source = (run / "otlp.ndjson").read_bytes()
        assert hashlib.sha256(source).hexdigest() == report["wire_sha256"]
        spans, histograms = [], {}
        for row in map(json.loads, source.splitlines()):
            body = base64.b64decode(row["protobuf_base64"], validate=True)
            if row["path"] == "/v1/traces":
                for resource in ExportTraceServiceRequest.FromString(body).resource_spans:
                    for scope in resource.scope_spans:
                        for span in scope.spans:
                            attrs = {a.key: a.value.string_value for a in span.attributes}
                            spans.append(dict(attrs, name=span.name, start=span.start_time_unix_nano,
                                              end=span.end_time_unix_nano, status=span.status.code, span_kind=span.kind,
                                              trace_id=span.trace_id.hex(), span_id=span.span_id.hex(),
                                              parent_span_id=span.parent_span_id.hex()))
            if row["path"] == "/v1/metrics":
                for resource in ExportMetricsServiceRequest.FromString(body).resource_metrics:
                    for scope in resource.scope_metrics:
                        for metric in scope.metrics:
                            if metric.name == "ros2.callback.duration":
                                for point in metric.histogram.data_points:
                                    attrs = {a.key: a.value.string_value for a in point.attributes}
                                    histograms[attrs["ros2.kind"]] = point.count
        assert histograms == report["histogram_counts_by_kind"]
        assert len(spans) == len(report["spans"])
        assert all(all(saved[k] == v for k, v in raw.items()) for saved, raw in zip(report["spans"], spans))
        timing = compare(report["witness"], spans, read(run / "manifest.json")["limits"], ordinary=report["ordinary_launch"])
        assert timing == report["timing"] and timing["verdict"] == "pass"
        errors = [bounds[1] for step in timing["steps"] for role in ("inner", "outer") if role in step
                  for bounds in step[role]["absolute_error_bounds_ns"].values()]
        checked[name] = {"replies": report["responses"], "error_spans": sum(s["status"] == 2 for s in spans),
                         "maximum_timing_error_ns": max(errors, default=None)}
    return checked


def audit_startup(folder):
    manifest = read(folder / "manifest.json")
    target = re.escape(manifest["inputs"]["container"]["path"])
    provider = re.escape(manifest["inputs"]["provider"]["path"])
    loader = r'(/lib/ld-linux-aarch64\.so\.1|/lib64/ld-linux-x86-64\.so\.2)'
    direct = rf'"{target}",'
    preloaded = rf'"{loader}", \["\1", "--preload", "{provider}", "{target}",'
    exec_line = re.compile(rf'^(?:execve\(|execveat\([^,]+, )(?:{direct}|{preloaded}).* = 0$', re.MULTILINE)
    checked = {}
    for name in manifest["cases"]:
        root = folder / name
        result = read(root / "result.json")
        starts = sum(len(exec_line.findall(p.read_text())) for p in root.glob("exec.*"))
        assert starts == result["container_starts"] == int(name != "strict-mismatch")
        assert result["verdict"] == "pass"
        if "unconfirmed" in name:
            assert result["monitoring_before_fault"] == {"provider_handshake_received": True, "acknowledgements_sent": 0}
            assert result["healthy_reply"]["success"] and "provider" in result["mapped_files"]
            assert (root / "workload.log").read_text().count("wheel fixture raising encoder exception") == 1
            assert ("--strict" in result["command"]) == name.startswith("strict-")
            assert result["process_exit"] == -6
        checked[name] = {"container_execs": starts, "exit": result["process_exit"]}
    assert {"strict-unconfirmed-fault", "permissive-unconfirmed-fault"} <= checked.keys()
    return checked


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("nested", "startup", "archive", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    if not __debug__:
        parser.error("enable assertions")
    archive_hash = hashlib.sha256(args.archive.read_bytes()).hexdigest()
    assert read(args.nested / "plan.json")["hashes"]["companion_zip"] == archive_hash
    assert read(args.startup / "manifest.json")["archive_sha256"] == archive_hash
    summary = {"archive_sha256": archive_hash, "nested": audit_nested(args.nested), "startup": audit_startup(args.startup)}
    with args.out.open("x") as f:
        f.write(json.dumps(summary, indent=2) + "\n")
