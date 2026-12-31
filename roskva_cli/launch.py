# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Coordinate managed observation, launch prefixing and the Nav2 pilot."""
import argparse
from contextlib import ExitStack
import os
from pathlib import Path
import secrets
import shlex
import subprocess
import sys
import time
from urllib.parse import urlencode

from . import supervision
from .diagnostics import doctor
from .environment import DASHBOARD, LAUNCH, NAV, ROOT, local_env, producer_env


def supervise(arguments, pilot=None, launch_command=None, fallback=None, local=False, profile=None):
    env = os.environ.copy()
    env.setdefault("ROSKVA_TOKEN", secrets.token_hex(32))
    env.setdefault("ROSKVA_SCOPE", "local")
    if pilot:
        env.update(ROS_DOMAIN_ID=str(pilot.domain), ROS_AUTOMATIC_DISCOVERY_RANGE="LOCALHOST",
                   ROSKVA_SCOPE="nav2-" + secrets.token_hex(4), ROSKVA_SAMPLE_RATE="1")
        env.pop("ROSKVA_ROBOT", None)
    ros = producer_env(env)
    if local:
        env = local_env(env)
    with ExitStack() as stack:
        try:
            if len(os.fsencode(env["ROSKVA_SCOPE"])) > 256:
                raise RuntimeError("ROSKVA_SCOPE must fit in 256 UTF-8 bytes for managed observation")
            agent = supervision.TelemetryChild(
                stack, "agent", lambda resources: supervision.start_agent(
                    resources, env, ros, local, profiled=profile is not None))
            print(f"Observation scope {env['ROSKVA_SCOPE']}", flush=True)
            observer = supervision.TelemetryChild(
                stack, "observer", lambda resources: supervision.start_observer(resources, arguments, ros, profile))
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            if fallback is None:
                raise
            stack.close()
            print(f"roskva: {exc}. Starting ROS launch without telemetry.", file=sys.stderr)
            plain = producer_env(os.environ)
            plain.pop("ROSKVA_TOKEN", None)
            return supervision.run_workload(stack, fallback, plain)
        if local:
            print(DASHBOARD + "?" + urlencode({"var-scope": env["ROSKVA_SCOPE"]}), flush=True)
        # Never catch workload errors as setup failures. A launch may have side effects.
        if launch_command:
            return supervision.run_workload(stack, launch_command, ros, (agent, observer))
        agent, observer = agent.child, observer.child
        if pilot:
            sys.path.insert(0, str(NAV))
            from pilot_check import run
            run(lambda command, **kw: supervision.start(stack, command, ros, **kw),
                LAUNCH, env["ROSKVA_SCOPE"], pilot.grafana)
            if agent.poll() is not None or observer.poll() is not None:
                raise RuntimeError("agent or observer stopped during pilot")
            # Finish observation before teardown removes the /plan publisher.
            supervision.stop(observer)
            return 0
        while observer.poll() is None and agent.poll() is None:
            time.sleep(0.25)
        return observer.returncode if observer.returncode is not None else 1


def run_launch(options, command):
    # Use the launcher's own prefix support so ROS retains its remaps, launch
    # substitutions, process supervision and any node-specific prefixes.
    sys.path.insert(0, str(ROOT))
    try:
        from adapters.rclpy.launcher import deadline_ns
        from observer.core import selections
    finally:
        sys.path.pop(0)
    parser = argparse.ArgumentParser(prog="roskva run [options] -- ros2 launch")
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--timer-deadline-ms")
    parser.add_argument("--companion", type=Path)
    parser.add_argument("--topic", action="append", default=[])
    parser.add_argument("--no-logs", action="store_true", help="skip the observer's /rosout subscription")
    parser.add_argument("--local", action="store_true", help="send to the local dashboard stack")
    opts = parser.parse_args(options)
    try:
        selections(opts.topic, "msg")
    except ValueError as exc:
        parser.error(str(exc))
    if any(arg.split("=")[0] in ("--launch-prefix", "--launch-prefix-filter",
                                 "launch-prefix:", "launch-prefix-filter:") for arg in command):
        parser.error("the launch prefix is reserved for callback capture")
    prefix = [sys.executable, str(LAUNCH.with_name("launch_prefix.py"))]
    if opts.timer_deadline_ms is not None:
        try:
            deadline_ns(opts.timer_deadline_ms)
        except argparse.ArgumentTypeError as exc:
            parser.error(str(exc))
        prefix.extend(["--timer-deadline-ms", opts.timer_deadline_ms])
    if opts.strict:
        prefix.append("--strict")
    if opts.companion:
        prefix.extend(["--companion", str(opts.companion.resolve())])
    # Default launch probes the actual agent during setup, where fallback is safe.
    if doctor(strict=opts.strict, launch=True, companion=opts.companion, check_agent=opts.strict,
              timer_deadline_ms=opts.timer_deadline_ms):
        return 78
    observer = [item for topic in opts.topic for item in ("--topic", topic)]
    if opts.no_logs:
        observer.append("--no-logs")
    return supervise(observer, local=opts.local, fallback=None if opts.strict else ["ros2", "launch", *command],
                     launch_command=[
                         "ros2", "launch", "--launch-prefix", shlex.join([*prefix, "--"]), *command])
