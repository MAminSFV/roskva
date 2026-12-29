# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Reconcile a secured gateway capture with the installed candidate and graph witness."""
import argparse
import base64
import hashlib
import json
from pathlib import Path
from zipfile import ZipFile

from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest, ExportMetricsServiceResponse


def check(folder, archive):
    capture = json.loads((folder / "gateway.json").read_bytes())
    identity = json.loads((folder / "identity.json").read_bytes())
    assert hashlib.sha256(archive.read_bytes()).hexdigest() == identity["archive_sha256"]
    with ZipFile(archive) as package:
        assert hashlib.sha256(package.read("roskva-agent")).hexdigest() == capture["agent_sha256"]
    cases = capture["cases"]
    expected = {"retry": [503, 200], "bad_credentials": [401], "partial_rejection": [200], "untrusted_ca": []}
    assert set(cases) == set(expected)
    for name, statuses in expected.items():
        observed = cases[name]
        assert (observed["exit"] == 0) == (name == "retry")
        assert observed["diagnostics_exclude_credentials"] and set(observed["first_bytes_hex"]) == {"16"}
        requests = observed["requests"]
        assert [request["status"] for request in requests] == statuses
        for request in requests:
            assert request["path"] == "/v1/metrics" and request["tls"] in ("TLSv1.2", "TLSv1.3")
            assert request["authorized"] == (name != "bad_credentials")
            reply = ExportMetricsServiceResponse.FromString(bytes.fromhex(request["response_hex"]))
            assert reply.partial_success.rejected_data_points == int(name == "partial_rejection")
            data = base64.b64decode(request["body_b64"], validate=True)
            metrics = ExportMetricsServiceRequest.FromString(data)
            points = [(m.name, pt.as_int) for res in metrics.resource_metrics for scope in res.scope_metrics
                      for m in scope.metrics if m.name.startswith("ros2.graph.") for pt in m.gauge.data_points]
            assert sorted(points) == [("ros2.graph.nodes", 1), ("ros2.graph.publishers", 0), ("ros2.graph.subscriptions", 0)]
    first, second = cases["retry"]["requests"]
    assert first["body_b64"] == second["body_b64"]
    return {name: {"status_codes": statuses, "tls_connections": len(cases[name]["first_bytes_hex"]),
                   "agent_exit": cases[name]["exit"]} for name, statuses in expected.items()}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if not __debug__:
        parser.error("enable assertions")
    result = check(args.folder, args.archive)
    with args.out.open("x") as stream:
        json.dump({"verdict": "pass", "cases": result}, stream, indent=2)
        stream.write("\n")
