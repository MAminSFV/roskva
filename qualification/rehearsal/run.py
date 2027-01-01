# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Rehearse a matched Lyrical operator ZIP and Debian package in isolated native containers."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from uuid import uuid4
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from deployment import inventory, runtime

FAST = "rmw_fastrtps_cpp"
MIDDLEWARE = [FAST, "rmw_cyclonedds_cpp", "rmw_zenoh_cpp"]
# Mount only the independent witnesses. Their subprocesses use the installed CLI.
FIXTURES = [
    "deployment/ros_container_limits.sh", "deployment/check.py", "docs/proposals/navigation.yaml",
    "qualification/profile_abi.py", "qualification/profile_preview.py", "qualification/profile_live.py",
    "qualification/profile_load.py", "qualification/timing/collection_usage.py",
    "qualification/recovery_smoke.py", "qualification/lgtm/profile_ros.py",
    "qualification/lgtm/profile_dashboard.py", "qualification/lgtm/dashboard_promql.py",
    "qualification/security/access.py", "qualification/security/policy.xml",
    "qualification/rehearsal/trial.sh", "qualification/rehearsal/nav2.py",
    "shared_io/roskva_wire.py", "shared_io/export_probe.py", "adapters/__init__.py",
    "adapters/shared/__init__.py", "adapters/shared/roskva_wire.py", "adapters/shared/export_probe.py",
]


def now():
    return datetime.now(timezone.utc).isoformat()


def save(path, value):
    with path.open("x") as stream:
        json.dump(value, stream, indent=2, sort_keys=True, allow_nan=False)
        stream.write("\n")


def fixtures(root=ROOT):
    return inventory.sources(root, {name: name for name in FIXTURES})


def fixture_digest(root=ROOT):
    hashes = {name: runtime.digest(path) for name, path in fixtures(root).items()}
    return hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()


def checked_artifacts(folder, cpu, revision, work):
    version = runtime.version()
    debian = runtime.debian_version(version)
    archive = folder / f"roskva-runtime-{version}-linux-{cpu}.zip"
    deb = folder / f"{runtime.PACKAGE}_{debian}_{cpu}.deb"
    records = {}
    for line in (folder / "SHA256SUMS").read_text().splitlines():
        checksum, _, name = line.partition("  ")
        if not re.fullmatch("[0-9a-f]{64}", checksum) or not name or name in records:
            raise ValueError("invalid or duplicate checksum record")
        records[name] = checksum
    # Freeze private copies before verification. Never pass other artifacts to Docker.
    for source, dest in ((archive, "runtime.zip"), (deb, "agent.deb")):
        if source.is_symlink() or not source.is_file():
            raise ValueError(f"missing ordinary package {source.name}")
        shutil.copyfile(source, work / dest)
        if records.get(source.name) != runtime.digest(work / dest):
            raise ValueError(f"checksum mismatch for {source.name}")
    with ZipFile(work / "runtime.zip") as zipped:
        manifest = json.loads(zipped.read("manifest.json"))
        runtime.verify_archive(work / "runtime.zip", manifest)
        identity = dict(arch=cpu, system="linux", version=version, ros_distro="lyrical",
                        revision=revision, distribution="runtime", cargo_lock_sha256=runtime.digest(ROOT / "Cargo.lock"))
        if any(manifest.get(k) != v for k, v in identity.items()):
            raise ValueError("package revision, CPU, lock or version mismatch")
        for name, source in inventory.runtime_sources(ROOT).items():
            if manifest["sha256"][name] != runtime.digest(source):
                raise ValueError(f"package disagrees with checkout for {name}")
        if zipped.read("GETTING_STARTED.html") != runtime.render():
            raise ValueError("offline guide disagrees with checkout")
        zipped.extractall(work / "runtime")
        for name in inventory.EXECUTABLES:
            if (zipped.getinfo(name).external_attr >> 16) & 0o111 != 0o111:
                raise ValueError(f"missing executable bits for {name}")
            (work / "runtime" / name).chmod(0o755)
    return dict(**identity, debian_version=debian, zip_sha256=records[archive.name],
                deb_sha256=records[deb.name], agent_sha256=manifest["sha256"][inventory.AGENT],
                library_sha256=manifest["sha256"][inventory.profile_library("linux")],
                dashboard_sha256=manifest["sha256"]["dashboard/grafana/dashboards/ros2.json"])


def verify_transfer(packages, evidence, cpu, revision):
    """Recheck a downloaded package and witness pair before offline scoring."""
    with tempfile.TemporaryDirectory(prefix="roskva-verify-") as temp:
        expected = checked_artifacts(packages, cpu, revision, Path(temp))
    expected["fixtures_sha256"] = fixture_digest()
    candidate = json.loads((evidence / "run.json").read_bytes())["candidate"]
    for key, value in expected.items():
        if candidate.get(key) != value:
            raise ValueError(f"{cpu} rehearsal differs from transferred inputs for {key}")


def compose_config(work, project, mirror):
    dashboard = work / "runtime/dashboard"
    base = ["docker", "compose", "-p", project, "-f", dashboard / "compose.yaml",
            "-f", dashboard / "pins.json"]
    config = json.loads(subprocess.check_output([*base, "config", "--format", "json"]))
    # Neither ROS nor Grafana needs a host port or a route outside this project.
    config["networks"] = {"default": {"name": project + "_default", "internal": True}}
    for service in config["services"].values():
        service.pop("ports", None)
        if "@sha256:" not in service["image"]:
            raise ValueError("unpinned dashboard service")
        if mirror:
            service["image"] = "mirror.gcr.io/" + service["image"]
    path = work / "stack.json"
    save(path, config)
    return ["docker", "compose", "-p", project, "-f", path]


def image_id(image, cpu):
    metadata, = json.loads(subprocess.check_output(["docker", "image", "inspect", image]))
    if metadata["Architecture"] != cpu or metadata["Os"] != "linux":
        raise ValueError("use a native Linux fixture image")
    return metadata["Id"]


def run_trial(work, output, project, identity, phase, network):
    folder = output / phase
    folder.mkdir()
    image = identity["nav_image" if phase == "nav2" else "ros_image"]
    name = project + "-" + phase
    command = ["docker", "run", "--rm", "--name", name, "--network", network,
               "--entrypoint", "bash", "-v", f"{work}/runtime:/runtime:ro",
               "-v", f"{work}/kit:/kit:ro", "-v", f"{folder}:/evidence",
               "-e", "CPU=" + identity["arch"], "-e", "VERSION=" + identity["version"],
               "-e", "DEBIAN_VERSION=" + identity["debian_version"],
               "-e", "RMW_IMPLEMENTATION=" + (phase if phase in MIDDLEWARE else FAST)]
    if phase == "install":
        command.extend(["-v", f"{work}/agent.deb:/inputs/agent.deb:ro"])
    print(f"Running {phase}", flush=True)
    record = dict(started=now(), image=image)
    with (folder / "trial.log").open("xb") as log:
        try:
            record["exit"] = subprocess.run([*command, image, "/kit/qualification/rehearsal/trial.sh", phase],
                                            stdout=log, stderr=subprocess.STDOUT, timeout=420).returncode
        except (subprocess.TimeoutExpired, KeyboardInterrupt) as error:
            subprocess.run(["docker", "rm", "-f", name], stdout=log, stderr=subprocess.STDOUT, check=False)
            if isinstance(error, KeyboardInterrupt):
                raise
            record["exit"] = 124
    record["finished"] = now()
    print(f"{phase} exit {record['exit']}", flush=True)
    return record


def run(args, work, report):
    cpu = runtime.architecture()
    if platform.system() != "Linux" or cpu not in ("amd64", "arm64"):
        raise ValueError("run on native ARM64 or AMD64 Linux with Docker Compose v2")
    identity = checked_artifacts(args.packages, cpu, args.revision, work)
    inventory.copy_sources(work / "kit", fixtures())
    identity.update(kernel=platform.release(), ros_image=image_id(args.image, cpu),
                    nav_image=image_id(args.nav_image or args.image, cpu),
                    fixtures_sha256=fixture_digest(work / "kit"))
    report["candidate"] = identity
    project = "roskva-m5-" + uuid4().hex[:12]
    stack = compose_config(work, project, args.mirror)
    steps = report["steps"]
    try:
        subprocess.run([*stack, "up", "-d"], check=True, timeout=360)
        for phase in ["backend", "install", *MIDDLEWARE, "security", "nav2"]:
            network = "none" if phase in ("install", "security") else project + "_default"
            steps[phase] = run_trial(work, args.out, project, identity, phase, network)
    finally:
        subprocess.run([*stack, "down", "-v"], check=True, timeout=120)
    failed = [phase for phase, entry in steps.items() if entry["exit"]]
    if failed:
        raise RuntimeError("failed trials " + ", ".join(failed))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("packages", type=Path, help="trusted package directory with SHA256SUMS")
    parser.add_argument("out", type=Path, help="new evidence directory, or an existing one for --verify-transfer")
    parser.add_argument("--revision", required=True, help="expected commit or local-workspace for a development trial")
    parser.add_argument("--verify-transfer", choices=("amd64", "arm64"),
                        help="only match existing evidence to the downloaded artifacts and checkout, without Docker")
    parser.add_argument("--image", default="roskva-m5", help="native Lyrical test image")
    parser.add_argument("--nav-image", help="separate native Nav2 fixture image")
    parser.add_argument("--mirror", action="store_true", help="use the same dashboard digests from mirror.gcr.io")
    args = parser.parse_args()
    if not re.fullmatch("local-workspace|[0-9a-f]{40}", args.revision):
        parser.error("expected a complete source revision or local-workspace")
    if args.verify_transfer:
        verify_transfer(args.packages, args.out, args.verify_transfer, args.revision)
        return
    args.out = args.out.resolve()
    args.out.mkdir(parents=True)
    report = dict(schema=1, started=now(), completed=False, steps={})
    try:
        with tempfile.TemporaryDirectory(prefix="roskva-m5-") as temp:
            run(args, Path(temp), report)
        report["completed"] = True
    finally:
        report["finished"] = now()
        save(args.out / "run.json", report)


if __name__ == "__main__":
    main()
