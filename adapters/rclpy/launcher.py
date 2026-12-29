# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Profile and run an existing Python ROS 2 entry point with scoped callback capture."""
import argparse
import ctypes
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import re
import runpy
import sys
import subprocess
from xml.etree.ElementTree import ParseError

from adapters.shared.roskva_wire import Sender
from .provider import install, supported_sites

ROOT = Path(__file__).resolve().parents[2]
WRAPPER = ROOT / "launch/roskva.py"


def deadline_ns(value):
    if not re.fullmatch(r"[0-9]{1,13}(?:\.[0-9]{1,6})?", value):
        raise argparse.ArgumentTypeError("expected positive milliseconds with up to six decimal places")
    whole, _, fraction = value.partition(".")
    ns = int(whole) * 1_000_000 + int(fraction.ljust(6, "0"))
    if not 0 < ns < 2**63:
        raise argparse.ArgumentTypeError("deadline outside positive nanosecond range")
    return ns


def file_digest(path):
    with open(path, "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def identify():
    if os.environ.get("ROS_DISTRO") != "lyrical":
        raise ValueError("activate ROS 2 Lyrical using the matching Python interpreter")
    import rclpy.executors as executors
    from rclpy.impl.implementation_singleton import rclpy_implementation
    from rclpy.utilities import get_rmw_implementation_identifier

    supported_sites(executors)
    return {"schema": 1, "provider": "rclpy-standard", "distro": "lyrical",
            "os": platform.system(), "cpu": platform.machine(),
            "rmw": get_rmw_implementation_identifier(),
            "interpreter": sys.implementation.cache_tag,
            "python": platform.python_version(), "rclpy": importlib.metadata.version("rclpy"),
            "executors_sha256": file_digest(executors.__file__),
            "extension_sha256": file_digest(rclpy_implementation.__file__)}


def run_target(args):
    # This is the only workload start site. Let exceptions and SystemExit propagate.
    sys.argv = [args.target, *args.arguments]
    if args.module:
        sys.path[0] = os.getcwd()
        runpy.run_module(args.target, run_name="__main__", alter_sys=True)
    else:
        target = Path(args.target).resolve()
        sys.path[0] = str(target.parent)
        runpy.run_path(str(target), run_name="__main__")


def main(argv=None, *, wrapper=WRAPPER):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("profile", help="print an exact local compatibility fingerprint")
    run = commands.add_parser("run", help="start one existing Python node",
                              epilog="For managed ROS launch use roskva run [--strict] [--topic /NAME] "
                                     "[--companion DIR] [--timer-deadline-ms MS] -- ros2 launch PACKAGE FILE [ARGS...]")
    run.add_argument("--profile", type=Path,
                     help="require this exact profile (default: select a matching packaged fingerprint)")
    run.add_argument("--strict", action="store_true", help="reject before launch on mismatch")
    run.add_argument("--timer-deadline-ms", type=deadline_ns, metavar="MS",
                     help="release-to-finish budget for every steady timer in this process")
    run.add_argument("--module", action="store_true", help="run target as python -m")
    run.add_argument("--client-unix-service", action="append", default=[], metavar="/SERVICE",
                     help="prototype source capture only: select client service with attested Unix event clock")
    run.add_argument("--client-observer-enclave", metavar="/ENCLAVE",
                     help="check service metadata reads against this signed observer grant under Enforce")
    run.add_argument("target", help="node script or importable application module")
    run.add_argument("arguments", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    if args.command == "profile":
        print(json.dumps(identify(), indent=2))
        return 0

    if args.client_observer_enclave and not args.client_unix_service:
        parser.error("--client-observer-enclave requires --client-unix-service")
    if args.client_unix_service and args.timer_deadline_ms is not None:
        parser.error("timer deadlines require callback capture, unavailable in client-only mode")
    shim = str(Path(wrapper).resolve().with_name("libroskva_client_service.so"))
    # Remove our preload before executing user code or any child it launches.
    bootstrapped = os.environ.get("LD_PRELOAD", "").split(":", 1)[0] == shim
    if bootstrapped:
        remainder = os.environ["LD_PRELOAD"].partition(":")[2]
        if remainder:
            os.environ["LD_PRELOAD"] = remainder
        else:
            del os.environ["LD_PRELOAD"]
    sender = None
    capture = None
    try:
        actual = identify()
        candidates = ([args.profile] if args.profile else
                      sorted(Path(wrapper).with_name("profiles").glob("*.json")))
        if not any(actual == json.loads(path.read_bytes()) for path in candidates):
            raise ValueError("no matching runtime fingerprint")
        import rclpy.executors as executors

        if args.client_unix_service:
            sys.path.insert(0, str(ROOT))
            try:
                from .client_service_provider import ClientServiceCapture, preflight
            finally:
                sys.path.pop(0)
            lib, domain, names, expiry = preflight(args)
            if not bootstrapped:
                if any(c.isspace() or c == ":" for c in shim):
                    raise ValueError("unsupported dynamic loader path")
                env = os.environ.copy()
                env["LD_PRELOAD"] = shim + (":" + env["LD_PRELOAD"] if env.get("LD_PRELOAD") else "")
                os.execve(sys.executable, [sys.executable, str(wrapper), *sys.argv[1:]], env)
            sender = Sender()
            capture = ClientServiceCapture(ctypes.CDLL(str(lib)), sender, domain, names, expiry)
            print(json.dumps({"event": "client_service_provider_ready", "selected": len(names)}),
                  file=sys.stderr, flush=True)
        else:
            sender = Sender()
            process = install(executors, sender, deadline_ns=args.timer_deadline_ms)
            sender.emit({"type": "health", "reason": "rclpy_provider_ready", "count": 1})
            print(f"roskva: rclpy callable capture active for process {process} (hooks installed)", file=sys.stderr)
            print(json.dumps({"event": "provider_ready", "process": process, "runtime": "rclpy",
                              "boundary": "ros2.callback.invoke", "kinds": ["subscription", "timer", "service"],
                              "profile": actual}), file=sys.stderr, flush=True)
    except (ImportError, ValueError, OSError, KeyError, TypeError, AttributeError, ParseError,
            subprocess.SubprocessError, importlib.metadata.PackageNotFoundError) as exc:
        print(f"roskva: rclpy capture unavailable ({type(exc).__name__})", file=sys.stderr)
        if sender is not None:
            sender.close()
            sender = None
        if args.strict:
            return 78
        # Restore clean interpreter state after failed preflight. No workload has started.
        invocation = [sys.executable, "-m", args.target] if args.module else [sys.executable, args.target]
        os.execv(sys.executable, [*invocation, *args.arguments])

    try:
        run_target(args)
    finally:
        if capture is not None:
            capture.close()
        if sender is not None:
            sender.close()
    return 0
