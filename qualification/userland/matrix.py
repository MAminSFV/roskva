# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Check release ELFs and three OTLP signals in checksum-identified Ubuntu/Debian userlands."""
import argparse
import base64
import hashlib
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import platform
import subprocess
import sys
import threading
import time
from zipfile import ZipFile

from arm64 import PINS, sha

CPUS = {
    "amd64": ("linux/amd64", "amd64", "x86_64", "qemu-x86_64"),
    "armv7": ("linux/arm/v7", "armhf", "armv7hf", "qemu-arm"),
    "arm64": ("linux/arm64", "arm64", "aarch64", None),
}


def run(argv, *, timeout=30):
    return subprocess.run(argv, capture_output=True, text=True, check=True, timeout=timeout).stdout.strip()


def content(digest):
    data = subprocess.check_output(["sudo", "ctr", "-n", "moby", "content", "get", digest], timeout=10)
    if "sha256:" + sha(data) != digest:
        raise ValueError("content-store digest mismatch")
    return json.loads(data)


def save(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n")


def trial(args, tag, cpu, pin):
    from emulated_replay import decode, fixture
    from recovery_smoke import Receiver
    target, dpkg_arch, arch, emulator = CPUS[cpu]
    folder = args.out / f"{tag}-{cpu}"
    folder.mkdir()
    docker = ["sudo", "docker"]
    report = {"userland": tag, "platform": target, "index": pin, "guest_kernel": platform.release(),
              "driver_isa": platform.machine(), "verdict": "failed", "runner_sha256": sha(Path(__file__).read_bytes())}
    try:
        reference = content(pin.split("@")[1])
        if "manifests" in reference:
            match, = [m for m in reference["manifests"] if m["platform"]["os"] == "linux" and
                      m["platform"]["architecture"] == target.split("/")[1] and
                      (cpu != "armv7" or m["platform"].get("variant") == "v7")]
            architecture = match["platform"]["architecture"]
            child = pin.split("@")[0] + "@" + match["digest"]
            manifest = content(match["digest"])
        else:
            # The official Lyrical userland is pinned directly to its AMD64 child manifest.
            child, manifest, architecture = pin, reference, target.split("/")[1]
        config = content(manifest["config"]["digest"])
        # Some Docker stores only associate the local reference with the parent digest.
        ref = pin if cpu == "arm64" else child
        if tag in ("ubuntu-26.04", "ubi-10"):
            ref = pin
        inspection, = json.loads(run(docker + ["image", "inspect", "--platform", target, ref]))
        if (config["architecture"] != architecture or
                config["rootfs"]["diff_ids"] != inspection["RootFS"]["Layers"] or
                inspection["Architecture"] != config["architecture"]):
            raise ValueError("platform or ordered filesystem layers differ")
        report.update(child_manifest=child, config_digest=manifest["config"]["digest"],
                      ordered_rootfs_layers=config["rootfs"]["diff_ids"])
        archive = args.archives / f"roskva-linux-{arch}.zip"
        agent = (args.out / f"agent-{arch}").resolve()
        with ZipFile(archive) as z:
            payload = z.read("roskva-agent")
            expected = json.loads(z.read("manifest.json"))["sha256"]["roskva-agent"]
        if sha(payload) != expected:
            raise ValueError("archive executable hash mismatch")
        agent.write_bytes(payload)
        agent.chmod(0o755)
        report.update(archive_sha256=sha(archive.read_bytes()), agent_sha256=expected)
        (folder / "elf.txt").write_text(run(["readelf", "-AhlWdV", str(agent)]) + "\n")
        opts = ["--platform", target, "--pull=never", "--read-only", "--cap-drop=ALL",
                "--security-opt=no-new-privileges", "--user", "65534:65534", "--network", "host",
                "-v", f"{agent}:/probe/agent:ro"]
        emu = (args.emulators / emulator).resolve(strict=True) if emulator else None
        if emu:
            opts += ["-v", f"{emu}:/probe/emulator:ro"]
            report["emulator"] = {"version": run([str(emu), "--version"]).splitlines()[0], "sha256": sha(emu.read_bytes())}
        elif platform.machine() != "aarch64":
            raise ValueError("native ARM64 runner required")

        def invoke(cmd):
            entry, tail = ("/probe/emulator", cmd) if emu else (cmd[0], cmd[1:])
            return ["--entrypoint", entry, ref, *tail]

        ubi = tag == "ubi-10"
        cat = ["/usr/bin/coreutils", "--coreutils-prog=cat"] if ubi else ["/usr/bin/cat"]
        report["os_release"] = run(docker + ["run", "--rm", *opts, *invoke([*cat, "/etc/os-release"])])
        report["libc"] = run(docker + ["run", "--rm", *opts, *invoke(["/usr/bin/getconf", "GNU_LIBC_VERSION"])])
        if ubi:
            report["rpm_architecture"] = run(docker + ["run", "--rm", *opts, *invoke(["/usr/bin/rpm", "--eval", "%{_arch}"])])
            release = dict(line.split("=", 1) for line in report["os_release"].splitlines() if "=" in line)
            matches = (report["rpm_architecture"] == "x86_64" and release["ID"].strip('"') == "rhel"
                       and release["VERSION_ID"].strip('"').split(".")[0] == "10")
        else:
            report["dpkg_architecture"] = run(docker + ["run", "--rm", *opts, *invoke(["/usr/bin/dpkg", "--print-architecture"])])
            matches = report["dpkg_architecture"] == dpkg_arch and f'VERSION_ID="{tag.split("-")[1]}"' in report["os_release"]
        if not matches:
            raise ValueError("running userland does not match the planned distro and CPU ABI")
        marker = f"abi-{tag}-{cpu}-{time.time_ns()}"
        events = "".join(json.dumps(v) + "\n" for v in fixture(time.time_ns(), marker))
        (folder / "input.ndjson").write_text(events)
        with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as gateway:
            gateway.changed, gateway.signals = threading.Condition(), []
            worker = threading.Thread(target=gateway.serve_forever, daemon=True)
            worker.start()
            cid = None
            try:
                cid = run(docker + ["create", "-i", *opts, "-e", f"OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:{gateway.server_port}",
                                    "-e", "NO_PROXY=127.0.0.1", "-e", "ROSKVA_SCOPE=" + marker, *invoke(["/probe/agent", "replay"])])
                with subprocess.Popen(docker + ["start", "-ai", cid], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, text=True) as proc:
                    try:
                        until = time.monotonic() + 4
                        while time.monotonic() < until:
                            state = json.loads(run(docker + ["inspect", "-f", "{{json .State}}", cid]))
                            if state["Running"] or state["Status"] == "exited":
                                break
                            time.sleep(.025)
                        exe = f"/proc/{state['Pid']}/exe"
                        if state["Running"]:
                            report["live_exe"] = run(["sudo", "readlink", exe])
                            report["live_exe_sha256"] = run(["sudo", "sha256sum", exe]).split()[0]
                        stdout, stderr = proc.communicate(events, timeout=20)
                    finally:
                        if proc.poll() is None:
                            proc.kill()
                    report.update(agent_exit=proc.returncode, stdout=stdout, stderr=stderr)
            finally:
                if cid:
                    subprocess.run(docker + ["rm", "-f", cid], capture_output=True, timeout=10)
                gateway.shutdown()
                worker.join()
        with (folder / "otlp.ndjson").open("w") as raw:
            for path, data in gateway.signals:
                raw.write(json.dumps({"path":path, "protobuf_base64":base64.b64encode(data).decode()}) + "\n")
        report["decoded"] = decode(gateway.signals)
        expected_wire = {"graph_nodes":[2], "logs_body_and_severity":[[marker,13]],
                         "spans_name_and_duration_ns":[["ros2.executor.dispatch", 2_000_000]]}
        if (report["agent_exit"] or report["decoded"] != expected_wire
                or report.get("live_exe_sha256") != (report["emulator"]["sha256"] if emu else expected)):
            raise ValueError("release agent, execution identity or decoded signal mismatch")
        if args.status or args.partial or args.shutdown:
            from outage.status_control import check_command
            names = ["ROSKVA_TOKEN", "ROSKVA_PORT", "ROSKVA_SAMPLE_RATE", "ROSKVA_SCOPE",
                     "NO_PROXY", "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT", "OTEL_EXPORTER_OTLP_HEADERS",
                     "OTEL_EXPORTER_OTLP_ENDPOINT"]
            label = "ros2.qualification=" + marker
            env_flags = [x for name in names for x in ("-e", name)]
            command = ["sudo", "--preserve-env=" + ",".join(names), "docker", "run", "--rm",
                       "--label", label, *opts, *env_flags, *invoke(["/probe/agent"])]
            try:
                if args.status:
                    report["status"] = check_command(command)
                if args.shutdown:
                    from outage.shutdown import check as check_shutdown
                    report["shutdown"] = {mode: check_shutdown(agent, folder / mode, mode == "stalled", command)
                                          for mode in ("healthy", "stalled")}
                if args.partial:
                    from outage.partial import run as check_partial, audit as audit_partial
                    check_partial(agent, folder / "partial", command)
                    report["partial"] = audit_partial(folder / "partial")
            finally:
                leftovers = run(docker + ["ps", "-aq", "--filter", "label=" + label]).split()
                if leftovers:
                    run(docker + ["rm", "-f", *leftovers])
                    report["cleanup_required"] = True
            if report.get("cleanup_required"):
                raise ValueError("serving-agent test left a container running")
        report["verdict"] = "pass"
    except (AssertionError, OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        report["error"] = str(error)
        if isinstance(error, subprocess.CalledProcessError):
            report["error_stderr"] = error.stderr
    save(folder / "receipt.json", report)
    return report["verdict"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archives", type=Path, required=True)
    parser.add_argument("--emulators", type=Path, required=True)
    parser.add_argument("--fixture-root", type=Path, required=True)
    images = parser.add_mutually_exclusive_group(required=True)
    images.add_argument("--ubuntu-26-index", help="run the seven Debian and Ubuntu cases with this pinned Ubuntu 26 index")
    images.add_argument("--ubi-10-index", help="run the AMD64 Red Hat UBI 10 case using this pinned index")
    images.add_argument("--lyrical-amd64-manifest", help="run the Ubuntu 26.04 AMD64 ROS userland by pinned child manifest")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--cpu", choices=CPUS, help="run only the selected CPU from the image plan")
    parser.add_argument("--status", action="store_true", help="exercise authenticated local status under producer saturation")
    parser.add_argument("--shutdown", action="store_true", help="verify drain and deadline with a held OTLP acknowledgement")
    parser.add_argument("--partial", action="store_true", help="verify three-signal OTLP acknowledgements and recovery")
    options = parser.parse_args()
    sys.path.insert(0, str(options.fixture_root.resolve() / "verification"))
    options.out.mkdir(exist_ok=False)
    if options.lyrical_amd64_manifest:
        plan = [("ubuntu-26.04", "amd64", options.lyrical_amd64_manifest)]
    elif options.ubi_10_index:
        plan = [("ubi-10", "amd64", options.ubi_10_index)]
    else:
        plan = [(name, arch, pin) for name, pin in PINS.items() for arch in CPUS]
        plan.append(("ubuntu-26.04", "armv7", options.ubuntu_26_index))
    if options.cpu:
        plan = [case for case in plan if case[1] == options.cpu]
        if not plan:
            parser.error("selected CPU is absent from the image plan")
    save(options.out / "plan.json", plan)
    results = {f"{name}-{arch}":trial(options,name,arch,pin) for name,arch,pin in plan}
    save(options.out / "results.json", results)
    print(json.dumps(results))
    sys.exit(0 if all(v == "pass" for v in results.values()) else 1)
