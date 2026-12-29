# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Select a qualified private rclcpp provider for one prebuilt stock container launch."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import subprocess
import sys

# The loader schema identifies how to load the library. Activation identifies
# the environment variables the qualified recorder reads once it is loaded.
ACTIVATION = "roskva-env-v1"


def require_activation(runtime):
    if not isinstance(runtime, dict) or runtime.get("activation") != ACTIVATION:
        raise ValueError("incompatible native activation contract, rebuild and requalify the companion")


def digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def host_profile():
    system = platform.system()
    if system == "Linux":
        release = platform.freedesktop_os_release()
        userland = release.get("ID", "") + "-" + release.get("VERSION_ID", "")
    else:
        userland = platform.mac_ver()[0] if system == "Darwin" else platform.version()
    return {"system": system, "cpu": platform.machine(), "userland": userland,
            "os_release": platform.release(), "distro": os.environ.get("ROS_DISTRO", "")}


def selected_rmw():
    configured = os.environ.get("RMW_IMPLEMENTATION")
    if configured:
        return configured
    try:
        from rclpy.utilities import get_rmw_implementation_identifier
        return get_rmw_implementation_identifier()
    except (ImportError, RuntimeError) as exc:
        raise ValueError("set RMW_IMPLEMENTATION to identify the installed middleware") from exc


def issue(evidence_files):
    profiles = []
    for path in evidence_files:
        report = json.loads(path.read_text())
        spans = report["spans"]
        delivery = report["delivery"]
        if report.get("outer_timing", {}).get("verdict") != "pass":
            raise ValueError("outer dispatch timing did not pass")
        intra_text = "true" if delivery == "intra" else "false"
        if (len(spans) != 6 or report["histogram_count"] != 6 or
                f"received=5 last=5 intra={intra_text} dispatches=6 " not in report["witness"]):
            raise ValueError("incomplete composition witness")
        if any(s["ros2.delivery"] != delivery or s["name"] != "ros2.executor.dispatch"
               for s in spans):
            raise ValueError("runtime produced a different boundary")
        if report["timer_sample"]["ros2.kind"] != "timer" or report["service_sample"]["ros2.kind"] != "service":
            raise ValueError("missing timer or service evidence")
        runtime = report["runtime_profile"]
        require_activation(runtime)
        profiles.append(((report["executor"], delivery), runtime))
    executors = ("single-threaded", "multi-threaded")
    deliveries = ("intra", "rmw")
    if len(profiles) != 4 or {case for case, _ in profiles} != {(x, y) for x in executors for y in deliveries}:
        raise ValueError("supply both delivery paths for each executor")
    if any(runtime != profiles[0][1] for _, runtime in profiles):
        raise ValueError("evidence files refer to different runtime builds")
    runtime = profiles[0][1]
    return {"schema": 2 if "glibc_preload_sha256" in runtime else 1, "runtime": runtime,
            "verified": {"executor": list(executors), "delivery": list(deliveries),
                         "boundary": "dispatch", "kinds": ["subscription", "timer", "service"]}}


def glibc_interpreter():
    loaders = {"aarch64": "/lib/ld-linux-aarch64.so.1", "x86_64": "/lib64/ld-linux-x86-64.so.2"}
    if platform.system() != "Linux" or platform.machine() not in loaders:
        raise ValueError("glibc preload requires Linux AArch64 or x86-64")
    return Path(loaders[platform.machine()])


def preload_command(container, provider, expected_loader):
    interpreter = glibc_interpreter()
    if digest(interpreter) != expected_loader:
        raise ValueError("glibc interpreter fingerprint differs from evidence")
    path = str(provider.resolve())
    if any(c in path for c in ":$") or any(c.isspace() for c in path):
        raise ValueError("glibc preload requires a path without separators or loader tokens")
    return [str(interpreter), "--preload", path, str(container.resolve())]


def select_launch(profile_path, container, stock, provider, args, *, strict=True, deadline_ns=None,
                  environment=None):
    profile = json.loads(profile_path.read_text())
    expected = profile["runtime"]
    require_activation(expected)
    if not isinstance(profile.get("verified"), dict):
        raise ValueError("missing native profile capabilities")
    schema = 2 if "glibc_preload_sha256" in expected else 1
    if profile["schema"] != schema or expected["host"] != host_profile():
        raise ValueError("runtime platform differs from evidence")
    if expected["rmw"] != selected_rmw():
        raise ValueError("selected RMW differs from evidence")
    if (digest(container), digest(stock), digest(provider)) != (
            expected["container"], expected["stock"], expected["provider"]):
        raise ValueError("runtime binary fingerprint differs from evidence")
    if stock.resolve() == provider.resolve() or stock.name != provider.name:
        raise ValueError("select distinct stock and private libraries with the same filename")
    system = platform.system()
    env_key = {"Linux": "LD_LIBRARY_PATH", "Darwin": "DYLD_LIBRARY_PATH", "Windows": "PATH"}[system]
    # Keep application-bound DLLs, static runtimes and signed-loader restrictions out of an
    # unqualified substitution attempt. A callable profile is issued for the exact tested file.
    if system == "Windows":
        win_dir = Path(os.environ.get("SystemRoot", r"C:\Windows"))
        for candidate_dir in (container.parent, Path.cwd(), win_dir / "System32", win_dir):
            shadow = candidate_dir / stock.name
            if shadow.exists() and shadow.resolve() != provider.resolve():
                raise ValueError("a higher-priority rclcpp DLL shadows the private prefix")
    if "--executor-type" in args:
        modes = [args[i + 1] if i + 1 < len(args) else None for i, v in enumerate(args)
                 if v == "--executor-type"]
        if len(modes) != 1 or modes[0] not in profile["verified"]["executor"]:
            raise ValueError("executor mode is outside this profile")
    if "--isolated" in args:
        raise ValueError("isolated containers require separate evidence")
    env = (os.environ if environment is None else environment).copy()
    token = env.get("ROSKVA_TOKEN", "")
    if not (16 <= len(token) <= 256) or not all(33 <= ord(c) <= 126 for c in token):
        raise ValueError("set a valid local agent token")
    port = env.get("ROSKVA_PORT", "43190")
    if not port.isascii() or not port.isdecimal() or not (0 < int(port) <= 65535):
        raise ValueError("set a valid local agent port")
    budget = "ROSKVA_TIMER_DEADLINE_NS"
    if deadline_ns is not None:
        env[budget] = str(deadline_ns)
    if budget in env:
        value = env[budget]
        if not value.isascii() or not value.isdecimal() or not 0 < int(value) < 2**63:
            reason = "invalid native timer deadline"
        elif profile["verified"].get("timer_deadline") is not True:
            reason = "companion has no verified timer deadline support"
        else:
            reason = None
        if reason:
            if strict:
                raise ValueError(reason)
            print(f"roskva: {reason}. Keeping dispatch capture without native deadline checks.",
                  file=sys.stderr)
            env.pop(budget)
    if "glibc_preload_sha256" in expected:
        # A legacy DT_RPATH in the RoboStack executable takes precedence over
        # LD_LIBRARY_PATH. --preload applies to this exec and is absent on child exec.
        return preload_command(container, provider, expected["glibc_preload_sha256"]), env
    env[env_key] = os.pathsep.join([str(provider.resolve().parent), env[env_key]]) if env.get(env_key) else str(provider.resolve().parent)
    return [str(container.resolve())], env


def select_environment(profile_path, container, stock, provider, args):
    command, env = select_launch(profile_path, container, stock, provider, args)
    if len(command) != 1:
        raise ValueError("this profile requires the command returned by select_launch")
    return env


def installed_path(package, relative):
    for prefix in os.environ.get("AMENT_PREFIX_PATH", "").split(os.pathsep):
        if not prefix:
            continue
        marker = Path(prefix) / "share/ament_index/resource_index/packages" / package
        if marker.is_file():
            return Path(prefix) / relative
    raise ValueError(f"activate the ordinary ROS environment or specify an explicit path for {package}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    cmd = parser.add_subparsers(dest="command", required=True)
    issue_cmd = cmd.add_parser("profile", help="produce a relocatable profile from four native runner results")
    issue_cmd.add_argument("evidence", type=Path, nargs=4)
    run = cmd.add_parser("run")
    for opt in ("profile", "container", "stock-runtime", "provider"):
        run.add_argument("--" + opt, type=Path)
    run.add_argument("--strict", action="store_true", help="reject mismatches before launching")
    run.add_argument("arguments", nargs=argparse.REMAINDER)
    ns = parser.parse_args(argv)
    if ns.command == "profile":
        print(json.dumps(issue(ns.evidence), indent=2))
        return 0
    bundle = Path(__file__).resolve().parent
    runtime_name = {"Windows": "rclcpp.dll", "Linux": "librclcpp.so", "Darwin": "librclcpp.dylib"}[platform.system()]
    ns.profile = ns.profile or bundle / "profile.json"
    ns.provider = ns.provider or bundle / "lib" / runtime_name
    if ns.container is None:
        exe = "component_container.exe" if os.name == "nt" else "component_container"
        try:
            ns.container = installed_path("rclcpp_components", Path("lib") / "rclcpp_components" / exe)
        except ValueError as exc:
            print(f"roskva: stock workload unavailable ({exc})", file=sys.stderr)
            return 78
    args = ns.arguments[1:] if ns.arguments[:1] == ["--"] else ns.arguments
    try:
        ns.stock_runtime = ns.stock_runtime or installed_path("rclcpp", Path("bin" if os.name == "nt" else "lib") / runtime_name)
        command, env = select_launch(ns.profile, ns.container, ns.stock_runtime, ns.provider, args,
                                     strict=ns.strict)
        print("roskva: selected tested native profile; active capture requires probe records", file=sys.stderr)
    except (OSError, KeyError, ValueError, TypeError) as exc:
        print(f"roskva: native capture unavailable ({exc})", file=sys.stderr)
        if ns.strict:
            return 78
        command = [str(ns.container.resolve())]
        env = os.environ.copy()
        env.pop("ROSKVA_TOKEN", None)
        env.pop("ROSKVA_NATIVE_REPORT", None)

    # After this point failure always belongs to this one invocation. No automatic retry.
    command.extend(args)
    if os.name == "posix":
        os.execve(command[0], command, env)
    return subprocess.call(command, env=env)


if __name__ == "__main__":
    raise SystemExit(main())
