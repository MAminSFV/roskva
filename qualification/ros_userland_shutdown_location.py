# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Compare one SIGTERM at two installed executor source locations in stock and traced wheels."""
import argparse
import inspect
import json
import os
from pathlib import Path
import platform
import runpy
import signal
import sys
import time
from zipfile import ZipFile

from ros_userland import capture, exercise_callbacks, save, sha


SITES = {"loop": "while executor.context.ok():", "constructor": "wait_set = _rclpy.WaitSet("}
PAIRS = (("loop", "stock"), ("loop", "automatic"), ("constructor", "automatic"), ("constructor", "stock"))
CASES = tuple((fixture, site, mode) for fixture in ("reference", "shipped") for site, mode in PAIRS)
WHEEL = "examples/wheel-controller/controller.py"
REFERENCE = "qualification/ros_userland_shutdown_reference.py"


def entry_point(fixture, wheel):
    if fixture == "reference":
        return wheel.parents[2] / REFERENCE
    if fixture == "shipped":
        return wheel
    raise ValueError(f"unknown shutdown fixture {fixture}")


class Location:
    def __init__(self, fixture, name):
        self.fixture = fixture
        self.name = name

    def command_prefix(self, out):
        return [str(Path(__file__).resolve()), "--probe", self.fixture, self.name, str(out)]

    def wait_for_location(self, out, child):
        (out / "armed").touch(exist_ok=False)
        deadline = time.monotonic() + 15
        while not (out / "at-location.json").exists():
            if child.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError("wheel did not reach the requested executor location")
            time.sleep(0.005)


def probe(fixture, site, out, wheel, arguments):
    import rclpy
    from rclpy.executors import Executor

    entry = entry_point(fixture, wheel)
    function = rclpy.spin if site == "loop" else Executor._wait_for_ready_callbacks
    lines, first = inspect.getsourcelines(function)
    line, = [first + offset for offset, source in enumerate(lines) if source.strip() == SITES[site]]
    armed, used = out / "armed", False
    monitor = sys.monitoring
    tool = monitor.PROFILER_ID

    def pause(code, lineno):
        nonlocal used
        if used or lineno != line or not armed.exists():
            return
        used = True
        if not rclpy.ok():
            raise RuntimeError("shutdown had already started")
        save(out / "at-location.json", {"pid": os.getpid(), "function": code.co_qualname, "line": line,
             "statement": SITES[site], "entry_sha256": sha(entry), "module_sha256": sha(Path(code.co_filename)),
             "context_ok": True, "monotonic_ns": time.monotonic_ns()})
        deadline = time.monotonic() + 15
        while rclpy.ok():
            if time.monotonic() > deadline:
                raise RuntimeError("ROS context remained active after the rendezvous")
            time.sleep(0.005)
        save(out / "release.json", {"pid": os.getpid(), "context_ok": False, "monotonic_ns": time.monotonic_ns()})

    monitor.use_tool_id(tool, "ROS shutdown location referee")
    try:
        monitor.register_callback(tool, monitor.events.LINE, pause)
        monitor.set_local_events(tool, function.__code__, monitor.events.LINE)
        sys.argv = [str(entry), *arguments]
        sys.path[0] = str(wheel.parent)
        runpy.run_path(str(entry), run_name="__main__")
    finally:
        monitor.set_local_events(tool, function.__code__, 0)
        monitor.free_tool_id(tool)


def campaign(archive, out):
    out.mkdir(parents=True, exist_ok=False)
    product = out / "product"
    with ZipFile(archive) as release:
        release.extractall(product)
        manifest = json.loads(release.read("manifest.json"))
    if manifest["arch"] not in ("x86_64", "aarch64") or manifest["arch"] != platform.machine():
        raise RuntimeError("expected a native AMD64 or ARM64 Lyrical trial")
    if not all(sha(product / name) == digest for name, digest in manifest["sha256"].items()):
        raise ValueError("installed bytes differ from the release manifest")
    (product / "roskva-agent").chmod(0o755)
    save(out / "plan.json", {"case_order": CASES, "sites": SITES, "archive_sha256": sha(archive),
         "driver_sha256": sha(Path(__file__)), "wheel_harness_sha256": sha(Path(__file__).with_name("ros_userland.py")),
         "wheel_sha256": manifest["sha256"][WHEEL], "reference_sha256": manifest["sha256"][REFERENCE],
         "prediction": {"reference": {"loop": "clean", "constructor": "invalid_context_waitset"},
                        "shipped": {"loop": "clean", "constructor": "clean"}},
         "protocol": "One signal after reply 42 and echo 71. The referee waits at exactly one source line until rclpy.ok() is false. All eight outcomes retained."})
    results = {}
    for index, (fixture, site, mode) in enumerate(CASES):
        case = out / f"{fixture}-{site}-{mode}"
        os.environ["ROS_DOMAIN_ID"] = str(170 + index)
        settings = dict(launch=mode, termination=signal.SIGTERM, shutdown_probe=Location(fixture, site))
        try:
            if mode == "stock":
                case.mkdir()
                exercise_callbacks(product, None, dict(os.environ), case, **settings)
            else:
                capture("callback", product, None, case, **settings)
            stop = json.loads((case / "shutdown.json").read_bytes())
            ready = json.loads((case / "at-location.json").read_bytes())
            resumed = json.loads((case / "release.json").read_bytes())
            witness = json.loads((case / "wheel-witness.json").read_bytes())
            log = (case / "wheel.log").read_text()
            outcome = "other"
            if stop["exit_code"] == 0:
                outcome = "clean"
            elif (stop["exit_code"] == 1 and "wait_set = _rclpy.WaitSet(" in log
                  and "RCLError: failed to initialize wait set" in log):
                outcome = "invalid_context_waitset"
            controlled = (ready["pid"] == resumed["pid"] == witness["wheel_pid"] and witness["reply"] == 42
                          and 71 in witness["observed_feedback"] and ready["context_ok"] and not resumed["context_ok"]
                          and stop["sent_to_running_process"] and not stop["forced"] and stop["signal"] == "SIGTERM")
            result = {"controlled": controlled, "outcome": outcome, "shutdown": stop}
        except Exception as exc:
            result = {"controlled": False, "error": f"{type(exc).__name__}: {exc}"}
        results[case.name] = result
        save(case / "verdict.json", result)
        print(case.name, result, flush=True)
    save(out / "matrix.json", results)
    return int(any(not row["controlled"] for row in results.values()))


if __name__ == "__main__":
    if sys.argv[1:2] == ["--probe"]:
        _, _, fixture, site, where, target, *rest = sys.argv
        probe(fixture, site, Path(where), Path(target), rest)
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--archive", type=Path, required=True)
        parser.add_argument("--out", type=Path, required=True)
        args = parser.parse_args()
        sys.exit(campaign(args.archive.resolve(strict=True), args.out.resolve()))
