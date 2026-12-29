# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""100 Hz ROS fixture with an independent steady-clock witness for V5."""

import argparse
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import sys
import time

PERIOD_NS = 10_000_000


def peak_rss_bytes():
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class ProcessMemoryCounters(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("page_faults", wintypes.DWORD),
                        ("peak_working_set", ctypes.c_size_t), ("working_set", ctypes.c_size_t),
                        ("peak_paged_pool", ctypes.c_size_t), ("paged_pool", ctypes.c_size_t),
                        ("peak_nonpaged_pool", ctypes.c_size_t), ("nonpaged_pool", ctypes.c_size_t),
                        ("pagefile", ctypes.c_size_t), ("peak_pagefile", ctypes.c_size_t)]

        counters = ProcessMemoryCounters()
        counters.cb = ctypes.sizeof(counters)
        kernel = ctypes.WinDLL("kernel32")
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        kernel.K32GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessMemoryCounters),
                                                    wintypes.DWORD]
        if kernel.K32GetProcessMemoryInfo(kernel.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
            return counters.peak_working_set
        return None
    try:
        import resource
    except ImportError:
        return None
    value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return value if sys.platform == "darwin" else value * 1024


def main():
    import rclpy
    from rclpy.clock import Clock, ClockType
    from rclpy.executors import SingleThreadedExecutor
    from rclpy.timer import TimerInfo
    from rclpy.utilities import get_rmw_implementation_identifier
    from std_msgs.msg import Int64

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--periods", required=True, type=int)
    parser.add_argument("--work-us", required=True, type=int)
    parser.add_argument("--witness", required=True, type=Path)
    parser.add_argument("--require-reader", action="store_true")
    parser.add_argument("--campaign-dir", type=Path, help="synchronize an external sampler before and after the release grid")
    args = parser.parse_args()
    if not (2 <= args.periods <= 100_000 and 0 <= args.work_us <= 100_000):
        parser.error("periods must be 2..100000 and work-us must be 0..100000")
    with rclpy.init(args=[]):
        node = rclpy.create_node("wheel_timer", namespace="/timing")
        executor = SingleThreadedExecutor()
        executor.add_node(node)
        clock = Clock(clock_type=ClockType.STEADY_TIME)
        ticks = node.create_publisher(Int64, "ticks", 10)
        # Fixed capacity. Export and file I/O take place outside the measured interval.
        rows = [None] * args.periods
        outside_window_rows = []
        completed = 0

        def tick(info: TimerInfo):
            nonlocal completed
            start = clock.now().nanoseconds
            due = info.expected_call_time.nanoseconds
            if completed >= args.periods or due > last_release + anchor_error:
                outside_window_rows.append([due, start, clock.now().nanoseconds])
                return
            work_until = time.perf_counter_ns() + args.work_us * 1000
            while time.perf_counter_ns() < work_until:
                pass
            ticks.publish(Int64(data=completed))
            rows[completed] = [due, start, clock.now().nanoseconds]
            completed += 1

        timer = node.create_timer(PERIOD_NS / 1e9, tick, clock=clock, autostart=False)
        try:
            if args.require_reader:
                deadline = time.monotonic() + 15
                while ticks.get_subscription_count() == 0:
                    if time.monotonic() > deadline:
                        raise RuntimeError("selected /timing/ticks reader failed to match")
                    executor.spin_once(timeout_sec=0.05)
            # Timer reset stores its epoch inside this bracket. This grid exists even if
            # the executor skips its first release, every release, or the final release.
            if args.campaign_dir:
                def handshake(notice, acknowledgement):
                    (args.campaign_dir / notice).write_text(str(os.getpid()))
                    limit = time.monotonic() + 25
                    while not (args.campaign_dir / acknowledgement).is_file():
                        if time.monotonic() >= limit:
                            raise TimeoutError(acknowledgement)
                        time.sleep(0.01)
                handshake("wheel-ready", "begin")
            left = clock.now().nanoseconds
            timer.reset()
            right = clock.now().nanoseconds
            anchor_error = (right - left + 1) // 2
            first_release = (left + right) // 2 + PERIOD_NS
            last_release = first_release + (args.periods - 1) * PERIOD_NS
            until = last_release + PERIOD_NS
            cpu_start = time.process_time_ns()
            wall_start = time.monotonic_ns()
            while clock.now().nanoseconds < until:
                executor.spin_once(timeout_sec=PERIOD_NS / 1e9)
            elapsed = time.monotonic_ns() - wall_start
            cpu = time.process_time_ns() - cpu_start
            timer.cancel()
            result = {"period_ns": PERIOD_NS, "first_release_ns": first_release,
                      "anchor_error_ns": anchor_error, "rows": rows[:completed],
                      "outside_window_rows": outside_window_rows,
                      "cpu_percent_one_core": 100 * cpu / elapsed, "peak_rss_bytes": peak_rss_bytes(),
                      "python": platform.python_version(), "cpu": platform.machine(),
                      "ros_distro": os.environ.get("ROS_DISTRO"),
                      "rclpy": importlib.metadata.version("rclpy"), "rmw": get_rmw_implementation_identifier()}
            args.witness.write_text(json.dumps(result, separators=(",", ":")) + "\n", encoding="utf-8")
            if args.campaign_dir:
                node.get_logger().warning("V5 completed " + args.campaign_dir.name)
                handshake("wheel-finished", "release")
        finally:
            executor.shutdown()
            node.destroy_node()


if __name__ == "__main__":
    main()
