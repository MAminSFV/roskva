# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Exercise the observer against live ROS entities using the activated Lyrical interpreter."""

import argparse
from contextlib import ExitStack
from pathlib import Path
import re
import subprocess
import sys
import time
import uuid

from .__main__ import Observer, parse_options


class Evidence:
    def __init__(self, scope, sender=None):
        self.scope = scope
        self.sender = sender
        self.received = set()
        self.pairs = {}

    def emit(self, event):
        if self.sender is not None:
            self.sender.emit(event)
        kind = event["type"]
        if kind == "graph" and event["nodes"] >= 2:
            self.received.add("graph")
        elif kind == "topic" and event["count"] == 1 and event["topic"] == self.scope + "/ticks":
            self.received.add("topic")
        elif (kind == "log" and event["body"] == "wheel smoke tick received"
              and event["severity"] == 30 and self.scope[1:] in event["logger"]):
            self.received.add("log")
        elif kind == "service" and event["service"] == self.scope + "/add" and event["clock"] == "unix":
            key = event["gid"], event["sequence"], event["epoch"]
            self.pairs.setdefault(key, set()).add(event["phase"])
            if self.pairs[key] == {"request", "response"}:
                self.received.add("service")


def run(scope, evidence):
    import rclpy
    from example_interfaces.srv import AddTwoInts
    from rclpy.clock import Clock, ClockType
    from rclpy.executors import SingleThreadedExecutor
    from rclpy.node import Node
    from rclpy.qos import QoSProfile
    from rclpy.service_introspection import ServiceIntrospectionState
    from std_msgs.msg import Int64

    wheel = Path(__file__).resolve().parents[1] / "examples/wheel-controller/controller.py"
    options = parse_options(["--topic", scope + "/ticks", "--service", scope + "/add",
                             "--unix-service", scope + "/add", "--interval", "0.2"])
    child = subprocess.Popen([sys.executable, str(wheel), "--ros-args", "-r", "__ns:=" + scope])
    try:
        with rclpy.init():
            owner = Node("observer", namespace=scope, enable_rosout=False, start_parameter_services=False)
            driver = Node("driver", namespace=scope)
            executor = SingleThreadedExecutor()
            try:
                Observer(owner, evidence, options)
                pub = driver.create_publisher(Int64, "ticks", 10)
                client = driver.create_client(AddTwoInts, "add")
                clock = Clock(clock_type=ClockType.SYSTEM_TIME)
                client.configure_introspection(clock, QoSProfile(depth=16), ServiceIntrospectionState.METADATA)
                executor.add_node(owner)
                executor.add_node(driver)
                future = None
                checked_reply = False
                deadline = time.monotonic() + 30
                next_tick = 0.0
                next_request = 0.0
                while child.poll() is None and time.monotonic() < deadline:
                    now = time.monotonic()
                    if now >= next_tick:
                        pub.publish(Int64(data=7))
                        next_tick = now + 0.1
                    if future is not None and future.done():
                        assert future.result().sum == 42, "incorrect toy service result"
                        checked_reply = True
                        future = None
                    if (future is None and now >= next_request and client.service_is_ready()
                            and driver.count_subscribers(scope + "/add/_service_event") > 0):
                        future = client.call_async(AddTwoInts.Request(a=19, b=23))
                        next_request = now + 0.3
                    executor.spin_once(timeout_sec=0.05)
                    if checked_reply and evidence.received == {"graph", "log", "topic", "service"}:
                        print("PASS: native graph, ROS warning, tick receipts and matching client service events")
                        return
                raise RuntimeError(f"missing native ROS evidence; observed {sorted(evidence.received)}")
            finally:
                executor.shutdown()
                driver.destroy_node()
                owner.destroy_node()
    finally:
        child.terminate()
        try:
            child.wait(timeout=3)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--namespace", default="/observer_test_" + uuid.uuid4().hex[:8])
    parser.add_argument("--forward", action="store_true", help="send the live observations to a running agent")
    args = parser.parse_args()
    if not re.fullmatch(r"/[a-zA-Z_][a-zA-Z_0-9]*", args.namespace):
        parser.error("namespace must be one absolute ROS name token")
    with ExitStack() as resources:
        sender = None
        if args.forward:
            from shared_io.roskva_wire import Sender
            sender = Sender()
            resources.callback(sender.close)
        run(args.namespace, Evidence(args.namespace, sender))


if __name__ == "__main__":
    main()
