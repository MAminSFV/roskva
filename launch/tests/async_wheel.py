# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Stock Lyrical subscriptions sharing a reentrant group and three distinct rclpy futures."""
import json
import os
from pathlib import Path
import sys
import threading
import time

import rclpy
from rclpy.callback_groups import ReentrantCallbackGroup
from rclpy.executors import MultiThreadedExecutor, SingleThreadedExecutor
from rclpy.task import Future, Task
from std_msgs.msg import UInt8

TOPIC = "/wheel/async_tick"
STEPS = (1, 2, 3)


def suspended_handler(gate, executor, subscription):
    # The standard executor does not expose the handler Task returned for a ROS
    # subscription. Read the installed runtime's waiting list without mutation.
    # A registered waiter proves the coroutine has yielded, unlike an entry flag.
    with gate._lock:
        tasks = [item for item in gate._callbacks if isinstance(item, Task)]
    if not tasks:
        return None
    if len(tasks) != 1:
        raise RuntimeError("the independent gate has multiple waiting handler tasks")
    task = tasks[0]
    with executor._tasks_lock:
        if executor._pending_tasks[task].source_entity is not subscription:
            raise RuntimeError("the waiting task belongs to a different ROS entity")
    return None if task.executing() else task


def run(mode, witness):
    rows = []
    phases_lock = threading.Lock()

    def mark(event, step=0, **data):
        with phases_lock:
            before = time.monotonic_ns()
            unix = time.time_ns()
            after = time.monotonic_ns()
            rows.append(dict(event=event, step=step, steady_lo=before, unix=unix, steady_hi=after,
                             thread=threading.get_ident(), thread_cpu=time.thread_time_ns(), **data))

    def spin_until(probe, label, deadline):
        while time.monotonic() < deadline:
            ready = probe()
            if ready:
                return ready
            executor.spin_once(timeout_sec=0.005)
        raise TimeoutError(label)

    try:
        with rclpy.init(args=[]):
            node = rclpy.create_node("async_wheel", namespace="/qualification", enable_rosout=False,
                                     start_parameter_services=False)
            executor = SingleThreadedExecutor() if mode == "single" else MultiThreadedExecutor(num_threads=2)
            executor.add_node(node)
            gates = {step: Future(executor=executor) for step in STEPS}
            tasks = {}
            try:
                async def tick(message):
                    step = message.data
                    mark("entry", step, argument=type(message).__name__)
                    try:
                        # Mark runnable segments independently from the wait. CPU
                        # and elapsed time are separate observations in the witness.
                        checksum = sum(i * step for i in range(2048))
                        mark("await", step, checksum=checksum)
                        value = await gates[step]
                        mark("resumed", step, value=value, awaited_future_cancelled=gates[step].cancelled())
                        mark("return", step, checksum=sum(i * step for i in range(2048)))
                    except GeneratorExit as exc:
                        mark("unwind", step, exception=type(exc).__name__)
                        raise
                    finally:
                        mark("exit", step)

                sub = node.create_subscription(UInt8, TOPIC, tick, 10, callback_group=ReentrantCallbackGroup())
                pub = node.create_publisher(UInt8, TOPIC, 10)
                deadline = time.monotonic() + 12
                spin_until(lambda: pub.get_subscription_count() == 1 and sub.get_publisher_count() == 1,
                           "one matched subscription and publisher", deadline)
                mark("ready", pid=os.getpid(), executor=type(executor).__name__)
                for step in STEPS:
                    pub.publish(UInt8(data=step))
                    tasks[step] = spin_until(lambda: suspended_handler(gates[step], executor, sub),
                                             f"waiter registration for delivery {step}", deadline)
                    mark("suspended", step, task_executing=tasks[step].executing())
                # All three real handlers are now suspended on different futures.
                time.sleep(0.035)
                mark("cancel_future", 2)
                gates[2].cancel()
                spin_until(tasks[2].done, "cancelled future resumed its callable", deadline)
                mark("cancel_task", 3)
                tasks[3].cancel()
                mark("task_cancel_received", 3, cancelled=tasks[3].cancelled(),
                     awaited_future_cancelled=gates[3].cancelled(), awaited_future_done=gates[3].done())
                # A subsequent result on its original future must not reenter the
                # cancelled subscription handler.
                gates[3].set_result("late wheel tick")
                mark("set_result", 1)
                gates[1].set_result("wheel tick complete")
                spin_until(tasks[1].done, "successful future resumed its callable", deadline)
                for step in STEPS:
                    mark("terminal", step, task_done=tasks[step].done(), task_cancelled=tasks[step].cancelled(),
                         task_exception=repr(tasks[step].exception()), task_result=tasks[step].result(),
                         future_done=gates[step].done(), future_cancelled=gates[step].cancelled(),
                         future_result=gates[step].result())
            finally:
                executor.shutdown(timeout_sec=1.0)
                node.destroy_node()
    finally:
        witness.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


if __name__ == "__main__":
    run(sys.argv[1], Path(sys.argv[2]))
