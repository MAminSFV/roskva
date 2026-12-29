# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Stock ROS fixture for two overlapping callbacks, without an instrumentation dependency."""
import json
from pathlib import Path
import sys
import threading
import time

import rclpy
from rclpy.callback_groups import MutuallyExclusiveCallbackGroup
from rclpy.executors import MultiThreadedExecutor


def main(witness):
    with rclpy.init(args=[]):
        node = rclpy.create_node("wheel_overlap", namespace="/qualification", enable_rosout=False,
                                 start_parameter_services=False)
        executor = MultiThreadedExecutor(num_threads=2)
        executor.add_node(node)
        gate = threading.Barrier(2)
        results = {}
        timers = {}
        groups = [MutuallyExclusiveCallbackGroup() for _ in range(2)]

        def timer_callback(side):
            def tick():
                start, wall = time.monotonic_ns(), time.time_ns()
                timers[side].cancel()
                gate.wait(timeout=6)
                time.sleep(0.025 if side == "left" else 0.045)
                results[side] = [start, time.monotonic_ns(), wall]
            return tick

        try:
            for side, group in zip(("left", "right"), groups):
                timers[side] = node.create_timer(0.005, timer_callback(side), callback_group=group)
            end = time.monotonic() + 10
            while len(results) < 2 and time.monotonic() < end:
                executor.spin_once(timeout_sec=0.05)
        finally:
            executor.shutdown(timeout_sec=3)
            node.destroy_node()
        if len(results) != 2:
            raise RuntimeError("both wheel timers must execute")
        witness.write_text(json.dumps(results) + "\n")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
