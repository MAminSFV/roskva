# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Exercise authenticated local status with all 32 producer slots occupied."""
import argparse
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import subprocess
import tempfile
import threading
import time


def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class UnavailableGateway(BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(503)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *_):
        pass


def check(agent):
    return check_command([str(agent)])


def check_command(command):
    host = "127.0.0.1"
    token, private = secrets.token_hex(24), secrets.token_hex(24)
    with ExitStack() as stack:
        gateway = stack.enter_context(ThreadingHTTPServer((host, 0), UnavailableGateway))
        threading.Thread(target=gateway.serve_forever, daemon=True).start()
        stack.callback(gateway.shutdown)
        endpoint = f"http://{host}:{gateway.server_port}"
        address = host, port()
        env = {k: v for k, v in os.environ.items() if not k.startswith(("ROSKVA_", "OTEL_"))}
        env.update(ROSKVA_TOKEN=token, ROSKVA_PORT=str(address[1]), ROSKVA_SAMPLE_RATE="0",
                   ROSKVA_SESSION_ID=secrets.token_hex(16),
                   ROSKVA_SCOPE="operator-controls", NO_PROXY=host,
                   OTEL_EXPORTER_OTLP_METRICS_ENDPOINT=f"{endpoint}/private/{private}?key={private}",
                   OTEL_EXPORTER_OTLP_HEADERS=f"authorization=Bearer%20{private}",
                   OTEL_EXPORTER_OTLP_ENDPOINT=endpoint)
        log = stack.enter_context(tempfile.TemporaryFile())
        process = subprocess.Popen([*command, "serve"], env=env, stdout=log, stderr=log)
        def stop():
            process.send_signal(signal.SIGTERM)
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        stack.callback(stop)
        def query(credential):
            return subprocess.run([*command, "status"], env={**env, "ROSKVA_TOKEN": credential},
                                  capture_output=True, timeout=6)
        until = time.monotonic() + 6
        while True:
            try:
                first = stack.enter_context(socket.create_connection(address, timeout=2))
                break
            except ConnectionRefusedError:
                if process.poll() is not None or time.monotonic() >= until:
                    raise
                time.sleep(.05)
        for i in range(32):
            peer = first if i == 0 else stack.enter_context(socket.create_connection(address, timeout=2))
            peer.sendall((token + "\n").encode())
            with peer.makefile("rb") as reader:
                assert reader.readline() == b"OK\n"
        with socket.create_connection(address, timeout=2) as over_capacity:
            over_capacity.sendall((token + "\n").encode())
            assert over_capacity.recv(3) == b""
        wrong = query(secrets.token_hex(24))
        assert wrong.returncode and not wrong.stdout
        event = {"type": "callback", "runtime": "rclpy", "boundary": "invoke", "kind": "timer",
                 "entity": private, "process": "71-123abc", "invocation": "1", "outcome": "ok",
                 "duration_ns": 1_000_000, "start_unix_ns": time.time_ns()}
        for ident in ("71-123abc", private):
            first.sendall((json.dumps({**event, "process": ident}) + "\n").encode())
        for _ in range(5):
            reply = query(token)
            assert reply.returncode == 0, reply.stderr
            snapshot = json.loads(reply.stdout)
            if snapshot["export"]["metrics"]["unconfirmed_items"] > 0:
                break
        assert snapshot["authenticated_producers"] == 32
        assert snapshot["session_id"] == env["ROSKVA_SESSION_ID"]
        assert snapshot["sample_rate"] == 0 and snapshot["resource"]["ros2.scope"] == "operator-controls"
        assert snapshot["export"]["metrics"]["unconfirmed_items"] > 0, (snapshot["export"], snapshot["collection_events"], snapshot["callbacks"])
        assert snapshot["export_origins"]["metrics"] == endpoint
        assert snapshot["callback_status_omitted_records"] == 1
        assert snapshot["collection_events"]["sampled_out"] == 2
        row, = snapshot["callbacks"]
        assert row["process"] == "71-123abc" and row["counts"] == {"timer": 1, "service": 0, "subscription": 0}
        assert all(secret.encode() not in reply.stdout + reply.stderr + wrong.stderr for secret in (token, private))
        return {"authenticated_producers": 32, "extra_producer_refused": True, "wrong_token_refused": True,
                "status_under_saturation": True, "payload_and_credentials_absent": True,
                "unattributed_records": 1, "sampled_out_callbacks": 2}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(check(args.agent.resolve()), indent=2))
