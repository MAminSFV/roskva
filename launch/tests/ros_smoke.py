# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Run an existing wheel node under the provider using the native Lyrical Python."""
import argparse
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid

ROOT = Path(__file__).resolve().parents[2]


def main(packaged):
    import rclpy
    from example_interfaces.srv import AddTwoInts
    from rclpy.node import Node
    from std_msgs.msg import Int64

    launcher = [sys.executable, str(ROOT / "launch/roskva.py")]
    prefix = "/wheel_test_" + uuid.uuid4().hex
    seen = set()
    finished = threading.Event()
    token = secrets.token_hex(32)

    def collect(listener):
        with listener.accept()[0] as peer, peer.makefile("rb") as stream:
            if stream.readline(257).rstrip(b"\n") != token.encode("ascii"):
                return
            peer.sendall(b"OK\n")
            for line in stream:
                event = json.loads(line)
                if (event.get("type") == "callback" and event.get("runtime") == "rclpy"
                        and event.get("boundary") == "invoke" and event.get("outcome") == "ok"):
                    seen.add(event["kind"])
                    if seen == {"timer", "subscription", "service"}:
                        finished.set()
                        return

    with tempfile.TemporaryDirectory() as tmp, socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(10)
        env = {**os.environ, "ROSKVA_PORT": str(listener.getsockname()[1]),
               "ROSKVA_TOKEN": token}
        profile_args = []
        if not packaged:
            profile = Path(tmp) / "profile.json"
            profile.write_bytes(subprocess.check_output([*launcher, "profile"], env=env))
            profile_args = ["--profile", str(profile)]
        worker = threading.Thread(target=collect, args=(listener,), daemon=True)
        worker.start()
        # Unique namespace avoids collision with any existing copy of the toy node.
        child = subprocess.Popen([*launcher, "run", "--strict", *profile_args,
                                  str(ROOT / "examples/wheel-controller/controller.py"),
                                  "--ros-args", "-r", "__ns:=" + prefix], env=env)
        try:
            with rclpy.init():
                driver = Node("native_probe_driver", namespace=prefix)
                feedback = []
                try:
                    publisher = driver.create_publisher(Int64, "ticks", 10)
                    driver.create_subscription(Int64, "last_tick",
                                               lambda msg: feedback.append(msg.data), 10)
                    client = driver.create_client(AddTwoInts, "add")
                    if not client.wait_for_service(timeout_sec=10):
                        raise RuntimeError("wheel controller service did not appear")
                    response = client.call_async(AddTwoInts.Request(a=19, b=23))
                    deadline = time.monotonic() + 10
                    while time.monotonic() < deadline and child.poll() is None:
                        publisher.publish(Int64(data=7))
                        rclpy.spin_once(driver, timeout_sec=0.05)
                        if 7 in feedback and response.done() and finished.is_set():
                            if response.result().sum != 42:
                                raise RuntimeError("incorrect service result")
                            print("PASS: service sum 42, echoed tick 7 and three callable span inputs")
                            return
                    raise RuntimeError("callback coverage or expected application output missing")
                finally:
                    driver.destroy_node()
        finally:
            child.terminate()
            try:
                child.wait(timeout=3)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--packaged", action="store_true", help="test automatic packaged profile selection")
    main(parser.parse_args().packaged)
