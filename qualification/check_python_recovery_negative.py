# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Prove that duplicating a real callback cannot conceal an absent invocation."""
import argparse
import base64
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from check_python_recovery import score


def check(folder, archive):
    report = json.loads((folder / "result.json").read_bytes())
    source = folder / "otlp.ndjson"
    score(report, source, archive)
    first, second = report["before"][:2]
    rows = [json.loads(line) for line in source.read_text().splitlines()]
    changed = 0
    for row in rows:
        if row["path"] != "/v1/traces":
            continue
        packet = ExportTraceServiceRequest.FromString(base64.b64decode(row["protobuf_base64"]))
        for resource in packet.resource_spans:
            for scope in resource.scope_spans:
                for span in scope.spans:
                    attrs = {a.key: a.value for a in span.attributes}
                    if "ros2.invocation" not in attrs:
                        continue
                    key = [attrs["ros2.process.instance"].string_value, attrs["ros2.invocation"].string_value]
                    if key == second:
                        attrs["ros2.invocation"].string_value = first[1]
                        changed += 1
        row["protobuf_base64"] = base64.b64encode(packet.SerializeToString()).decode()
    assert changed == 1
    with TemporaryDirectory() as temporary:
        mutated = Path(temporary) / "wire.ndjson"
        mutated.write_text("".join(json.dumps(row) + "\n" for row in rows))
        try:
            score(report, mutated, archive)
        except AssertionError as error:
            if str(error) == "wire invocations differ from witnessed invocations":
                return
            raise
    raise AssertionError("an absent invocation passed with a duplicate")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trial", type=Path)
    parser.add_argument("archive", type=Path)
    options = parser.parse_args()
    if not __debug__:
        parser.error("enable assertions")
    check(options.trial, options.archive)
    print("PASS original wire; rejected a duplicate concealing a missing callback")
