# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Rescore sealed dispatch witnesses and independently decode scoped handler OTLP."""
import argparse
import base64
from collections import Counter
import hashlib
import json
from pathlib import Path
import sys

from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "native/tests"))
from dispatch_timing import LIMITS, compare as score_dispatch
from handler_timing import compare as score_handlers, parse_witness


def bounds(rows):
    return {k: max(row["absolute_error_bounds_ns"][k][1] for row in rows) for k in ("start", "end", "duration")}


def attributes(values):
    return {v.key: v.value.string_value for v in values}


def check_handler(path, limits):
    result = json.loads(path.read_bytes())
    wire = path.with_suffix(".ndjson").read_bytes()
    assert hashlib.sha256(wire).hexdigest() == result["wire_sha256"]
    counts, histograms, ids = Counter(), {}, set()
    for line in wire.splitlines():
        request = json.loads(line)
        body = base64.b64decode(request["protobuf_base64"], validate=True)
        if request["path"] == "/v1/traces":
            for resource in ExportTraceServiceRequest.FromString(body).resource_spans:
                assert attributes(resource.resource.attributes)["ros2.scope"] == "cyclone-" + path.stem
                for scope in resource.scope_spans:
                    for span in scope.spans:
                        att = attributes(span.attributes)
                        assert span.name == att["ros2.boundary"] == "ros2.executor.dispatch"
                        assert att["ros2.process.instance"].startswith(str(result["workload_pid"]) + "-")
                        ids.add((span.trace_id.hex(), span.span_id.hex()))
                        counts[att["ros2.kind"]] += 1
        elif request["path"] == "/v1/metrics":
            for resource in ExportMetricsServiceRequest.FromString(body).resource_metrics:
                assert attributes(resource.resource.attributes)["ros2.scope"] == "cyclone-" + path.stem
                for scope in resource.scope_metrics:
                    for metric in scope.metrics:
                        if metric.name == "ros2.callback.duration":
                            for point in metric.histogram.data_points:
                                kind = attributes(point.attributes)["ros2.kind"]
                                histograms[kind] = max(histograms.get(kind, 0), point.count)
    assert counts == histograms == result["histogram_counts_by_kind"]
    assert len(ids) == len(result["spans"]) == sum(counts.values())
    assert ids == {(x["trace_id"], x["span_id"]) for x in result["trace_ids"]}
    replies = [x["message"] for x in result["responses"] if x["service"] == "/wheel/probe_service" and x["success"]]
    assert replies == [str(x) for x in range(1, 7)]
    ledger = parse_witness(result["witness"])
    assert all(record[0]["dispatches"] == record[0]["callables"] == 6 for record in ledger.values())
    assert result["verdict"] == "pass" and result["unchanged_hashes_verified"]
    assert result["agent_health"].get("native_capture_loss", 0) == 0
    report = {"wire_histograms_and_spans": dict(counts), "replies": replies,
              "witness_calls": {k: v[0]["callables"] for k, v in ledger.items()}}
    if not result["ordinary_launch"]:
        score = score_handlers(result["witness"], result["spans"], limits)
        assert score["verdict"] == "pass"
        report["max_error_upper_bounds_ns"] = {k: bounds(v["dispatches"]) for k,v in score["kinds"].items()}
    return report


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("receipts", type=Path)
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()
    limits = json.loads(LIMITS.read_bytes())
    root = args.receipts
    report = {"timing_limits": limits, "subscriptions": {}, "handlers": {}}
    for executor in ("single-threaded", "multi-threaded"):
        for delivery in ("intra", "rmw"):
            name = executor + "-" + delivery
            trial = json.loads((root / (name + ".json")).read_bytes())
            assert trial["runtime_profile"]["rmw"] == "rmw_cyclonedds_cpp"
            score = score_dispatch(trial["witness"], trial["spans"], delivery, limits)
            assert score["verdict"] == "pass" and len(trial["spans"]) == trial["histogram_count"] == 6
            assert trial["loaded_provider_verified"] and trial["unchanged_hashes_verified"]
            report["subscriptions"][name] = bounds(score["dispatches"])
        for mode in ("stock", "traced"):
            name = mode + "-" + executor
            report["handlers"][name] = check_handler(root / "handlers" / (name + ".json"), limits)
    rollback = json.loads((root / "rollback.json").read_bytes())
    assert rollback["stock_mapping_verified"] and rollback["provider_absent"]
    report.update(stock_mapping_restored=True, verdict="pass")
    with args.out.open("x") as output:
        json.dump(report, output, indent=2)
        output.write("\n")


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("enable assertions for verification")
    main()
