# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Independently check native post-crash diagnostics and fresh dispatch identity in saved OTLP."""
import argparse
import base64
import json
from pathlib import Path

from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest


def labels(attributes):
    return {a.key: a.value.string_value for a in attributes}


def score(receipt, packets):
    sessions = (receipt["first_agent_instance"], receipt["new_agent_instance"])
    dispatches = {key: set() for key in sessions}
    health = {key: {} for key in sessions}
    for row in packets:
        body = base64.b64decode(row["protobuf_base64"], validate=True)
        if row["path"] == "/v1/traces":
            for resource in ExportTraceServiceRequest.FromString(body).resource_spans:
                session = labels(resource.resource.attributes)["service.instance.id"]
                for scope in resource.scope_spans:
                    for span in scope.spans:
                        attrs = labels(span.attributes)
                        if span.name == "ros2.executor.dispatch" and attrs.get("ros2.entity") == "/wheel/ticks":
                            dispatches[session].add((attrs["ros2.process.instance"], attrs["ros2.invocation"],
                                                     span.start_time_unix_nano))
        elif row["path"] == "/v1/metrics":
            for resource in ExportMetricsServiceRequest.FromString(body).resource_metrics:
                session = labels(resource.resource.attributes)["service.instance.id"]
                for scope in resource.scope_metrics:
                    for metric in scope.metrics:
                        if metric.name == "ros2.collection.events":
                            for point in metric.sum.data_points:
                                reason = labels(point.attributes)["reason"]
                                health[session][reason] = max(point.as_int, health[session].get(reason, 0))
    before, fresh = receipt["before"], receipt["fresh_post_restart"]
    witnessed = all((r["process"], r["invocation"], r["start_unix_ns"]) in dispatches[key]
                    for r, key in zip((before, fresh), sessions))
    new_health = health[sessions[1]]
    losses = new_health.get("native_capture_loss", 0)
    gaps = new_health.get("producer_connection_gap", 0)
    checks = {
        "distinct_agent_sessions": sessions[0] != sessions[1],
        "fresh_dispatch_from_original_workload": witnessed and before["process"] == fresh["process"]
            and before["invocation"] != fresh["invocation"] and before["start_unix_ns"] < fresh["start_unix_ns"],
        "recovery_within_budget": receipt["observed_recovery_s"] <= receipt["recovery_deadline_s"],
        "known_loss_on_replacement": losses > 0 and losses == receipt["known_capture_losses"],
        "connection_gap_on_replacement": gaps > 0 and gaps == receipt["reported_connection_gaps"],
    }
    return {"verdict": "pass" if all(checks.values()) else "fail", "checks": checks,
            "known_capture_losses": losses, "connection_gap_events": gaps}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("receipt", "wire", "out"):
        parser.add_argument("--" + name, required=True, type=Path)
    args = parser.parse_args()
    with args.wire.open() as wire:
        result = score(json.loads(args.receipt.read_bytes()), map(json.loads, wire))
    with args.out.open("x") as output:
        output.write(json.dumps(result, indent=2) + "\n")
    raise SystemExit(result["verdict"] != "pass")
