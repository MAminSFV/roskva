# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Test-only OTLP decoding and phase-referenced operator output. A rejected request is never a receipt."""
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time
from urllib.parse import urlsplit

from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest


def attrs(values):
    return {x.key: getattr(x.value, x.value.WhichOneof("value")) for x in values}


def decode(path, body):
    result = {"logs": [], "spans": [], "metrics": [], "resources": []}
    if path == "/v1/logs":
        for resource in ExportLogsServiceRequest.FromString(body).resource_logs:
            result["resources"].append(attrs(resource.resource.attributes))
            for scope in resource.scope_logs:
                for log in scope.log_records:
                    result["logs"].append(log.body.string_value)
    elif path == "/v1/traces":
        for resource in ExportTraceServiceRequest.FromString(body).resource_spans:
            result["resources"].append(attrs(resource.resource.attributes))
            for scope in resource.scope_spans:
                for span in scope.spans:
                    result["spans"].append(dict(name=span.name, start=span.start_time_unix_nano, end=span.end_time_unix_nano,
                                                attrs=attrs(span.attributes), span_id=span.span_id.hex()))
    elif path == "/v1/metrics":
        for resource in ExportMetricsServiceRequest.FromString(body).resource_metrics:
            result["resources"].append(attrs(resource.resource.attributes))
            for scope in resource.scope_metrics:
                for metric in scope.metrics:
                    kind = metric.WhichOneof("data")
                    for p in getattr(metric, kind).data_points:
                        value = p.count if kind == "histogram" else getattr(p, p.WhichOneof("value"))
                        result["metrics"].append(dict(name=metric.name, labels=attrs(p.attributes), value=value))
    else:
        raise ValueError("unrecognized OTLP path")
    return result


class Gateway(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        run = self.server.trial
        with run.lock:
            status = 503 if run.phase == "outage" else 200
            leaked = run.redactions(body)
            correct = self.headers.get("Authorization") == "Bearer " + run.credential
            route = urlsplit(self.path)
            row = run.stamp()
            row.update(path=route.path, http_status=status, authorized=correct, redactions=leaked,
                       expected_query=route.query == "route=" + run.query_marker)
            if leaked:
                run.disclosures.extend(leaked)
            else:
                row["protobuf_base64"] = base64.b64encode(body).decode()
                row.update(decode(route.path, body))
            run.requests.append(row)
        response = run.response_marker.encode() if status == 503 else b""
        self.send_response(status)
        self.send_header("Content-Type", "application/x-protobuf")
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)

    def log_message(self, *_):
        pass


class Trial:
    def __init__(self, canaries):
        self.lock = threading.RLock()
        self.phase = "startup"
        self.windows, self.requests, self.local, self.witness, self.disclosures = [], [], [], [], []
        self.canaries = canaries
        self.credential = canaries["header"][0].decode()
        self.query_marker = canaries["gateway_query"][0].decode()
        self.response_marker = canaries["untrusted_503_body"][0].decode()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
        self.server.trial = self
        self.worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.worker.start()

    def stamp(self):
        return {"phase": self.phase, "monotonic_ns": time.monotonic_ns(), "unix_ns": time.time_ns()}

    def phase_start(self, name):
        with self.lock:
            self.phase = name
            self.windows.append(self.stamp())

    def redactions(self, raw):
        return [label for label, forms in self.canaries.items() if any(val in raw for val in forms)]

    def observe(self, source, stream):
        for line in stream:
            with self.lock:
                leaks = self.redactions(line.encode())
                self.disclosures.extend(leaks)
                self.local.append(dict(self.stamp(), source=source, line="[redacted]" if leaks else line.rstrip(),
                                       redactions=leaks))

    def mark(self, event, **fields):
        with self.lock:
            self.witness.append(dict(self.stamp(), event=event, **fields))

    def rows(self, phase=None, code=200):
        with self.lock:
            return [row for row in self.requests if (phase is None or row["phase"] == phase)
                    and row["http_status"] == code]

    def metrics(self, phase=None, code=200):
        for req in reversed(self.rows(phase, code)):
            if req["path"] == "/v1/metrics" and "metrics" in req:
                return req["metrics"]
        return []

    def close(self, out):
        self.server.shutdown()
        self.worker.join()
        self.server.server_close()
        for name, rows in {"phases": self.windows, "wheel": self.witness, "local": self.local, "otlp": self.requests}.items():
            with (out / (name + ".ndjson")).open("w") as stream:
                for event in rows:
                    stream.write(json.dumps(event, separators=(",", ":")) + "\n")


def value(metrics, name, **subset):
    return max((r["value"] for r in metrics if r["name"] == name and subset.items() <= r["labels"].items()), default=0)
