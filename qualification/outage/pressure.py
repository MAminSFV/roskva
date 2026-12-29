# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Live queue saturation and OTLP recovery. Only Linux checks the resource ceilings."""
import argparse
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import threading
import time

from status_control import port

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from recovery_smoke import marker, start_agent
from timing.collection_usage import process_reading


def check(agent, isolated_logs=False):
    restored = threading.Event()
    received = threading.Event()
    fresh = secrets.token_hex(24)
    healthy = {"/v1/metrics": 0, "/v1/traces": 0}

    class Collector(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            accepted = restored.is_set()
            if isolated_logs and not accepted and self.path in healthy:
                healthy[self.path] += 1
                accepted = True
            if accepted and self.path == "/v1/logs" and fresh.encode() in body:
                received.set()
            self.send_response(200 if accepted else 503)
            self.send_header("Content-Type", "application/x-protobuf")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_):
            pass

    with ExitStack() as stack:
        host = "127.0.0.1"
        gateway = stack.enter_context(ThreadingHTTPServer((host, 0), Collector))
        threading.Thread(target=gateway.serve_forever, daemon=True).start()
        stack.callback(gateway.shutdown)
        address = host, port()
        env = {k: v for k, v in os.environ.items() if not k.startswith(("ROSKVA_", "OTEL_"))}
        env.update(ROSKVA_PORT=str(address[1]), ROSKVA_TOKEN=secrets.token_hex(24),
                   NO_PROXY=host, OTEL_EXPORTER_OTLP_ENDPOINT=f"http://{host}:{gateway.server_port}")
        process = stack.enter_context(start_agent(agent, env))
        stack.callback(lambda: process.kill() if process.poll() is None else None)
        peer = stack.enter_context(socket.create_connection(address, timeout=3))
        peer.sendall((env["ROSKVA_TOKEN"] + "\n").encode())
        with peer.makefile("rb") as reply:
            assert reply.readline() == b"OK\n"

        def status():
            raw = subprocess.check_output([agent, "status"], env=env, timeout=6)
            return json.loads(raw)["export"]

        def resources():
            if not sys.platform.startswith("linux"):
                return None
            rss = process_reading(process.pid)[1]
            return rss, len(list(Path(f"/proc/{process.pid}/fd").iterdir()))

        # Send over 64 MiB through the same connection. An unbounded backlog
        # would retain most of it at the gateway's retry-limited drain rate.
        initial = resources()
        batch = (json.dumps(marker("x" * 2048)) + "\n").encode() * 128
        samples = []
        started = time.monotonic()
        for i in range(256):
            if isolated_logs and i % 32 == 0:
                event = dict(type="callback", boundary="invoke", runtime="rclpy", kind="timer",
                             entity="wheel", invocation=str(i + 1), process="wheel-1", duration_ns=100,
                             start_unix_ns=time.time_ns(), outcome="ok")
                peer.sendall((json.dumps(event) + "\n").encode())
            peer.sendall(batch)
            time.sleep(0.025)
            samples.append(resources())
        signals = status()
        outage = signals["logs"]
        elapsed = time.monotonic() - started
        assert outage["queue_dropped_items"] > 0 and outage["unconfirmed_items"] > 0, outage
        if isolated_logs:
            for route, count in healthy.items():
                entry = signals[route.split("/")[-1]]
                assert count >= 3 and entry["last_result"] == "accepted", (route, count, entry)
                assert entry["unconfirmed_items"] == entry["queue_dropped_items"] == 0, entry
        rss_growth = fd_growth = None
        if initial:
            rss_growth = max(rss for rss, _ in samples) - initial[0]
            fd_growth = max(fds for _, fds in samples) - initial[1]
            assert rss_growth < 24 * 1024**2 and fd_growth <= 8, (rss_growth, fd_growth)

        restored.set()
        resumed = time.monotonic()
        while not received.is_set() and time.monotonic() - resumed < 10:
            peer.sendall((json.dumps(marker(fresh)) + "\n").encode())
            received.wait(0.3)
        assert received.is_set(), "fresh marker missing after recovery"
        recovery = time.monotonic() - resumed
        after = status()["logs"]
        assert after["last_result"] == "accepted", after
        assert after["queue_dropped_items"] >= outage["queue_dropped_items"]
        process.terminate()
        assert process.wait(timeout=8) == 0
        return dict(offered_bytes=len(samples) * len(batch), outage_seconds=elapsed,
                    peak_rss_growth_bytes=rss_growth, peak_fd_growth=fd_growth,
                    log_export_during_outage=outage, fresh_log_after_seconds=recovery,
                    log_export_after_recovery=after, healthy_receipts_during_log_outage=healthy if isolated_logs else None)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", type=Path, required=True)
    parser.add_argument("--isolated-logs", action="store_true", help="fail only the log route")
    args = parser.parse_args()
    print(json.dumps(check(args.agent.resolve(), args.isolated_logs), indent=2))
