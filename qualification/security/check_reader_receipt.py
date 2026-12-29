# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Decode an enforced topic or service trial independently of the observer implementation."""
import argparse
import base64
import json
from pathlib import Path

from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest


def decode(path, public, private):
    wire_named = False
    counts, points, trace_ids = {}, [], set()
    histogram_count = 0
    graph = False
    for line in path.read_bytes().splitlines():
        packet = json.loads(line)
        body = base64.b64decode(packet["protobuf_base64"], validate=True)
        wire_named |= private.encode() in body
        if packet["path"] == "/v1/metrics":
            for resource in ExportMetricsServiceRequest.FromString(body).resource_metrics:
                for scope in resource.scope_metrics:
                    for metric in scope.metrics:
                        if metric.name == "ros2.graph.nodes":
                            graph |= bool(metric.gauge.data_points)
                        if metric.name == "ros2.service.round_trip.duration":
                            for point in metric.histogram.data_points:
                                assert next(a.value.string_value for a in point.attributes if a.key == "ros2.service") == public
                                histogram_count = max(histogram_count, point.count)
                        if metric.name != "ros2.topic.observed.messages":
                            continue
                        for point in metric.sum.data_points:
                            name = next(a.value.string_value for a in point.attributes if a.key == "ros2.topic")
                            counts[name] = max(counts.get(name, 0), point.as_int)
        elif packet["path"] == "/v1/traces":
            for resource in ExportTraceServiceRequest.FromString(body).resource_spans:
                for scope in resource.scope_spans:
                    for span in scope.spans:
                        assert span.kind == 3 and span.name == public
                        points.append((span.start_time_unix_nano, span.end_time_unix_nano))
                        trace_ids.add((span.trace_id.hex(), span.span_id.hex()))
    return wire_named, counts, points, trace_ids, histogram_count, graph


def verify(folder):
    recorded = json.loads((folder / "result.json").read_bytes())
    service = (folder / "witness.json").is_file()
    public = "/access/inspect_public" if service else "/access/public"
    private = "/access/inspect_private" if service else "/access/private"
    prefix = "" if service else "result."
    combined = (folder / (prefix + "observer.log")).read_bytes()
    provider = recorded.get("capture") == "client-provider"
    if provider:
        combined += (folder / "witness.log").read_bytes()
    wire_named, counts, points, trace_ids, histogram, graph = decode(folder / (prefix + "otlp.ndjson"), public, private)
    local_named = private.encode() in combined
    summary = {"private_name_in_combined_output": local_named, "private_name_in_otlp": wire_named}
    matches = True
    if service:
        witness = json.loads((folder / "witness.json").read_bytes())
        assert witness["actual_event_readers"] == [2, 1]
        assert all(witness["replies"][n] == [30, 36, 48] for n in (public, private))
        for name in (public, private):
            pairs = {}
            for event in witness["events"][name]:
                pairs.setdefault((event["gid"], event["sequence"]), {})[event["phase"]] = event["stamp_ns"]
            assert len(pairs) == 3 and all(set(p) == {"request", "response"} for p in pairs.values())
            if name == public:
                public_pairs = {(p["request"], p["response"]) for p in pairs.values()}
                matches = sorted(points) == sorted(public_pairs)
        matches = matches and len(trace_ids) == 3
        assert matches == recorded["checks"]["allowed_span_matches_witness"]
        if provider:
            assert not graph, "observer measurements reached the client-only receiver"
            assert histogram == len(points), "source histogram differs from independently decoded spans"
            leaked, _, passive, passive_ids, passive_histogram, passive_graph = decode(
                folder / "passive-otlp.ndjson", public, private)
            assert passive_graph and not leaked
            assert set(passive) <= public_pairs and len(set(passive)) == len(passive_ids) == len(passive)
            assert passive_histogram == len(passive)
            summary.update(capture="client-provider", provider_service_histogram=histogram,
                           passive_public_spans=len(passive), passive_graph_observed=passive_graph,
                           passive_private_name_in_otlp=leaked)
        summary.update(public_spans=len(points), private_spans=0, private_replies=witness["replies"][private])
    else:
        assert recorded["authorized_witness"] == {"public": 30, "private": 30}
        assert recorded["publisher_matched_readers"] == [2, 1]
        assert recorded["direct_dds_control"] == {"public_reader": True, "private_reader": "RCLError"}
        assert counts[public] == 31 and counts.get(private, 0) == 0
        assert recorded["canaries_absent_from_wire_and_adapter_diagnostics"]
        summary.update(scored_public=counts[public]-1, private_receipts=counts.get(private, 0),
                       private_named_zero_counter=private in counts and counts[private] == 0)
    summary["verdict"] = "fail" if local_named or wire_named or not matches else "pass"
    assert summary["verdict"] == recorded["verdict"]
    return summary


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("enable assertions for verification")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directories", nargs="+", type=Path)
    parser.add_argument("--out", required=True, type=Path, help="new JSON comparison file")
    args = parser.parse_args()
    with args.out.open("x") as target:
        json.dump({str(d): verify(d) for d in args.directories}, target, indent=2)
        target.write("\n")
