# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Restart the real local agent under a live producer and inspect the new OTLP stream."""
import argparse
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
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from shared_io.roskva_wire import Sender


class Receiver(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        with self.server.changed:
            self.server.signals.append((self.path, body))
            self.server.changed.notify_all()
        self.send_response(200)
        self.send_header("Content-Type", "application/x-protobuf")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *_):
        pass


def wait_for(receiver, route, marker, timeout=15):
    with receiver.changed:
        if not receiver.changed.wait_for(
            lambda: any(path == route and marker.encode() in data for path, data in receiver.signals),
            timeout=timeout,
        ):
            raise AssertionError(f"no {route} containing {marker} within {timeout}s")


def start_agent(executable, env):
    agent = subprocess.Popen([str(executable), "serve"], env=env)
    port = int(env["ROSKVA_PORT"])
    try:
        until = time.monotonic() + 8
        while agent.poll() is None and time.monotonic() < until:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1) as peer:
                    peer.sendall(b"incorrect-test-credential\n")
                    if peer.recv(3) != b"":
                        raise AssertionError("agent accepted the wrong token")
                return agent
            except ConnectionRefusedError:
                time.sleep(0.05)
        raise RuntimeError("agent did not start")
    except BaseException:
        agent.kill()
        agent.wait(timeout=5)
        raise


def marker(name):
    return {"type": "log", "logger": "wheel", "body": name, "severity": 20,
            "clock": "unix", "stamp_ns": time.time_ns()}


def check(executable):
    receiver = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
    receiver.changed = threading.Condition()
    receiver.signals = []
    thread = threading.Thread(target=receiver.serve_forever, daemon=True)
    thread.start()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ROSKVA_", "OTEL_"))}
    env.update(ROSKVA_PORT=str(port), ROSKVA_TOKEN=secrets.token_hex(32),
               OTEL_EXPORTER_OTLP_ENDPOINT=f"http://127.0.0.1:{receiver.server_port}",
               NO_PROXY="127.0.0.1")
    sender = None
    agent = None
    try:
        agent = start_agent(executable, env)
        with patch.dict(os.environ, env, clear=True):
            sender = Sender(capacity=4)
        before = secrets.token_hex(16)
        assert sender.emit(marker(before))
        wait_for(receiver, "/v1/logs", before)
        agent.kill()
        agent.wait(timeout=5)
        # Leave the sender and its daemon thread alive across the crash.
        time.sleep(0.4)
        dropped = sum(not sender.emit(marker("outage")) for _ in range(64))
        assert dropped > 0, "bounded producer did not report overflow"
        with receiver.changed:
            receiver.signals.clear()
        agent = start_agent(executable, env)
        # The presence of this series alone now only proves a zero baseline.
        for _ in range(6):
            status = json.loads(subprocess.check_output([executable, "status"], env=env, timeout=6))
            if status["collection_events"].get("producer_queue_full", 0) >= dropped:
                break
        else:
            raise AssertionError("agent did not account for the producer overflow")
        wait_for(receiver, "/v1/metrics", "producer_queue_full")
        after = secrets.token_hex(16)
        assert sender.emit(marker(after))
        wait_for(receiver, "/v1/logs", after)
        print(f"PASS: agent restart, surviving producer, authenticated input, {dropped} admission drops")
    finally:
        if sender:
            sender.close()
        if agent is not None and agent.poll() is None:
            agent.terminate()
            try:
                agent.wait(timeout=8)
            except subprocess.TimeoutExpired:
                agent.kill()
                agent.wait(timeout=5)
        receiver.shutdown()
        receiver.server_close()
        thread.join(timeout=2)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", type=Path, required=True)
    check(parser.parse_args().agent.resolve())
