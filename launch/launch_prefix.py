# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""ROS launch prefix. Replace this process once, preserving launch's child PID."""
import argparse
import os
from pathlib import Path
import re
import shutil
import stat
import sys

WRAPPER = Path(__file__).resolve().with_name("roskva.py")


def native_target(bundle, command=None, *, strict=False, timer_deadline_ms=None):
    # Use the core's own compatibility gate. Never execute a companion script.
    sys.path.insert(0, str(WRAPPER.parents[1] / "native"))
    try:
        from launch_profile import installed_path, select_launch
    finally:
        sys.path.pop(0)
    container = installed_path("rclcpp_components", "lib/rclcpp_components/component_container")
    stock = installed_path("rclcpp", "lib/librclcpp.so")
    if command:
        path = shutil.which(command[0])
        if not path or not container.samefile(path):
            raise ValueError("executable differs from the installed component container")
    args = command[1:] if command else []
    budget = None
    if timer_deadline_ms is not None:
        sys.path.insert(0, str(WRAPPER.parents[1]))
        try:
            from adapters.rclpy.launcher import deadline_ns
        finally:
            sys.path.pop(0)
        budget = deadline_ns(timer_deadline_ms)
    invocation, env = select_launch(bundle / "profile.json", container, stock,
                                    bundle / "lib/librclcpp.so", args, strict=strict,
                                    deadline_ns=budget)
    return [*invocation, *args], env


def python_target(command):
    """Recognize plain Python 3 invocations. Leave flags and other runtimes alone."""
    executable = shutil.which(command[0])
    if not executable:
        return None
    if re.fullmatch(r"python3(?:\.\d+)?", Path(executable).name):
        if len(command) > 2 and command[1] == "-m" and not command[2].startswith("-"):
            return executable, ["--module"], command[2:]
        if len(command) > 1 and not command[1].startswith("-") and Path(command[1]).is_file():
            return executable, [], command[1:]
        return None
    try:
        if not stat.S_ISREG(os.stat(executable).st_mode):
            return None
        with open(executable, "rb") as stream:
            line = stream.readline(256)
    except OSError:
        return None
    match = re.fullmatch(rb"#![ \t]*(/\S*/python3(?:\.\d+)?|/usr/bin/env python3)\n", line)
    if not match:
        return None
    interpreter = os.fsdecode(match[1])
    if interpreter == "/usr/bin/env python3":
        interpreter = shutil.which("python3")
    if interpreter:
        return interpreter, [], [executable, *command[1:]]
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--timer-deadline-ms")
    parser.add_argument("--companion", type=Path)
    parser.add_argument("--check-companion", type=Path)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if args.check_companion:
        try:
            native_target(args.check_companion, strict=args.strict, timer_deadline_ms=args.timer_deadline_ms)
        except (ImportError, OSError, KeyError, TypeError, ValueError, argparse.ArgumentTypeError) as exc:
            print(f"Native capture unavailable · {exc}", file=sys.stderr)
            return 78
        print("Native component container and companion match the recorded profile")
        return 0
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("missing ROS launch executable")
    if args.companion and Path(command[0]).name == "component_container":
        try:
            invocation, env = native_target(args.companion, command, strict=args.strict,
                                            timer_deadline_ms=args.timer_deadline_ms)
        except (ImportError, OSError, KeyError, TypeError, ValueError, argparse.ArgumentTypeError) as exc:
            print(f"Native capture unavailable · {exc}", file=sys.stderr)
            if args.strict:
                return 78
            os.execvp(command[0], command)
        os.execve(invocation[0], invocation, env)
    target = python_target(command)
    if target is None:
        os.execvp(command[0], command)
    interpreter, flags, argv = target
    if args.strict:
        flags.append("--strict")
    if args.timer_deadline_ms:
        flags.extend(["--timer-deadline-ms", args.timer_deadline_ms])
    os.execv(interpreter, [interpreter, str(WRAPPER), "run", *flags, "--", *argv])


if __name__ == "__main__":
    sys.exit(main())
