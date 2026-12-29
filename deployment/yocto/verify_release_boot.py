# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Verify and stage a released ELF in a fresh reference root, then boot its kernel."""

import argparse
import json
from pathlib import Path
import subprocess
import sys
import zipfile

from verify_boot import sha


def main(args):
    rootfs = args.rootfs_archive.resolve()
    expected = Path(str(rootfs) + ".sha256sum").read_text().split()[0]
    if sha(rootfs) != expected or sha(args.archive) != args.archive_sha256:
        raise ValueError("root filesystem or release archive digest mismatch")
    out = args.out.resolve()
    scratch = args.scratch.resolve()
    if out.exists() or scratch.exists():
        raise ValueError("choose fresh scratch and output directories")
    scratch.mkdir(parents=True)
    out.mkdir(parents=True)
    root = scratch / "stock"
    root.mkdir()
    subprocess.run(["tar", "--no-same-owner", "--exclude=./dev/*", "-xjf", str(rootfs),
                    "-C", str(root)], check=True)
    here = Path(__file__).resolve().parent
    files = here / "meta-roskva/recipes-ros2/roskva/files"
    helper = files / "stage_release.py"
    stage = scratch / "release"
    arch, loader = {
        "qemuarm": ("arm", ""), "qemux86-64": ("x86_64", "/lib/ld-linux-x86-64.so.2"),
        "qemuarm64": ("aarch64", ""),
    }[args.machine]
    with zipfile.ZipFile(args.archive) as zf:
        agent_sha = json.loads(zf.read("manifest.json"))["sha256"]["roskva-agent"]
    stage_cmd = [sys.executable, str(helper), "stage", "--archive", str(args.archive.resolve()),
                 "--sha256", args.archive_sha256, "--arch", arch, "--out", str(stage)]
    install_cmd = [sys.executable, str(helper), "install", "--stage", str(stage), "--root", str(root),
                   "--dest", str(root), "--base-libdir", "/lib", "--libdir", "/usr/lib",
                   "--bindir", "/usr/bin", "--libexecdir", "/usr/libexec", "--loader", loader,
                   "--observer-wrapper", str(files / "observer.sh.in")]
    provenance = {"machine": args.machine, "archive_sha256": args.archive_sha256,
                  "agent_sha256": agent_sha, "rootfs_sha256": expected, "stage_helper_sha256": sha(helper),
                  "stage": stage_cmd, "install": install_cmd}
    (out / "inputs.json").write_text(json.dumps(provenance, indent=2) + "\n")
    for name, command in (("stage", stage_cmd), ("install", install_cmd)):
        with (out / (name + ".log")).open("w") as log:
            subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, check=True)
    subprocess.run([
        sys.executable, str(here / "verify_boot.py"), "--machine", args.machine, "--memory-mib", "256",
        "--core-root", str(args.core_root.resolve()), "--kernel", str(args.kernel.resolve()),
        "--kernel-checksum", str(args.kernel_checksum.resolve()), "--root", str(root),
        "--rootfs-archive", str(rootfs), "--agent-sha256", agent_sha, "--scratch", str(scratch / "boot"),
        "--out", str(out / "boot"),
        "--provenance", "Official reference root with released ELF installed by the checked layer helpers and a qualification-only init.",
    ], check=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--machine", choices=("qemuarm64", "qemuarm", "qemux86-64"), required=True)
    p.add_argument("--archive-sha256", required=True)
    for flag in ("archive", "out", "scratch", "rootfs-archive", "kernel", "kernel-checksum", "core-root"):
        p.add_argument("--" + flag, type=Path, required=True)
    main(p.parse_args())
