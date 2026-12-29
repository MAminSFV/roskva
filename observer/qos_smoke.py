# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Measure real visible, matched and received counts through a QoS incompatibility."""
import argparse
from contextlib import ExitStack
import json
from pathlib import Path
import time
from uuid import uuid4

from .__main__ import Observer, parse_options


def run():
    import rclpy
    from rclpy.executors import SingleThreadedExecutor
    from rclpy.qos import QoSProfile, ReliabilityPolicy
    from rclpy.utilities import get_rmw_implementation_identifier
    from std_msgs.msg import Int64, ByteMultiArray

    prefix = "/qos_" + uuid4().hex[:12]
    topic, unselected = prefix + "/ticks", prefix + "/unused"
    class Capture:
        def __init__(self):
            self.latest = {}
            self.receipts = 0

        def emit(self, record):
            if record.get("topic") == topic:
                self.receipts += record["count"]
                if "visible" in record:
                    self.latest = record
    with ExitStack() as stack:
        stack.enter_context(rclpy.init())
        owner = rclpy.create_node("observer", namespace=prefix, enable_rosout=False)
        driver = rclpy.create_node("driver", namespace=prefix)
        stack.callback(owner.destroy_node)
        stack.callback(driver.destroy_node)
        executor = SingleThreadedExecutor()
        stack.callback(executor.shutdown)
        executor.add_node(owner)
        executor.add_node(driver)
        sender = Capture()
        reliable = driver.create_publisher(Int64, topic, 10)
        driver.create_publisher(ByteMultiArray, unselected, 10)
        observer = Observer(owner, sender, parse_options(["--topic", topic + "=std_msgs/msg/Int64",
                                                         "--topic-qos", "reliable", "--interval", "0.2"]))
        def until(condition, seconds=8):
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                executor.spin_once(timeout_sec=0.05)
                if condition():
                    return
            raise AssertionError(f"unexpected QoS state: {sender.latest}, receipts={sender.receipts}")

        def state(visible, matched, coverage):
            until(lambda: (sender.latest.get("visible"), sender.latest.get("matched"),
                           sender.latest.get("coverage")) == (visible, matched, coverage))
            return dict(sender.latest, receipts=sender.receipts)

        result = {"rmw": get_rmw_implementation_identifier(), "full_idle": state(1, 1, "full")}
        incompatible = driver.create_publisher(Int64, topic, QoSProfile(
            depth=10, reliability=ReliabilityPolicy.BEST_EFFORT))
        state(2, 1, "partial")
        for index in range(24):
            incompatible.publish(Int64(data=index))
            executor.spin_once(timeout_sec=0.02)
        result["partial"] = state(2, 1, "partial")
        assert sender.receipts == 0, "unexpected receipt from an incompatible publisher"
        driver.destroy_publisher(incompatible)
        state(1, 1, "full")
        reliable.publish(Int64(data=123))
        until(lambda: sender.receipts == 1)
        result["recovered"] = state(1, 1, "full")
        driver.destroy_publisher(reliable)
        result["unavailable"] = state(0, 0, "unavailable")
        result["unselected_readers"] = driver.count_subscribers(unselected)
        assert result["unselected_readers"] == 0
        assert observer is not None  # Keep the production observer alive throughout the trial.
        return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    result = run()
    if args.output:
        args.output.write_text(json.dumps(result, indent=2) + "\n")
    print("PASS: idle matched writer, active incompatible writer, recovery and zero unselected readers")
