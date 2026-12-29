# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Check ROS, agent, profile and companion compatibility."""
import json
import os
import secrets
import subprocess
import sys

from .environment import AGENT, LAUNCH, ROOT, producer_env


def fingerprint(actual, paths):
    closest = None
    for path in sorted(paths):
        expected = json.loads(path.read_bytes())
        if actual == expected:
            return path.name, []
        differences = sorted(key for key in set(actual) | set(expected)
                             if key not in actual or key not in expected or actual[key] != expected[key])
        if closest is None or len(differences) < len(closest[1]):
            closest = path.name, differences
    return closest or (None, ["no packaged profiles"])


def doctor(nav2=False, strict=False, launch=False, companion=None, check_agent=True,
           timer_deadline_ms=None):
    ok = True
    if check_agent:
        try:
            version = subprocess.check_output([AGENT, "--version"], text=True, timeout=5).strip()
            print(f"Agent {version} · {AGENT}")
        except (OSError, subprocess.SubprocessError):
            print("Agent unavailable. Install the matching Linux package or run cargo build --release --locked.")
            ok = False
    domain = os.getenv("ROS_DOMAIN_ID", "0")
    if not domain.isascii() or not domain.isdecimal() or len(domain) > 3 or int(domain) > 232:
        print("Invalid ROS_DOMAIN_ID. Select an unused domain in 0..232.")
        ok = False
    try:
        if os.getenv("ROS_DISTRO") != "lyrical":
            raise ValueError()
        # Some failed middleware loads call exit() in librcl.
        probe = ("from rclpy.utilities import get_rmw_implementation_identifier as rmw; "
                 "from rcl_interfaces.msg import Log; print(rmw())")
        rmw = subprocess.check_output([sys.executable, "-c", probe], env=producer_env(os.environ),
                                      stderr=subprocess.PIPE, text=True, timeout=10).strip()
        print(f"ROS lyrical · {rmw} · domain {domain} · Python {sys.version.split()[0]} ({sys.executable})")
    except (OSError, subprocess.SubprocessError, ValueError):
        print("ROS unavailable. Source /opt/ros/lyrical/setup.bash and check Python and RMW_IMPLEMENTATION.")
        return 1
    try:
        profile = subprocess.run([sys.executable, LAUNCH, "profile"], env=producer_env(os.environ),
                                 capture_output=True, text=True, timeout=10, check=True)
        actual = json.loads(profile.stdout)
        name, changes = fingerprint(actual, (ROOT / "launch/profiles").glob("*.json"))
        print(f"rclpy {actual['rclpy']} · {'closest' if changes else 'matched'} profile {name}")
        if changes:
            print("Different fields · " + ", ".join(changes))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        changes = ["unknown"]
        print("Cannot verify the executor or read its profiles. Check the installed ROS and agent builds.")
    if changes:
        print("Observation only. Use an exact supported Python, rclpy and middleware build for callback tracing.")
        if strict or nav2:
            ok = False
    if launch:
        try:
            result = subprocess.run(["ros2", "launch", "--help"], capture_output=True,
                                    env=producer_env(os.environ), timeout=10, check=True)
            if b"--launch-prefix " not in result.stdout:
                raise ValueError()
            print("ROS launch prefix available")
        except (OSError, ValueError, subprocess.SubprocessError):
            print("Install ros-lyrical-ros2launch and source the Lyrical environment.")
            ok = False
    if companion:
        env = producer_env(os.environ)
        env.setdefault("ROSKVA_TOKEN", secrets.token_hex(32))
        command = [sys.executable, LAUNCH.with_name("launch_prefix.py"), "--check-companion", companion]
        if strict:
            command.append("--strict")
        if timer_deadline_ms is not None:
            command.extend(["--timer-deadline-ms", timer_deadline_ms])
        result = subprocess.run(command, env=env, timeout=15)
        if result.returncode:
            print("Use the matching unpacked Linux companion or omit --companion for graph observation.")
            ok = False
    if nav2:
        try:
            from ament_index_python.packages import get_package_prefix
        except ImportError:
            print("Install ros-lyrical-ament-index-python to check the Nav2 dependencies.")
            return 1
        for name in ("nav2_planner", "nav2_navfn_planner", "nav2_lifecycle_manager", "tf2_ros", "nav2_msgs"):
            try:
                get_package_prefix(name)
            except LookupError:
                print("Missing Nav2 dependency. Install ros-lyrical-" + name.replace("_", "-"))
                ok = False
    if ok and not (nav2 or launch):
        print("Next, run roskva preview to check discovery without exporting data.", flush=True)
    return 0 if ok else 1
