# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Exercise upstream executor methods with fake ROS handles. Supply a Lyrical executors.py path."""
import ast
import asyncio
from functools import partial
import inspect
from pathlib import Path
import sys
import types
import unittest.mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from rclpy_provider import install


class Box:
    def __init__(self, **fields):
        self.__dict__.update(fields)


class Handle(Box):
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False


class TimerInfo(Box):
    pass


def load_executor(source):
    root = ast.parse(source)
    executor = next(n for n in root.body if isinstance(n, ast.ClassDef) and n.name == "Executor")
    dispatcher = next(n for n in root.body if isinstance(n, ast.AsyncFunctionDef) and
                      n.name == "await_or_execute" and not n.decorator_list)
    methods = {"_take_timer", "_take_subscription", "_take_service"}
    executor.body = [n for n in executor.body if isinstance(n, ast.FunctionDef) and n.name in methods]
    executor.bases = []
    executor.keywords = []
    root.body = [*ast.parse("from __future__ import annotations").body, dispatcher, executor]
    module = types.ModuleType("rclpy_dispatch_fixture")
    module.InvalidHandle = type("InvalidHandle", (Exception,), {})
    module.TimerCancelledError = type("TimerCancelledError", (Exception,), {})
    module.inspect = inspect
    module.partial = partial
    module.TimerInfo = TimerInfo
    module.Subscription = Box(CallbackType=Box(MessageOnly=object()))
    exec(compile(root, "executors.py", "exec"), module.__dict__)
    return module


async def check(source):
    ros = load_executor(source)
    sender = unittest.mock.Mock()
    install(ros, sender, deadline_ns=15)
    exe = ros.Executor()
    args = []

    def timer_callback(info: TimerInfo):
        args.append(info.expected_call_time)

    tmr = Box(handle=Handle(call_timer_with_info=lambda: {"expected_call_time": 9,
                                                                   "actual_call_time": 10}),
              clock=Box(clock_type=Box(name="STEADY_TIME"), now=lambda: Box(nanoseconds=20)),
              callback=timer_callback)
    with unittest.mock.patch("rclpy_provider.time") as clock:
        clock.monotonic_ns.return_value = 20
        clock.time_ns.return_value = 1000
        await exe._take_timer(tmr)()
        tmr.callback = lambda: args.append("fired")
        await exe._take_timer(tmr)()

    async def received(data, info):
        await asyncio.sleep(0)
        args.append((data, info))

    sub = Box(handle=Handle(take_message=lambda *a: ("body", 4)), msg_type=object,
              raw=False, _callback_type=object(), callback=received, topic_name="/ticks")
    await exe._take_subscription(sub)()
    srv = Box(handle=Handle(service_take_request=lambda _type: (9, "hdr")),
              srv_type=Box(Request=object, Response=object), callback=lambda n, response: n * 2,
              send_response=lambda result, hdr: args.append((result, hdr)), service_name="/add")
    await exe._take_service(srv)()
    srv.handle = Handle(service_take_request=lambda _type: (0, None))
    await exe._take_service(srv)()

    if args != [9, "fired", ("body", 4), (18, "hdr")]:
        raise AssertionError(args)
    events = [call.args[0] for call in sender.emit.call_args_list]
    if [e["kind"] for e in events] != ["timer", "timer", "subscription", "service"]:
        raise AssertionError(events)
    if [e.get("timer") for e in events] != [{"start_delay_ns": 11, "deadline_ns": 15}] * 2 + [None, None]:
        raise AssertionError(events)
    print("Passed both timer forms, async subscription, service, and skipped service response")


if __name__ == "__main__":
    asyncio.run(check(Path(sys.argv[1]).read_text()))
