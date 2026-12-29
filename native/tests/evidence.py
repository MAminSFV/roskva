# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Local OTLP trace witness used by both native provider drivers."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import signal
import socket
import subprocess
import threading

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def send_health_marker(peer, token, reason):
    """Only send a trial marker after the agent admits this producer."""
    peer.sendall((token + "\n").encode())
    with peer.makefile("rb") as reader:
        if reader.readline(3) != b"OK\n":
            raise ConnectionError("agent did not acknowledge trial marker connection")
    line = json.dumps({"type": "health", "reason": reason, "count": 1})
    peer.sendall((line + "\n").encode())


def start(stack, args, env):
    process = subprocess.Popen(args, env=env)

    def stop():
        if process.poll() is None:
            if os.name == "nt":
                process.terminate()
            else:
                process.send_signal(signal.SIGINT)
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
    stack.callback(stop)
    return process


class Evidence:
    def __init__(self, entity="/wheel/ticks"):
        self.entity = entity
        self.lock = threading.Lock()
        self.spans = []
        self.subscription_count = 0

    def ingest(self, body):
        request = ExportTraceServiceRequest.FromString(body)
        with self.lock:
            for resource in request.resource_spans:
                if not any(kv.key == "service.name" and kv.value.string_value == "roskva-agent"
                           for kv in resource.resource.attributes):
                    continue
                for scope in resource.scope_spans:
                    if scope.scope.name != "roskva":
                        continue
                    for span in scope.spans:
                        attrs = {kv.key: getattr(kv.value, kv.value.WhichOneof("value"))
                                 for kv in span.attributes}
                        if self.entity is None or attrs.get("ros2.entity") == self.entity:
                            self.spans.append({"name": span.name, **attrs,
                                               "start": span.start_time_unix_nano,
                                               "end": span.end_time_unix_nano})

    def ingest_metrics(self, body):
        request = ExportMetricsServiceRequest.FromString(body)
        for resource in request.resource_metrics:
            for scope in resource.scope_metrics:
                for metric in scope.metrics:
                    if metric.name != "ros2.callback.duration":
                        continue
                    for point in metric.histogram.data_points:
                        attrs = {kv.key: kv.value.string_value for kv in point.attributes}
                        if (attrs.get("ros2.kind"), attrs.get("ros2.runtime"), attrs.get("ros2.boundary")) == (
                                "subscription", "rclcpp", "ros2.executor.dispatch"):
                            with self.lock:
                                self.subscription_count = max(self.subscription_count, point.count)

    def count(self):
        with self.lock:
            return self.subscription_count

    def snapshot(self):
        with self.lock:
            return list(self.spans)


def collector(stack, evidence):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path == "/v1/traces":
                evidence.ingest(body)
            elif self.path == "/v1/metrics":
                evidence.ingest_metrics(body)
            elif self.path != "/v1/logs":
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/x-protobuf")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, fmt, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    stack.callback(server.server_close)
    stack.callback(server.shutdown)
    return f"http://127.0.0.1:{server.server_port}"
