# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""A stock wheel whose first real ROS timer records its argument and raises a known fault."""
import json
import os
from pathlib import Path
import sys
import threading
import time


class WheelFault(RuntimeError):
    pass


def main(path, mode):
    def mark(event, **fields):
        record = {"event": event, "pid": os.getpid(), "unix_ns": time.time_ns(), **fields}
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record) + "\n")
            stream.flush()
            os.fsync(stream.fileno())

    mark("startup")
    import rclpy
    from rclpy.executors import MultiThreadedExecutor, SingleThreadedExecutor
    from rclpy.timer import TimerInfo

    with rclpy.init(args=[]):
        node = rclpy.create_node("startup_wheel", start_parameter_services=False, enable_rosout=False)
        executor = SingleThreadedExecutor() if mode == "single" else MultiThreadedExecutor(num_threads=2)
        executor.add_node(node)
        fault_started = threading.Event()
        reap = node.create_guard_condition(lambda: None)

        def tick(info: TimerInfo):
            timer.cancel()
            mark("callback", argument_type=type(info).__name__, release_ns=info.expected_call_time.nanoseconds)
            mark("raising")
            fault_started.set()
            raise WheelFault("wheel encoder unavailable")

        timer = node.create_timer(0.03, tick)
        try:
            until = time.monotonic() + 5
            while time.monotonic() < until:
                # Lyrical's multi-threaded executor inspects completed futures
                # when it dispatches another ready entity. A cancelled one-shot
                # timer leaves this fixture idle, so provide ordinary guard work.
                if fault_started.is_set():
                    reap.trigger()
                executor.spin_once(timeout_sec=0.05)
            raise TimeoutError("wheel fault never reached the executor caller")
        except WheelFault as exc:
            mark("caught", exception_type=type(exc).__name__, message=str(exc))
            return 43
        finally:
            executor.shutdown(timeout_sec=3)
            node.destroy_node()


if __name__ == "__main__":
    raise SystemExit(main(Path(sys.argv[1]), sys.argv[2]))
