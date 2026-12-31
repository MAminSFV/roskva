# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Replay the V5 campaigns offline and verify the signed, public receipt before promotion."""
import argparse
import base64
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from zipfile import ZipFile

from runtime import AGENT, ROOT, digest, verify_archive
from versions import debian_version, version

MACHINES = {"amd64": "x86_64", "arm64": "aarch64"}
SCOPE = "Ubuntu 26.04 / Lyrical / Fast DDS / rclpy 100 Hz wheel / V5"
STAGES = {"ordinary": "ordinary-score.json", "off": "off-score.json", "enabled": "score.json"}
EVIDENCE = {"plan", "manifest", *STAGES}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read(path):
    return json.loads(path.read_bytes())


def product(products, arch, revision):
    """Bind the receipt to the three reproducible packages, including the measured ZIP."""
    folder = products / f"verified-{arch}"
    suffix = f"{version()}-linux-{arch}.zip"
    archive = folder / f"roskva-runtime-{suffix}"
    kit = folder / f"roskva-work-kit-{suffix}"
    deb = folder / f"ros-lyrical-roskva-agent_{debian_version(version())}_{arch}.deb"
    with ZipFile(archive) as runtime:
        manifest = json.loads(runtime.read("manifest.json"))
        expected = {"revision": revision, "version": version(), "arch": arch, "system": "linux",
                    "distribution": "runtime", "ros_distro": "lyrical"}
        require(all(manifest[k] == v for k, v in expected.items()), f"{arch} runtime identity mismatch")
        verify_archive(archive, manifest)
        hashes = manifest["sha256"]
        # Independently reconstruct the set measured by target_campaign.verified_members.
        members = {k: v for k, v in hashes.items()
                   if k in {AGENT, "roskva", "libroskva_profile.so", "native/launch_profile.py"} or
                   k.startswith(("observer/", "shared_io/", "launch/", "adapters/", "roskva_cli/"))}
        machine = MACHINES[arch]
        profile = f"launch/profiles/linux-{machine}-rclpy-10.0.11-fastrtps.json"
        fingerprint = json.loads(runtime.read(profile))
        require(fingerprint["rmw"] == "rmw_fastrtps_cpp" and fingerprint["cpu"] == machine
                and fingerprint["provider"] == "rclpy-standard" and fingerprint["distro"] == "lyrical",
                f"{arch} runtime profile mismatch")
    identity = {k: fingerprint[k] for k in ("cpu", "python", "rclpy", "rmw")}
    identity.update(period_ns=10_000_000, ros_distro="lyrical")
    return {"identity": identity, "profile_sha256": hashes[profile], "agent_sha256": hashes[AGENT],
            "packages": {p.name: digest(p) for p in (archive, kit, deb)}}, members, fingerprint


def provider_ready(path):
    # The launcher writes a JSON event amid human-readable ROS and application logs.
    ready = []
    with (path / "wheel.log").open("rb") as log:
        for line in log:
            if not line.lstrip().startswith(b"{"):
                continue
            try:
                event = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            if isinstance(event, dict) and event.get("event") == "provider_ready":
                ready.append(event)
    require(len(ready) == 1, f"{path.name} requires one provider_ready event")
    return ready[0]


def verify_providers(directory, cases, fingerprint):
    """Bind each launcher's full rclpy fingerprint to the process observed in OTLP."""
    for repetition in range(1, 4):
        for regime in ("healthy", "saturated", "outage"):
            name = f"r{repetition:02d}-{regime}-callback"
            path = directory / name
            pid = read(path / "case.json")["pids"]["wheel"]
            process = cases[name]["signals"]["timer_deadlines"]["process"]
            event = provider_ready(path)
            require(event.get("runtime") == "rclpy" and event.get("boundary") == "ros2.callback.invoke"
                    and isinstance(event.get("kinds"), list) and "timer" in event["kinds"]
                    and event.get("profile") == fingerprint and event.get("process") == process
                    and type(pid) is int and pid > 0
                    and isinstance(process, str) and re.fullmatch(fr"{pid}-[0-9a-f]{{32}}", process),
                    f"{name} provider_ready differs from the packaged profile or measured wheel")


def replay(directory, product_record, members, fingerprint):
    manifest = read(directory / "manifest.json")
    plan = read(directory / "plan.json")
    identity = product_record["identity"]
    archive_hash = next(v for k, v in product_record["packages"].items() if k.startswith("roskva-runtime-"))
    require(manifest["schema"] == 4 and manifest["core_sha256"] == archive_hash
            and manifest["product_member_hashes"] == members, "campaign did not measure this runtime")
    require(manifest["os_release"]["ID"] == "ubuntu" and manifest["os_release"]["VERSION_ID"] == "26.04"
            and manifest["host"]["system"] == "Linux" and manifest["host"]["machine"] == identity["cpu"]
            and plan["repetitions"] == 3 and plan["rmw"] == identity["rmw"]
            and plan["classification"] == "representative-target", "campaign outside the declared V5 scope")
    files = {"plan": "plan.json", "manifest": "manifest.json", **STAGES}
    hashes = {k: digest(directory / name) for k, name in files.items()}
    # Use the checkout's scorer and its lazy imports. Never load code from the campaign directories.
    sys.path.insert(0, str(ROOT / "qualification/timing"))
    try:
        from target_score import score_campaign
        for stage, filename in STAGES.items():
            report = score_campaign(directory, through=stage)
            expected = "ordinary_passed" if stage == "ordinary" else "pass"
            require(report == read(directory / filename) and report["baseline_status"] == expected,
                    f"{stage} replay failed or disagrees with acquisition")
    finally:
        sys.path.pop(0)
    require(report["qualification_verdict"] == "pass" and report["measurement_complete"] is True
            and report["eligible_target"] is True and report["budget_status"] == "scored"
            and len(report["ordinary_controls"]) == 3 and len(report["cases"]) == 36
            and all(control["identity"] == identity for control in report["ordinary_controls"].values()),
            "complete matching 39-trial V5 pass required")
    verify_providers(directory, report["cases"], fingerprint)
    return hashes


def receipt(products, revision, campaigns=None, signed=None):
    require(re.fullmatch("[0-9a-f]{40}", revision), "expected a full commit ID")
    record = {"schema": 1, "revision": revision, "version": version(), "scope": SCOPE,
              "verdict": "pass", "trials_per_target": 39, "targets": {}}
    for arch in MACHINES:
        item, members, fingerprint = product(products, arch, revision)
        if campaigns is not None:
            hashes = replay(campaigns[arch], item, members, fingerprint)
        else:
            hashes = signed["targets"][arch]["evidence_sha256"]
        require(set(hashes) == EVIDENCE and all(re.fullmatch("[0-9a-f]{64}", v) for v in hashes.values()),
                "missing or invalid replay digests")
        record["targets"][arch] = {**item, "evidence_sha256": hashes}
    return record


def verify(products, revision, output):
    # The release environment owns the public key. A dispatch cannot select its own reviewer.
    key = os.environ.get("TIMING_REVIEW_KEY", "").strip()
    data = base64.b64decode(os.environ.get("TIMING_RECEIPT", ""), validate=True)
    signature = base64.b64decode(os.environ.get("TIMING_SIGNATURE", ""), validate=True)
    require(key and data and signature, "missing signed V5 receipt or release reviewer key")
    with tempfile.TemporaryDirectory() as temp:
        public, sig = Path(temp, "reviewer.pem"), Path(temp, "receipt.sig")
        public.write_text(key + "\n")
        sig.write_bytes(signature)
        subprocess.run(["openssl", "dgst", "-sha256", "-verify", public, "-signature", sig],
                       input=data, check=True, stdout=subprocess.DEVNULL)
    signed = json.loads(data)
    expected = receipt(products, revision, signed=signed)
    require(signed == expected, "signed V5 scope, revision or package digests differ")
    # Require canonical serialization to reject duplicate keys or unreviewed fields in the public file.
    require(data == encode(expected), "noncanonical V5 receipt")
    output.mkdir(parents=True, exist_ok=True)
    (output / "qualification.json").write_bytes(data)
    (output / "qualification.sig").write_bytes(signature)


def encode(record):
    return (json.dumps(record, sort_keys=True, indent=2) + "\n").encode()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    acquire = commands.add_parser("replay", help="independently replay raw campaigns from a clean tagged checkout")
    check = commands.add_parser("verify", help="authenticate the signed receipt and compare rebuilt products")
    for cmd in (acquire, check):
        cmd.add_argument("--products", type=Path, required=True, help="parent of verified-amd64 and verified-arm64")
        cmd.add_argument("--output", type=Path, required=True, help="receipt directory")
    for arch in MACHINES:
        acquire.add_argument("--" + arch, type=Path, required=True, help="raw schema 4 campaign directory")
    args = parser.parse_args()
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    if args.command == "verify":
        verify(args.products, revision, args.output)
    else:
        require(not subprocess.check_output(["git", "status", "--porcelain"]), "review requires a clean checkout")
        result = receipt(args.products, revision, campaigns={arch: getattr(args, arch) for arch in MACHINES})
        args.output.mkdir(parents=True, exist_ok=True)
        with (args.output / "qualification.json").open("xb") as stream:
            stream.write(encode(result))
    print(f"V5 {args.command} passed for {revision} · {SCOPE} · amd64 + arm64")


if __name__ == "__main__":
    try:
        main()
    except (KeyError, OSError, TypeError, ValueError, subprocess.CalledProcessError) as error:
        raise SystemExit(f"Qualification failed: {error}") from error
