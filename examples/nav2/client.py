# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Request paths from Nav2 on a synthetic map. Never command a robot."""
import argparse
import json
from pathlib import Path
import time

import rclpy
from action_msgs.msg import GoalStatus
from nav2_msgs.action import ComputePathToPose
from nav_msgs.msg import OccupancyGrid
from rclpy.action import ActionClient
from rclpy.clock import Clock, ClockType
from rclpy.qos import DurabilityPolicy, QoSProfile
from rclpy.timer import TimerInfo


def result(node, future):
    rclpy.spin_until_future_complete(node, future, timeout_sec=12)
    if not future.done():
        raise TimeoutError("Nav2 action timed out")
    return future.result()


def plan(node):
    grid = OccupancyGrid()
    grid.header.frame_id = "map"
    grid.info.resolution = 0.1
    grid.info.width = grid.info.height = 100
    grid.info.origin.orientation.w = 1.0
    grid.data = [0] * 10000
    for y in range(65):
        grid.data[y * 100 + 50] = 100
    publisher = node.create_publisher(OccupancyGrid, "/map", QoSProfile(
        depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL))
    publisher.publish(grid)
    client = ActionClient(node, ComputePathToPose, "/compute_path_to_pose")
    if not client.wait_for_server(timeout_sec=30):
        raise TimeoutError("Nav2 planner unavailable")
    goal = ComputePathToPose.Goal()
    goal.use_start = True
    goal.planner_id = "GridBased"
    for pose, x in ((goal.start, 1.0), (goal.goal, 9.0)):
        pose.header.frame_id = "map"
        pose.pose.orientation.w = 1.0
        pose.pose.position.x = x
        pose.pose.position.y = 1.0

    # Hold off spinning *between* two callbacks. A fast callback can still
    # finish late. Do not delay any Nav2 thread or modify the planner.
    clock = Clock(clock_type=ClockType.STEADY_TIME)
    before = time.monotonic_ns()
    if not before <= clock.now().nanoseconds <= time.monotonic_ns():
        raise RuntimeError("ROS steady clock and monotonic witness disagree")
    samples = []
    count, hold_until = 0, None

    def tick(info: TimerInfo):
        nonlocal count, hold_until
        entered = time.monotonic_ns()
        expected = info.expected_call_time.nanoseconds
        taken = info.actual_call_time.nanoseconds
        count += 1
        if count == 15:
            hold_until = expected + 50_000_000 + 30_000_000
        samples.append((taken - expected, entered - expected, time.monotonic_ns() - expected))

    node.create_timer(0.05, tick, clock=clock)
    while count < 15:
        rclpy.spin_once(node, timeout_sec=0.1)
    time.sleep(max(0, hold_until - clock.now().nanoseconds) / 1e9)
    for _ in range(3):
        end = time.monotonic() + 1
        while time.monotonic() < end:
            rclpy.spin_once(node, timeout_sec=0.1)
        handle = result(node, client.send_goal_async(goal))
        if not handle.accepted:
            raise RuntimeError("Nav2 rejected the synthetic goal")
        response = result(node, handle.get_result_async())
        path = response.result.path.poses
        if (response.status != GoalStatus.STATUS_SUCCEEDED or response.result.error_code
                or not path or max(p.pose.position.y for p in path) < 6.4):
            raise RuntimeError(f"Nav2 failed to route around the wall ({response.result.error_code})")
        node.get_logger().info(f"Nav2 pilot path verified with {len(path)} poses")
    if count < 16:
        raise RuntimeError("pilot timer stopped after the delayed spin")
    return samples


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--witness", type=Path)
    options, ros_args = parser.parse_known_args()
    with rclpy.init(args=ros_args):
        node = rclpy.create_node("roskva_nav2_client")
        try:
            samples = plan(node)
            if options.witness:
                with options.witness.open("x") as output:
                    json.dump(samples, output)
        finally:
            node.destroy_node()
