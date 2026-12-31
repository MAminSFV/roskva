# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Own child lifetimes, authenticate agent readiness and recover failed telemetry."""
from contextlib import ExitStack
import json
import os
import secrets
import signal
import subprocess
import sys
import tempfile
import time

from .environment import AGENT, LOCAL_COLLECTOR, ROOT


def stop(child):
    if child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=7)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()


def stop_launch(child):
    # A SIGTERM to ros2 launch alone can orphan its nodes. Mirror terminal
    # Ctrl+C in the session we own, then bound cleanup for unresponsive nodes.
    for sig, timeout in ((signal.SIGINT, 12), (signal.SIGTERM, 2), (signal.SIGKILL, 1)):
        try:
            os.killpg(child.pid, sig)
        except ProcessLookupError:
            break
        until = time.monotonic() + timeout
        while time.monotonic() < until:
            child.poll()
            try:
                os.killpg(child.pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.1)
    child.wait()


def start(stack, command, env, **kwargs):
    child = subprocess.Popen(command, env=env, **kwargs)
    stack.callback(stop, child)
    return child


def start_observer(stack, arguments, env, profile):
    command = [sys.executable, "-m", "observer"]
    if profile is None:
        return start(stack, [*command, *arguments], env, cwd=ROOT)
    # Use a fresh descriptor per spawn. Never reopen the operator's file or
    # put the profile in the process arguments or environment.
    with tempfile.TemporaryFile() as snapshot:
        snapshot.write(profile)
        snapshot.seek(0)
        return start(stack, [*command, "--profile-stdin", *arguments], env, cwd=ROOT, stdin=snapshot)


def start_agent(stack, env, ros, local, *, profiled=False):
    # Another process may already be listening with the same producer token.
    # Only this new server receives the challenge. The status client never does.
    session = secrets.token_hex(16)
    agent = start(stack, [AGENT, "serve"], {**env, "ROSKVA_SESSION_ID": session})
    ready_by = time.monotonic() + 6
    while time.monotonic() < ready_by:
        if agent.poll() is not None:
            raise RuntimeError("agent failed to start, check its configuration and local port")
        status = subprocess.run([AGENT, "status"], env=ros, capture_output=True,
                                timeout=max(0.01, ready_by - time.monotonic()))
        if status.returncode == 0 and agent.poll() is None:
            try:
                snapshot = json.loads(status.stdout)
                if (snapshot["session_id"] != session
                        or snapshot["resource"]["ros2.scope"] != env["ROSKVA_SCOPE"]):
                    raise RuntimeError("local agent session or scope mismatch")
                if profiled and (type(snapshot.get("profile_protocol")) is not int
                                 or snapshot["profile_protocol"] != 1):
                    raise RuntimeError("incompatible agent for profile telemetry. Install a matching Roskva package.")
                if local and snapshot["export_origins"] != {
                        signal: LOCAL_COLLECTOR for signal in ("logs", "metrics", "traces")}:
                    raise RuntimeError("local agent export origins mismatch")
            except (ValueError, KeyError, TypeError) as exc:
                raise RuntimeError("cannot verify local agent session") from exc
            return agent
        time.sleep(0.1)
    raise RuntimeError("agent did not become ready")


class TelemetryChild:
    """Keep just the current process registered for cleanup across restarts."""
    def __init__(self, stack, name, spawn):
        self.resources = stack.enter_context(ExitStack())
        self.name = name
        self.spawn = spawn
        self.child = spawn(self.resources)
        self.started = time.monotonic()
        self.retry_at = 0
        self.backoff = 0.5

    def maintain(self):
        now = time.monotonic()
        if self.child is not None:
            if self.child.poll() is None:
                return True
            print(f"roskva: {self.name} telemetry stopped, ROS launch continues. "
                  "Collection gap of unknown size.", file=sys.stderr)
            self.resources.close()
            self.child = None
            if now - self.started >= 10:
                self.backoff = 0.5
            self.retry_at = now + self.backoff
        if now < self.retry_at:
            return False
        self.backoff = min(5, self.backoff * 2)
        try:
            self.child = self.spawn(self.resources)
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            self.resources.close()
            self.retry_at = time.monotonic() + self.backoff
            print(f"roskva: {self.name} restart failed ({exc}), retrying", file=sys.stderr)
            return False
        self.started = time.monotonic()
        print(f"roskva: restarted {self.name}", file=sys.stderr)
        return True


def run_workload(stack, command, env, telemetry=()):
    workload = subprocess.Popen(command, env=env, start_new_session=True)
    stack.callback(stop_launch, workload)
    while telemetry and workload.poll() is None:
        for child in telemetry:
            # Leave a live observer connected to the original session credentials.
            # Only spawn a new one after the replacement agent proves its identity.
            if not child.maintain():
                break
        time.sleep(0.25)
    return workload.wait()
