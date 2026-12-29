# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Read-only load witnesses for processes created by the native qualification fixture."""
import os
from pathlib import Path
import subprocess
import sys
import time


def workload_pid(stack, wrapper, executable, bundled):
    if os.name != "nt" or not bundled:
        return wrapper.pid
    import psutil

    # Windows runs the workload as a child. Match both the parent process and executable file.
    parent = psutil.Process(wrapper.pid)

    def matching_children():
        matches = []
        # A virtual-environment Python redirector may start a second interpreter.
        for child in parent.children(recursive=True):
            try:
                if Path(child.exe()).samefile(executable):
                    matches.append(child)
            except psutil.NoSuchProcess:
                continue
        return matches

    def stop_child():
        try:
            children = matching_children()
        except psutil.NoSuchProcess:
            return
        for child in children:
            try:
                child.terminate()
                child.wait(timeout=5)
            except psutil.NoSuchProcess:
                pass
    stack.callback(stop_child)
    deadline = time.monotonic() + 10
    while wrapper.poll() is None and time.monotonic() < deadline:
        children = matching_children()
        if len(children) == 1:
            return children[0].pid
        if len(children) > 1:
            raise RuntimeError("more than one stock workload started")
        time.sleep(0.05)
    raise RuntimeError("could not verify the stock workload child of the launcher")


def dispatch_source(spans, workload_pid):
    """Bind the wheel's normal dispatch records to its independently observed OS process."""
    if not spans or type(workload_pid) is not int or workload_pid <= 0:
        raise ValueError("missing wheel dispatch records or workload PID")
    processes = {s.get("ros2.process.instance", "") for s in spans}
    if len(processes) != 1:
        raise ValueError("wheel dispatch records mix process instances")
    process = processes.pop()
    pid, _, instance = process.partition("-")
    if pid != str(workload_pid) or not instance:
        raise ValueError("dispatch source differs from the launched wheel PID")
    invocations = set()
    for span in spans:
        if (span.get("name"), span.get("ros2.boundary"), span.get("ros2.runtime"), span.get("ros2.outcome")) != (
                "ros2.executor.dispatch", "ros2.executor.dispatch", "rclcpp", "unknown"):
            raise ValueError("unexpected dispatch boundary, runtime or outcome for the normal wheel")
        invocation = int(span["ros2.invocation"])
        if invocation < 1 or invocation in invocations:
            raise ValueError("duplicate or invalid process-wide dispatch invocation")
        invocations.add(invocation)
    return {"workload_pid": workload_pid, "process_instance": process, "matched_dispatches": len(spans)}


def mapped_files(pid):
    if sys.platform == "linux":
        lines = Path(f"/proc/{pid}/maps").read_text().splitlines()
        return {Path(parts[5]) for line in lines
                if len(parts := line.split(None, 5)) == 6 and parts[5].startswith("/")}
    if sys.platform == "darwin":
        # txt descriptors cover the executable and mapped executable libraries.
        raw = subprocess.check_output(["/usr/sbin/lsof", "-nP", "-a", "-p", str(pid), "-d", "txt", "-Fn0"])
        return {Path(os.fsdecode(field[1:])) for field in raw.split(b"\0") if field.startswith(b"n/")}
    if os.name == "nt":
        import psutil
        return {Path(mapping.path) for mapping in psutil.Process(pid).memory_maps()}
    raise RuntimeError("no native module witness for this operating system")
