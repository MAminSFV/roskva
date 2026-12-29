# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Compare two live wheel warnings in the original OTLP and Grafana Loki responses."""
import argparse
import json
from pathlib import Path

from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest

from scoped_gate import digest, labels, packet_rows


def require(condition, message):
    if not condition:
        raise ValueError(message)


def original_logs(wire):
    for route, body in packet_rows(wire):
        if route != "/v1/logs":
            continue
        for batch in ExportLogsServiceRequest.FromString(body).resource_logs:
            resource = labels(batch.resource.attributes)
            for scope in batch.scope_logs:
                for log in scope.log_records:
                    yield resource, log


def score(tag, witness, originals, query, fixture):
    marker = witness["log_marker"]
    (resource, log), = [(resource, log) for resource, log in originals if log.body.string_value == marker]
    require(resource.get("robot.id") == tag and resource.get("ros2.scope") == "domain-" + tag
            and resource.get("service.instance.id") == "agent-" + tag, "wrong issuing scope")
    fields = labels(log.attributes)
    require(fields["ros2.logger"] == witness["wheel"].strip("/").replace("/", ".")
            and (log.severity_number, log.severity_text) == (13, "WARN"), "wrong logger or severity")
    require(fields["ros2.clock"] == "unknown" and fields["ros2.source_stamp_ns"] > 0
            and log.time_unix_nano == 0 and log.observed_time_unix_nano > 0, "unqualified log timestamp")
    line = fields["code.line.number"]
    lines = fixture.read_text().splitlines()
    require(Path(fields["code.file.path"]).name == fixture.name and fields["code.function.name"] == "run"
            and 1 <= line <= len(lines) and lines[line - 1].strip() == "wheel.get_logger().warning(logs)",
            "source location differs from warning in tested fixture")
    require(not log.trace_id and not log.span_id, "unexpected wire trace context")
    require(query["endpoint"] == "loki/loki/api/v1/query_range" and query["response"]["status"] == "success",
            "expected a successful Loki query")
    row, = query["response"]["data"]["result"]
    context = row["stream"]
    expected = {k.replace(".", "_"): str(v) for k, v in fields.items()}
    expected.update(ros2_scope=resource["ros2.scope"], robot_id=tag, service_name=resource["service.name"],
                    service_instance_id=resource["service.instance.id"], severity_text=log.severity_text,
                    severity_number=str(log.severity_number))
    require(all(context.get(k) == v for k, v in expected.items()), "Loki metadata differs from original wire")
    require(not any(k in context for k in ("trace_id", "span_id", "traceID", "spanID")), "unexpected Loki trace context")
    require(row["values"] == [[str(log.observed_time_unix_nano), marker]], "wrong log body or timeline placement")
    return dict(body=marker, metadata=expected, observed_time_ns=log.observed_time_unix_nano,
                source_clock=fields["ros2.clock"], indexed_time_ns=int(row["values"][0][0]), trace_context=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--campaign", required=True, type=Path)
    parser.add_argument("--queries", required=True, type=Path, help="recorded Grafana query directory")
    parser.add_argument("--fixture", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    inputs = args.campaign / "inputs.sha256"
    recorded = {name: sha for sha, name in (line.split(maxsplit=1) for line in inputs.read_text().splitlines())}
    require(digest(args.fixture) == recorded["verification/security/robots.py"], "fixture differs from recorded input")
    wire = args.campaign / "domains/otlp.ndjson"
    originals = list(original_logs(wire))
    hashes = {"inputs.sha256": digest(inputs), "fixture": digest(args.fixture), "domains/otlp.ndjson": digest(wire)}
    logs = {}
    for tag in ("alpha", "beta"):
        witness = args.campaign / "domains" / f"{tag}-witness.json"
        query = args.queries / f"{tag}-warning.json"
        hashes["domains/" + witness.name] = digest(witness)
        hashes["queries/" + query.name] = digest(query)
        logs[tag] = score(tag, json.loads(witness.read_bytes()), originals, json.loads(query.read_bytes()), args.fixture)
    with args.out.open("x") as out:
        json.dump({"verdict": "pass", "inputs_sha256": hashes, "warnings": logs}, out, indent=2)
        out.write("\n")


if __name__ == "__main__":
    main()
