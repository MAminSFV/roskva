# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Bind the test harness to the native agent produced by this run's release build."""
import argparse
import hashlib
import json
import os
from pathlib import Path
from zipfile import ZipFile

from inventory import RUNTIME_PATHS
from qualification import MACHINES, product, require
from release import IMAGES
from runtime import AGENT, ROOT, architecture, digest, validate_binary
from versions import version


def stage(inputs, arch, revision, binary):
    folder = inputs / f"verified-{arch}"
    prefix = f"roskva-{version()}-linux-{arch}"
    record = folder / f"{prefix}-provenance.json"
    target, _, _ = product(inputs, arch, revision)
    names = {*target["packages"], record.name, f"{prefix}-runtime.spdx.json"}
    require({p.name for p in folder.iterdir()} == names | {"SHA256SUMS"}
            and all(p.is_file() and not p.is_symlink() for p in folder.iterdir()), "unexpected release file set")
    sums = "".join(f"{digest(folder / name)}  {name}\n" for name in sorted(names))
    require((folder / "SHA256SUMS").read_bytes() == sums.encode(), "release checksum mismatch")
    evidence = json.loads(record.read_bytes())
    expected = dict(version=version(), arch=arch, revision=revision, inputs=IMAGES,
                    cargo_lock_sha256=digest(ROOT / "Cargo.lock"), agent_sha256=target["agent_sha256"])
    require(evidence.get("independent_rebuild") is True and all(evidence.get(k) == v for k, v in expected.items()),
            "release provenance mismatch")
    with ZipFile(folder / f"roskva-runtime-{version()}-linux-{arch}.zip") as runtime:
        payload = runtime.read(AGENT)
    require(hashlib.sha256(payload).hexdigest() == target["agent_sha256"], "runtime agent SHA-256 mismatch")
    binary.parent.mkdir(parents=True, exist_ok=True)
    with binary.open("xb") as out:
        out.write(payload)
    binary.chmod(0o755)
    validate_binary(binary, "linux", arch)
    return target


def check_kit(path, arch, expected):
    with ZipFile(path) as kit:
        manifest = json.loads(kit.read("manifest.json"))
        require(manifest["distribution"] == "qualification-kit" and manifest["arch"] == MACHINES[arch],
                "wrong qualification kit")
        for member, checksum in expected.items():
            require(kit.namelist().count(member) == 1 and manifest["sha256"].get(member) == checksum
                    and hashlib.sha256(kit.read(member)).hexdigest() == checksum,
                    f"qualification member differs from release: {member}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("stage").add_argument("arch", choices=MACHINES)
    commands.add_parser("check-kit").add_argument("archive", type=Path)
    args = parser.parse_args()
    cpu = architecture()
    if args.action == "stage":
        require(args.arch == cpu, "wrong runner architecture")
        sha = os.environ["GITHUB_SHA"]
        result = stage(ROOT / "dist/inputs", cpu, sha, ROOT / "target/release" / AGENT)
        with Path(os.environ["GITHUB_ENV"]).open("a") as env:
            print("RELEASE_AGENT_SHA256=" + result["agent_sha256"], file=env)
            print(f"NATIVE_TARGET={MACHINES[cpu]}-unknown-linux-gnu", file=env)
        print("Release input", sha, cpu, json.dumps(result, sort_keys=True))
    else:
        folder = ROOT / "dist/inputs" / f"verified-{cpu}"
        with ZipFile(folder / f"roskva-runtime-{version()}-linux-{cpu}.zip") as runtime:
            hashes = json.loads(runtime.read("manifest.json"))["sha256"]
        # The kit keeps dashboard files at their original checkout paths.
        expected = {source: hashes[name] for name, source in RUNTIME_PATHS.items()}
        expected[AGENT] = os.environ["RELEASE_AGENT_SHA256"]
        check_kit(args.archive, cpu, expected)
        print("Qualification kit matches release agent", os.environ["RELEASE_AGENT_SHA256"])
