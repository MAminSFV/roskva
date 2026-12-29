# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Run against a compiled recorder_driver to check the local wire contract."""
import json
import os
import secrets
import socket
import subprocess
import sys


def run(driver):
    token = secrets.token_hex(24)
    with socket.create_server(("127.0.0.1", 0)) as server:
        server.settimeout(5)
        env = dict(os.environ, ROSKVA_PORT=str(server.getsockname()[1]), ROSKVA_TOKEN=token)
        with subprocess.Popen([driver], env=env, stdin=subprocess.PIPE) as child:
            try:
                with server.accept()[0] as client:
                    client.settimeout(5)
                    with client.makefile("rb") as reader:
                        assert reader.readline().rstrip() == token.encode()
                        client.sendall(b"OK\n")
                        ready, delivery, other, failing = (json.loads(reader.readline()) for _ in range(4))
                        assert ready == {"type": "health", "reason": "rclcpp_provider_ready", "count": 1}
                        assert delivery["delivery"] == "intra" and delivery["duration_ns"] >= 5_000_000
                        assert delivery["boundary"] == "dispatch" and delivery["outcome"] == "unknown"
                        assert other["entity_instance"] != delivery["entity_instance"]
                        assert failing["kind"] == "service" and failing["outcome"] == "error"
                        assert failing["process"] == delivery["process"]
                        assert failing["invocation"] != delivery["invocation"]
            finally:
                child.stdin.close()
            assert child.wait(timeout=4) == 0


if __name__ == "__main__":
    run(sys.argv[1])
