# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Signal a serving agent while its first OTLP log request awaits acknowledgement."""
import argparse
from contextlib import ExitStack
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import threading
import time

if __package__:
    from .records import decode
    from .status_control import port
else:
    from records import decode
    from status_control import port


def check(agent, out, stalled, command=None):
    out.mkdir(parents=True, exist_ok=False)
    first = threading.Event()
    release = threading.Event()
    packets = []

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            packets.append((self.path, body))
            if self.path == "/v1/logs":
                first.set()
            if stalled or self.path == "/v1/logs":
                release.wait(15)
            self.send_response(200)
            self.send_header("Content-Type", "application/x-protobuf")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_):
            pass

    with ExitStack() as stack:
        server = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Receiver))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        stack.callback(server.shutdown)
        stack.callback(release.set)
        token = secrets.token_hex(24)
        address = ("127.0.0.1", port())
        env = {k: v for k, v in os.environ.items() if not k.startswith(("OTEL_", "ROSKVA_"))}
        env.update(ROSKVA_TOKEN=token, ROSKVA_PORT=str(address[1]), NO_PROXY="127.0.0.1",
                   OTEL_EXPORTER_OTLP_ENDPOINT=f"http://127.0.0.1:{server.server_port}")
        log = stack.enter_context((out / "agent.log").open("w"))
        proc = stack.enter_context(subprocess.Popen([*(command or [agent]), "serve"], env=env, stderr=log))
        stack.callback(lambda: proc.kill() if proc.poll() is None else None)
        until = time.monotonic() + 6
        while True:
            try:
                peer = stack.enter_context(socket.create_connection(address, timeout=2))
                break
            except ConnectionRefusedError:
                if time.monotonic() > until or proc.poll() is not None:
                    raise
                time.sleep(.05)
        stream = stack.enter_context(peer.makefile("rwb"))
        stream.write(token.encode() + b"\n")
        stream.flush()
        assert stream.readline() == b"OK\n"
        now = time.time_ns()
        for event in [{"type": "log", "body": "shutdown-wheel", "logger": "wheel", "severity": 20,
                       "clock": "unix", "stamp_ns": now},
                      {"type": "callback", "runtime": "rclpy", "kind": "timer", "boundary": "invoke",
                       "entity": "wheel#1", "process": "wheel-1", "invocation": "7",
                       "start_unix_ns": now, "duration_ns": 1000, "outcome": "ok"}]:
            stream.write(json.dumps(event).encode() + b"\n")
        stream.flush()
        assert first.wait(6)
        start = time.monotonic()
        proc.terminate()
        if not stalled:
            release.set()
        code = proc.wait(timeout=9)
        elapsed = time.monotonic() - start
    values = []
    for i, (path, body) in enumerate(packets):
        name = f"{i}-{path.split('/')[-1]}.pb"
        (out / name).write_bytes(body)
        values.append(decode(path, body))
    result = {"agent_sha256": hashlib.sha256(agent.read_bytes()).hexdigest(), "exit": code,
              "shutdown_seconds": elapsed, "paths": [p for p, _ in packets]}
    (out / "result.json").write_text(json.dumps(result, indent=2) + "\n")
    if stalled:
        assert code != 0, "stalled gateway did not expire the export drain"
        diagnostic = (out / "agent.log").read_text()
        pending = re.search(r"export flush deadline expired; pending items: logs=(\d+) metrics=(\d+) traces=(\d+)",
                            diagnostic)
        assert pending, "missing counts for items awaiting a terminal OTLP result"
        logs, metrics, traces = map(int, pending.groups())
        # Workers retry independently and share a single drain deadline.
        terminal_logs = int("signal=Logs reason=retry_exhausted" in diagnostic)
        terminal_traces = int("signal=Traces reason=retry_exhausted" in diagnostic)
        assert logs + terminal_logs == traces + terminal_traces == 1 and metrics >= 2, pending.groups()
    else:
        assert code == 0
        assert [x for v in values for x in v["logs"]] == ["shutdown-wheel"]
        assert [x["attrs"]["ros2.invocation"] for v in values for x in v["spans"]] == ["7"]
        assert {x["value"] for v in values for x in v["metrics"]
                if x["name"] == "ros2.callback.duration"} == {1}
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("agent", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    for stalled in (False, True):
        print(check(args.agent.resolve(), args.output / ("stalled" if stalled else "healthy"), stalled))
