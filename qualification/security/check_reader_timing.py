# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Join public reader notifications and deliveries to the independent service witness and OTLP."""
import argparse
import base64
from collections import Counter, defaultdict
import json
from pathlib import Path

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest


def score(case):
    witness = json.loads((case / "witness.json").read_bytes())
    public = "/access/inspect_public"
    private = "/access/inspect_private"
    events = witness["events"][public]
    assert witness["replies"] == {public: [30, 36, 48], private: [30, 36, 48]}
    assert len(events) == len(witness["events"][private]) == 6
    phase = {"request": 0, "response": 3}
    expected = {(e["gid"], e["sequence"], phase[e["phase"]], e["stamp_ns"]) for e in events}
    assert len(expected) == 6
    start = min(e["stamp_ns"] for e in events if e["phase"] == "request")
    lines = [json.loads(line) for line in (case / "public-reader.ndjson").read_bytes().splitlines()]
    first_match = next(e for e in lines if (e["event"] == "match_notification" and e["current"] > 0)
                       or (e["event"] == "create_return" and e["matched_publishers"] > 0))
    matched = first_match["unix_ns"]
    received = [e for e in lines if e["event"] == "delivery"]
    pairs = defaultdict(dict)
    for e in received:
        key = e["gid"], e["sequence"]
        assert (*key, e["phase"], e["source_ns"]) in expected and e["phase"] not in pairs[key]
        pairs[key][e["phase"]] = e["source_ns"]
    intervals = Counter((p[0], p[3]) for p in pairs.values() if set(p) == {0, 3})
    spans = Counter()
    for line in (case / "otlp.ndjson").read_bytes().splitlines():
        packet = json.loads(line)
        body = base64.b64decode(packet["protobuf_base64"], validate=True)
        assert private.encode() not in body
        if packet["path"] == "/v1/traces":
            for res in ExportTraceServiceRequest.FromString(body).resource_spans:
                for scope in res.scope_spans:
                    for span in scope.spans:
                        assert span.name == public and span.kind == 3
                        spans[span.start_time_unix_nano, span.end_time_unix_nano] += 1
    assert spans == intervals and private.encode() not in (case / "observer.log").read_bytes()
    return {"public_metadata_events": len(received), "independently_witnessed_public_events": len(expected),
            "first_match_evidence": first_match["event"], "match_observed_minus_first_request_ns": matched - start,
            "first_delivery_minus_first_request_ns": received[0]["unix_ns"] - start if received else None,
            "witness_events_before_match_observed": sum(e["stamp_ns"] < matched for e in events),
            "public_spans_matching_delivered_pairs": sum(spans.values()),
            "recorded_scenario_verdict": json.loads((case / "result.json").read_bytes())["verdict"]}


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("enable assertions for verification")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cases", nargs="+", type=Path)
    args = parser.parse_args()
    print(json.dumps({case.name: score(case) for case in args.cases}, indent=2))
