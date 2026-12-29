# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Run the unchanged 100 Hz wheel with CPython entry/return events on its tick code alone."""
import json
import os
from pathlib import Path
import sys
import time
from types import CodeType


def anchor():
    return [time.monotonic_ns(), time.time_ns(), time.monotonic_ns()]


def main():
    from rclpy.clock import Clock, ClockType

    output, wheel = map(Path, sys.argv[1:3])
    script = compile(wheel.read_bytes(), str(wheel), "exec", dont_inherit=True)
    main_code, = [c for c in script.co_consts if isinstance(c, CodeType) and c.co_name == "main"]
    tick, = [c for c in main_code.co_consts if isinstance(c, CodeType) and c.co_name == "tick"]
    clock = Clock(clock_type=ClockType.STEADY_TIME)

    def ros_anchors():
        return [[time.monotonic_ns(), clock.now().nanoseconds, time.monotonic_ns()] for _ in range(16)]

    # A traced run uses the ordinary packaged launcher on this diagnostic script.
    # All observations stay in memory until the wheel returns.
    events = []
    def entered(code, offset):
        events.append(["entry", *anchor()])

    def returned(code, offset, value):
        events.append(["return", *anchor()])

    monitor = sys.monitoring
    tool = monitor.PROFILER_ID
    monitor.use_tool_id(tool, "wheel callable witness")
    before = ros_anchors()
    try:
        monitor.register_callback(tool, monitor.events.PY_START, entered)
        monitor.register_callback(tool, monitor.events.PY_RETURN, returned)
        monitor.set_local_events(tool, tick, monitor.events.PY_START | monitor.events.PY_RETURN)
        sys.argv = [str(wheel), *sys.argv[3:]]
        sys.path[0] = str(wheel.resolve().parent)
        exec(script, {"__name__": "__main__", "__file__": str(wheel)})
    finally:
        monitor.free_tool_id(tool)
        with output.open("x") as out:
            json.dump({"pid": os.getpid(), "qualname": tick.co_qualname, "ros_anchors_before": before,
                       "ros_anchors_after": ros_anchors(), "events": events}, out, separators=(",", ":"))
            out.write("\n")


if __name__ == "__main__":
    main()
