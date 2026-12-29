# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Measure callable execution at Lyrical's three supported rclpy dispatch sites."""
import asyncio
import functools
import inspect
import itertools
import os
import sys
import time
import threading
import types
import weakref
import uuid


SITES = {
    "_take_timer": ("timer", "tmr", None),
    "_take_service": ("service", "srv", "service_name"),
    "_take_subscription": ("subscription", "sub", "topic_name"),
}


def supported_sites(executors):
    """Accept only the recognized Lyrical call shape after runtime fingerprint checks."""
    sites = {}
    for method, (kind, variable, name_attr) in SITES.items():
        take = getattr(executors.Executor, method)
        found = False
        for code in take.__code__.co_consts:
            if (isinstance(code, types.CodeType) and code.co_name == "_execute"
                    and "await_or_execute" in code.co_names and variable in code.co_freevars):
                sites[code] = (kind, variable, name_attr)
                found = True
        if not found:
            raise ValueError(f"unrecognized rclpy executor callback site {method}")
    return sites


class _TimerTake:
    """One Lyrical _take_timer closure owns one schedule, even for overlapping calls.

    Forward the original handle context and take exactly once. The executor drops
    TimerInfo for zero-argument callbacks, so retain the two integers here.
    """
    def __init__(self, timer):
        self.timer = timer
        self.schedule = None

    @property
    def callback(self):
        return self.timer.callback

    @property
    def clock(self):
        return self.timer.clock

    @property
    def handle(self):
        return self

    def __enter__(self):
        self.context = self.timer.handle
        return self.context.__enter__()

    def __exit__(self, *args):
        return self.context.__exit__(*args)

    def call_timer_with_info(self):
        info = self.timer.handle.call_timer_with_info()
        self.schedule = info["expected_call_time"], info["actual_call_time"]
        return info

    def steady_release(self):
        try:
            if self.schedule and self.clock.clock_type.name == "STEADY_TIME":
                expected, taken = self.schedule
                # Only subtract ROS timestamps from Python monotonic readings
                # when the two clocks demonstrably share the same epoch.
                before = time.monotonic_ns()
                now = self.clock.now().nanoseconds
                if 0 < expected <= taken <= now and before <= now <= time.monotonic_ns():
                    return expected
        except Exception:
            pass  # An unavailable clock must never prevent the callback.
        return None


def install(executors, sender, *, deadline_ns=None):
    """Scope instrumentation to rclpy's standard callable dispatcher in this interpreter."""
    original = executors.await_or_execute
    take_timer = executors.Executor._take_timer
    sites = supported_sites(executors)
    process = f"{os.getpid()}-{uuid.uuid4().hex}"
    invocation_ids = itertools.count(1)
    entity_ids = weakref.WeakKeyDictionary()
    entity_generations = itertools.count(1)
    entity_lock = threading.Lock()

    @functools.wraps(take_timer)
    def scheduled(executor, tmr):
        return take_timer(executor, _TimerTake(tmr))

    @functools.wraps(original)
    async def measured(callback, *args):
        # Resolve the registered entity at the known executor site. Keep application
        # arguments and message contents out of diagnostics. Release the frame before await.
        try:
            caller = sys._getframe(1)
        except (AttributeError, RuntimeError):
            return await original(callback, *args)
        try:
            site = sites.get(caller.f_code)
            entity = caller.f_locals.get(site[1]) if site else None
        finally:
            del caller
        if entity is None:
            return await original(callback, *args)
        kind, _, name_attr = site
        take = entity if isinstance(entity, _TimerTake) else None
        if take is not None:
            entity = take.timer
        try:
            # For timers the executor supplies no ROS name. Scope its opaque identity
            # to the emitting process; identical names need no fabricated graph identity.
            name = str(getattr(entity, name_attr))[:512] if name_attr else "timer"
            with entity_lock:
                generation = entity_ids.get(entity)
                if generation is None and len(entity_ids) < 4096:
                    generation = next(entity_generations)
                    entity_ids[entity] = generation
            identity = f"{name}#{generation}" if generation is not None else "unresolved"
        except Exception:
            identity = "unresolved"
        invocation = str(next(invocation_ids))
        coroutine = inspect.iscoroutinefunction(callback)
        release = take.steady_release() if take is not None else None
        wall = time.time_ns()
        start = time.monotonic_ns()
        outcome = "ok"
        try:
            if coroutine:
                return await callback(*args)
            return callback(*args)
        except (asyncio.CancelledError, GeneratorExit):
            outcome = "cancelled"
            raise
        except BaseException:
            outcome = "error"
            raise
        finally:
            elapsed = time.monotonic_ns() - start
            try:
                # Drop the timeline anchor if realtime stepped during this invocation.
                if abs(time.time_ns() - wall - elapsed) > 5_000_000:
                    wall = None
                record = {"type": "callback", "kind": kind, "boundary": "invoke",
                          "entity": identity, "runtime": "rclpy", "invocation": invocation,
                          "process": process, "start_unix_ns": wall, "duration_ns": elapsed,
                          "outcome": outcome}
                if release is not None:
                    # Use the same boundary for delay and duration, even if
                    # descheduled between reading the timer and invoking it.
                    record["timer"] = {"start_delay_ns": start - release, "deadline_ns": deadline_ns}
                sender.emit(record)
            except Exception:
                # Telemetry failures cannot replace the callback result or its exception.
                pass

    executors.Executor._take_timer = scheduled
    executors.await_or_execute = measured
    return process
