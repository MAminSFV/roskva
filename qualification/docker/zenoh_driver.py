# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Compare short-lived Zenoh driver contexts with isolated stock and traced wheel controls."""
import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time


TOPIC_CASES = ("topic-only", "topic-explicit-executor")


def echo_tick(node, case):
    from rclpy import spin_once
    from rclpy.executors import SingleThreadedExecutor
    from std_msgs.msg import Int64

    feedback = []
    publisher = node.create_publisher(Int64, "ticks", 10)
    node.create_subscription(Int64, "last_tick", lambda msg: feedback.append(msg.data), 10)
    executor = SingleThreadedExecutor(context=node.context) if case == "topic-explicit-executor" else None
    try:
        deadline = time.monotonic() + 30
        while not (publisher.get_subscription_count() and node.count_publishers("/probe/last_tick")):
            if time.monotonic() >= deadline:
                raise TimeoutError("wheel topic discovery")
            spin_once(node, executor=executor, timeout_sec=0.05)
        publisher.publish(Int64(data=71))
        while 71 not in feedback:
            if time.monotonic() >= deadline:
                raise TimeoutError("wheel tick echo")
            spin_once(node, executor=executor, timeout_sec=0.05)
        return feedback
    finally:
        if executor is not None:
            executor.shutdown()


def reduced_case(case, root, out):
    import rclpy
    from example_interfaces.srv import AddTwoInts

    out.mkdir()
    with (out / "wheel.log").open("x") as log:
        child = None
        try:
            if case != "client-only":
                wheel = root / "examples/wheel-controller/controller.py"
                child = subprocess.Popen([sys.executable, str(wheel), "--ros-args", "-r", "__ns:=/probe"],
                                         stdout=log, stderr=log)
            with rclpy.init():
                node = rclpy.create_node("zenoh_service_probe", namespace="/probe")
                try:
                    feedback = []
                    if case in TOPIC_CASES:
                        feedback = echo_tick(node, case)
                    else:
                        client = node.create_client(AddTwoInts, "add")
                        if child is not None and not client.wait_for_service(timeout_sec=30):
                            raise TimeoutError("wheel discovery")
                        if case == "one-request":
                            future = client.call_async(AddTwoInts.Request(a=19, b=23))
                            rclpy.spin_until_future_complete(node, future, timeout_sec=10)
                            if not future.done() or future.result().sum != 42:
                                raise RuntimeError("missing or wrong wheel reply")
                    (out / "before-teardown.json").write_text(json.dumps({
                        "case": case, "observed_feedback": feedback, "reply": 42 if case == "one-request" else None,
                        "monotonic_ns": time.monotonic_ns()}) + "\n")
                finally:
                    node.destroy_node()
        finally:
            if child is not None and child.poll() is None:
                child.send_signal(signal.SIGINT)
                try:
                    child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
                    raise
            if child is not None and child.returncode != 0:
                raise RuntimeError(f"wheel exit {child.returncode}")


def run_case(case, root, out):
    if case in ("client-only", "discovered", "one-request", *TOPIC_CASES):
        return reduced_case(case, root, out)
    if case == "context":
        import rclpy
        with rclpy.init():
            node = rclpy.create_node("zenoh_shutdown_control")
            node.destroy_node()
        return
    sys.path.insert(0, str(root / "verification"))
    from ros_userland import capture
    mode = "automatic" if case == "strict" else "stock"
    capture("callback", root, None, out, launch=mode, termination=signal.SIGINT, scope_prefix="dropin")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("out", type=Path)
    cases = ("context", "client-only", "discovered", "one-request", *TOPIC_CASES, "stock", "strict", "rollback")
    parser.add_argument("--case", choices=cases)
    args = parser.parse_args()
    if args.case:
        run_case(args.case, args.root, args.out)
        return 0
    args.out.mkdir()
    results = {}
    for attempt in range(1, 4):
        for case in cases:
            name = f"{attempt}-{case}"
            with (args.out / f"{name}.log").open("x") as log:
                command = [sys.executable, __file__, str(args.root), str(args.out / name), "--case", case]
                child = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT,
                                       env=dict(os.environ, RUST_LOG="error"))
            results[name] = child.returncode
            print(name, child.returncode, flush=True)
    (args.out / "exit-codes.json").write_text(json.dumps(results, indent=2) + "\n")
    return int(any(results.values()))


if __name__ == "__main__":
    raise SystemExit(main())
