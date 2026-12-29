# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Reconcile partial OTLP acknowledgements with an installed serving agent's loss counters."""
import argparse
import base64
from collections import Counter
from contextlib import ExitStack
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import subprocess
import threading
import time

from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceResponse
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceResponse
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceResponse

if __package__:
    from .records import decode
else:
    from records import decode

SIGNALS = {"logs": (ExportLogsServiceResponse, "rejected_log_records", 1),
           "metrics": (ExportMetricsServiceResponse, "rejected_data_points", 3),
           "traces": (ExportTraceServiceResponse, "rejected_spans", 2)}
PHASES = ("partial", "invalid", "restored")


def phase_of(signal, values):
    if signal == "logs":
        return {s.split("-")[0] for s in values["logs"]}
    if signal == "traces":
        return {s["attrs"]["ros2.entity"].split("#")[0] for s in values["spans"]}
    return {PHASES[p["value"] - 10] for p in values["metrics"]
            if p["name"] == "ros2.graph.nodes" and p["value"] in (10, 11, 12)}


class Gateway(BaseHTTPRequestHandler):
    def do_POST(self):
        signal = self.path.split("/")[-1]
        body = self.rfile.read(int(self.headers["Content-Length"]))
        values = decode(self.path, body)
        phases = phase_of(signal, values)
        signal_key = "spans" if signal == "traces" else signal
        count = len(values[signal_key])
        message, field, partial = SIGNALS[signal]
        reply = message()
        with self.server.changed:
            for phase in phases:
                if (phase, signal) not in self.server.seen:
                    if phase != "restored":
                        setattr(reply.partial_success, field, partial if phase == "partial" else count + 1)
                    self.server.seen.add((phase, signal))
            payload = reply.SerializeToString()
            self.server.stream.write(json.dumps({"path": self.path, "body": base64.b64encode(body).decode(),
                                                 "reply": base64.b64encode(payload).decode()}) + "\n")
            self.server.stream.flush()
            self.server.changed.notify_all()
        self.send_response(200)
        self.send_header("Content-Type", "application/x-protobuf")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *_):
        pass


def audit(out):
    rejections = {}
    health = {}
    logs, spans = Counter(), Counter()
    body_ids = set()
    for row in map(json.loads, (out / "wire.ndjson").read_bytes().splitlines()):
        signal = row["path"].split("/")[-1]
        message, field, partial = SIGNALS[signal]
        body = base64.b64decode(row["body"], validate=True)
        assert (signal, body) not in body_ids, "duplicate OTLP submission after acknowledgement"
        body_ids.add((signal, body))
        values = decode(row["path"], body)
        assert all(r["ros2.scope"] == "partial-trial" for r in values["resources"])
        logs.update(values["logs"])
        spans.update(s["attrs"]["ros2.invocation"] for s in values["spans"])
        points = values["metrics"]
        for point in points:
            if point["name"] == "ros2.collection.events":
                reason = point["labels"]["reason"]
                health[reason] = max(health.get(reason, 0), point["value"])
        response = message.FromString(base64.b64decode(row["reply"], validate=True))
        rejected = getattr(response.partial_success, field)
        if rejected:
            phase, = phase_of(signal, values)
            key = (phase, signal)
            assert key not in rejections
            n = len(values["spans" if signal == "traces" else signal])
            assert phase in ("invalid", "partial")
            assert rejected == (partial if phase == "partial" else n + 1)
            if phase == "partial":
                assert 0 < rejected < n
            rejections[key] = n
    assert logs == Counter(f"{phase}-{i}" for phase in PHASES for i in range(4))
    assert spans == Counter(str(i) for i in range(1, 13))
    assert len(rejections) == 6
    final = json.loads((out / "status.json").read_bytes())
    for signal, (_, _, partial) in SIGNALS.items():
        assert final["export"][signal] == {"rejected_items": partial, "unconfirmed_items": rejections["invalid", signal],
                                          "last_result": "accepted", "queue_dropped_items": 0}
    expected = {"export_partial": 6, "export_failed": sum(rejections["invalid", s] for s in SIGNALS)}
    for name, number in expected.items():
        assert final["collection_events"][name] == health[name] == number
    return {"verdict": "pass", "confirmed_rejected": {s: SIGNALS[s][2] for s in SIGNALS},
            "unconfirmed": {s: rejections["invalid", s] for s in SIGNALS}, "exported_health": expected,
            "log_records": sum(logs.values()), "callback_spans": sum(spans.values())}


def run(agent, out, command=None):
    command = command or [str(agent)]
    out.mkdir(parents=True, exist_ok=False)
    (out / "agent.sha256").write_text(hashlib.sha256(agent.read_bytes()).hexdigest() + "\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OTEL_", "ROSKVA_"))}
    with ExitStack() as stack:
        server = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Gateway))
        server.seen, server.changed = set(), threading.Condition()
        server.stream = stack.enter_context((out / "wire.ndjson").open("x"))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        stack.callback(server.shutdown)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        token = secrets.token_hex(24)
        env.update(ROSKVA_TOKEN=token, ROSKVA_PORT=str(port), ROSKVA_SAMPLE_RATE="1",
                   ROSKVA_SCOPE="partial-trial", NO_PROXY="127.0.0.1",
                   OTEL_EXPORTER_OTLP_ENDPOINT=f"http://127.0.0.1:{server.server_port}")
        log = stack.enter_context((out / "agent.log").open("w"))
        proc = subprocess.Popen([*command, "serve"], env=env, stdout=log, stderr=log)
        def stop():
            if proc.poll() is None:
                proc.send_signal(signal.SIGTERM)
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
        stack.callback(stop)
        until = time.monotonic() + 10
        while True:
            try:
                peer = stack.enter_context(socket.create_connection(("127.0.0.1", port), timeout=3))
                break
            except ConnectionRefusedError:
                if time.monotonic() >= until or proc.poll() is not None:
                    raise
                time.sleep(0.05)
        stream = stack.enter_context(peer.makefile("rwb"))
        stream.write(token.encode() + b"\n")
        stream.flush()
        assert stream.readline() == b"OK\n"
        for index, phase in enumerate(PHASES):
            records = [{"type": "graph", "nodes": 10 + index, "publishers": 1, "subscriptions": 1}]
            for i in range(4):
                now = time.time_ns()
                records.extend([{"type": "log", "body": f"{phase}-{i}", "logger": "wheel", "severity": 20,
                                 "clock": "unix", "stamp_ns": now},
                                {"type": "callback", "runtime": "rclpy", "kind": "timer", "boundary": "invoke",
                                 "entity": phase + "#1", "process": "wheel-1", "invocation": str(4*index+i+1),
                                 "start_unix_ns": now, "duration_ns": 1000, "outcome": "ok"}])
            stream.write(b"".join(json.dumps(event).encode() + b"\n" for event in records))
            stream.flush()
            with server.changed:
                if not server.changed.wait_for(lambda: all((phase, s) in server.seen for s in SIGNALS), timeout=12):
                    raise TimeoutError(f"gateway did not observe all {phase} workload signals")
        until = time.monotonic() + 12
        while True:
            status = subprocess.check_output([*command, "status"], env=env, timeout=5)
            (out / "status.json").write_bytes(status)
            try:
                with server.changed:
                    result = audit(out)
                break
            except (AssertionError, KeyError):
                if time.monotonic() > until:
                    raise
        (out / "audit.json").write_text(json.dumps(result, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if not __debug__:
        parser.error("enable assertions")
    if args.agent:
        run(args.agent.resolve(strict=True), args.out)
    print(json.dumps(audit(args.out)))
