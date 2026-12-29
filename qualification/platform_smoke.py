# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Run the Windows or signed Intel macOS callback smoke on a prepared Lyrical runner."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import struct
import subprocess
import sys
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]


def verify_installation(archive, product, agent):
    """Bind the agent and the exercised adapters to the same release ZIP."""
    if agent.resolve(strict=True) != (product / "roskva-agent").resolve(strict=True):
        raise ValueError("the trial must use the agent from the extracted package")
    with ZipFile(archive) as package:
        manifest = json.loads(package.read("manifest.json"))
        if manifest.get("rust_target") != "x86_64-apple-darwin":
            raise ValueError("expected an Intel macOS archive")
        header = package.read("roskva-agent")[:16]
        if len(header) != 16:
            raise ValueError("truncated Mach-O header")
        magic, cpu, _, filetype = struct.unpack("<IIII", header)
        if (magic, cpu, filetype) != (0xfeedfacf, 0x01000007, 2):
            raise ValueError("expected an x86-64 Mach-O executable")
        entries = manifest["sha256"]
        members = [entry.filename for entry in package.infolist() if not entry.is_dir()]
        if len(members) != len(set(members)) or set(members) != set(entries) | {"manifest.json"}:
            raise ValueError("archive inventory disagrees with manifest")
        if (product / "manifest.json").read_bytes() != package.read("manifest.json"):
            raise ValueError("installed manifest differs from archive")
        for name, expected in entries.items():
            content = package.read(name)
            if hashlib.sha256(content).hexdigest() != expected or (product / name).read_bytes() != content:
                raise ValueError(f"installed member differs from archive: {name}")
    return {"archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
            "payload_files": len(entries), "rust_target": manifest["rust_target"]}


def signing_snapshot(container, output, requirement=None):
    """Retain the installed executable's signing evidence, including rejected checks."""
    evidence = {"path": str(container), "sha256": hashlib.sha256(container.read_bytes()).hexdigest(),
                "deployment_requirement": requirement}
    checks = {"verification": ["--verify", "--strict"], "identity": ["--display", "-vvv"],
              "designated_requirement": ["--display", "-r-"],
              "entitlements": ["--display", "--entitlements", "-", "--xml"]}
    if requirement:
        checks["deployment_policy_check"] = ["--verify", "--strict", "-R", "=" + requirement]
    for key, arguments in checks.items():
        command = ["/usr/bin/codesign", *arguments, str(container)]
        result = subprocess.run(command, capture_output=True, text=True)
        evidence[key] = {"command": command, "returncode": result.returncode,
                         "stdout": result.stdout, "stderr": result.stderr}
    output.write_text(json.dumps(evidence, indent=2) + "\n")
    detail = evidence["identity"]["stderr"]
    if any(evidence[k]["returncode"] for k in checks):
        raise RuntimeError(f"signing check failed, see {output}")
    if "Signature=adhoc" in detail or "Authority=" not in detail or "Authority=(unavailable)" in detail:
        raise RuntimeError(f"certificate signer could not be established, see {output}")
    if "warning:" in evidence["entitlements"]["stderr"].lower():
        raise RuntimeError(f"could not establish effective entitlements, see {output}")
    return evidence


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--agent", type=Path, required=True)
    parser.add_argument("--archive", type=Path, help="Intel macOS core ZIP from which this script and agent were extracted")
    args = parser.parse_args()
    os_name = platform.system()
    if os_name not in {"Windows", "Darwin"} or platform.machine().lower() not in {"amd64", "x86_64"}:
        parser.error("this scenario requires a native Windows or macOS amd64 runner")
    if args.archive and os_name != "Darwin":
        parser.error("--archive applies to the Intel macOS installation trial")
    if os_name == "Windows":
        version = sys.getwindowsversion()
        if version.product_type != 1 or version.build < 22000:
            parser.error("this scenario requires a Windows 11 workstation")
        import ctypes
        # IsWow64Process2 reports the native machine type even for an emulated process.
        process_machine = ctypes.c_ushort()
        native_machine = ctypes.c_ushort()
        kernel = ctypes.windll.kernel32
        if not kernel.IsWow64Process2(ctypes.c_void_p(-1), ctypes.byref(process_machine),
                                      ctypes.byref(native_machine)) or native_machine.value != 0x8664:
            parser.error("this scenario requires a native AMD64 Windows kernel")
    else:
        translated = subprocess.run(["sysctl", "-in", "sysctl.proc_translated"],
                                    capture_output=True, text=True, check=True)
        if translated.stdout.strip() == "1":
            parser.error("this scenario requires an Intel Mac")
    if os.environ.get("ROS_DISTRO") != "lyrical":
        parser.error("activate stock Lyrical and the fixture built against that underlay")
    from ament_index_python.packages import get_package_prefix
    from rclpy.utilities import get_rmw_implementation_identifier
    stock = Path(os.environ["ROSKVA_STOCK_LIBRARY"]).resolve(strict=True)
    provider = Path(os.environ["ROSKVA_PROVIDER_LIBRARY"]).resolve(strict=True)
    container = Path(get_package_prefix("rclcpp_components")) / "lib/rclcpp_components" / (
        "component_container.exe" if os_name == "Windows" else "component_container")
    args.out.mkdir(parents=True, exist_ok=False)
    identity = {"os": platform.platform(), "architecture": platform.machine(),
                "rmw": get_rmw_implementation_identifier(), "python": sys.version}
    if os_name == "Darwin":
        if args.archive:
            identity["installation"] = verify_installation(args.archive, ROOT, args.agent)
        requirement = os.environ.get("ROSKVA_MACOS_SIGNING_REQUIREMENT") or None
        before = signing_snapshot(container, args.out / "signing-before.json", requirement)
        (args.out / "signature.txt").write_text(before["identity"]["stderr"])
    else:
        # The test harness identifies the Windows launcher child and mapped DLLs.
        import psutil
        identity["psutil"] = psutil.__version__
    (args.out / "target.json").write_text(json.dumps(identity, indent=2))
    try:
        exercise_ros(os_name, args.out, args.agent, stock, provider, sealed=bool(args.archive))
    finally:
        if os_name == "Darwin":
            after = signing_snapshot(container, args.out / "signing-after.json", requirement)
            if before != after:
                raise RuntimeError("the installed container's signing evidence changed across the trial")


def exercise_ros(os_name, out, agent, stock, provider, sealed=False):
    failed = []
    for script in ([sys.executable, "-m", "observer.ros_smoke"],
                   [sys.executable, "launch/tests/ros_smoke.py", *(["--packaged"] if sealed else [])]):
        if not sealed:
            subprocess.run(script, cwd=ROOT, check=True)
            continue
        label = "observer" if "-m" in script else "rclpy-automatic"
        with (out / (label + ".log")).open("wb") as stream:
            result = subprocess.run(script, cwd=ROOT, stdout=stream, stderr=subprocess.STDOUT)
        (out / (label + ".json")).write_text(json.dumps({"command": script, "returncode": result.returncode}) + "\n")
        if result.returncode:
            failed.append(label)
    key = "PATH" if os_name == "Windows" else "DYLD_LIBRARY_PATH"
    child_env = dict(os.environ)
    child_env[key] = os.pathsep.join([str(provider.parent), child_env.get(key, "")]).rstrip(os.pathsep)
    reports = []
    for executor in ("single-threaded", "multi-threaded"):
        for delivery in ("intra", "rmw"):
            report = out / f"{executor}-{delivery}.json"
            subprocess.run([sys.executable, str(ROOT / "native/tests/qualify.py"),
                            "--agent", str(agent.resolve(strict=True)), "--stock-runtime", str(stock),
                            "--provider", str(provider), "--output", str(report),
                            "--executor", executor, "--delivery", delivery], check=True, env=child_env)
            reports.append(str(report))
    subprocess.run([sys.executable, str(ROOT / "native/package_profile.py"), "--provider", str(provider),
                    "--output", str(out / "provider.zip"), *reports], check=True)
    extracted = out / "relocated-profile"
    with ZipFile(out / "provider.zip") as archive:
        archive.extractall(extracted)
    for name, options in (("relocated", ["--bundle", str(extracted)]), ("rollback", ["--ordinary"])):
        # Use the original runner environment; the packaged launcher selects its private DLL/dylib.
        subprocess.run([sys.executable, str(ROOT / "native/tests/qualify.py"),
                        "--agent", str(agent.resolve(strict=True)), "--stock-runtime", str(stock),
                        "--provider", str(extracted / "lib" / provider.name), "--output", str(out / f"{name}.json"),
                        *options], check=True)
    if os_name == "Darwin":
        subprocess.run([sys.executable, str(ROOT / "native/tests/run_handler_matrix.py"),
                        "--agent", str(agent.resolve(strict=True)), "--stock-runtime", str(stock),
                        "--bundle", str(extracted), "--out", str(out / "handler-timing")], check=True)

    if failed:
        raise RuntimeError("failed installed ROS scenarios: " + ", ".join(failed))


if __name__ == "__main__":
    main()
