# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Install a built core RPM through a disposable Scarthgap target's own RPM database."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def run(args):
    out = args.out.resolve()
    root = args.root.resolve()
    if root.exists() or out.exists():
        raise ValueError("root and report must be fresh paths")
    if os.geteuid() != 0:
        raise ValueError("run in a disposable root namespace with chroot permission")
    rootfs_sha = digest(args.rootfs_archive)
    rpm_sha = digest(args.rpm)
    if rootfs_sha != args.rootfs_sha256 or rpm_sha != args.rpm_sha256:
        raise ValueError("input digest mismatch")
    out.mkdir(parents=True)
    root.mkdir(parents=True)
    # Device nodes will be furnished by the target kernel when this root boots.
    subprocess.run(["tar", "--no-same-owner", "--exclude=./dev/*", "-xjf",
                    str(args.rootfs_archive.resolve()), "-C", str(root)], check=True)
    # The Sato init script creates this directory on boot. RPM uses the /var/tmp symlink.
    volatile_tmp = root / "var/volatile/tmp"
    volatile_rule = "d root root 1777 /var/volatile/tmp none"
    if volatile_rule in (root / "etc/default/volatiles/00_core").read_text().splitlines():
        volatile_tmp.mkdir(exist_ok=True)
        volatile_tmp.chmod(0o1777)
    agent = root / "usr/bin/roskva-agent"
    if agent.exists() or agent.is_symlink():
        raise ValueError("reference root already has the target agent")
    inside = "/tmp/roskva-qualification.rpm"
    package = root / inside.lstrip("/")
    if package.exists() or package.is_symlink():
        raise ValueError("reference root already has the test RPM path")
    shutil.copyfile(args.rpm, package)
    result = {"rootfs_sha256": rootfs_sha, "rpm_sha256": rpm_sha, "commands": [],
              "verdict": "fail"}

    def rpm(*argv, expect_missing=False):
        command = ["chroot", str(root), "/usr/bin/rpm", *argv]
        check = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, timeout=90)
        result["commands"].append({"args": ["/usr/bin/rpm", *argv], "status": check.returncode,
                                   "output": check.stdout})
        if expect_missing:
            if check.returncode == 0 or "failed dependencies" not in check.stdout.lower() or "libc" not in check.stdout:
                raise ValueError("empty database did not reject the missing C runtime")
        else:
            check.check_returncode()
        return check.stdout.strip()

    try:
        rpm("--version")
        rpm("--showrc")
        rpm("-qf", "/lib/libc.so.6", "/lib/libgcc_s.so.1")
        if rpm("-qp", "--qf", "%{NAME} %{ARCH}", inside) != "roskva qemuarm64":
            raise ValueError("unexpected source RPM identity")
        result["requirements"] = rpm("-qp", "--requires", inside).splitlines()
        result["target_files"] = rpm("-qpl", inside).splitlines()
        empty_db = "/tmp/roskva-qualification-empty-rpmdb"
        empty_path = root / empty_db.lstrip("/")
        empty_path.mkdir()
        rpm("--dbpath", empty_db, "--initdb")
        rpm("--dbpath", empty_db, "--test", "-U", inside, expect_missing=True)
        shutil.rmtree(empty_path)
        rpm("--test", "-U", inside)
        rpm("-U", inside)
        if rpm("-qf", "--qf", "%{NAME} %{ARCH}", "/usr/bin/roskva-agent") != "roskva qemuarm64":
            raise ValueError("target database does not attribute the agent to the expected package")
        rpm("-V", "roskva")
        result["installed_agent_sha256"] = digest(agent)
        if result["installed_agent_sha256"] != args.agent_sha256:
            raise ValueError("installed executable differs from the supplied release")
        package.unlink()
        result["verdict"] = "pass"
    finally:
        (out / "transaction.json").write_text(json.dumps(result, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("root", "out", "rootfs-archive", "rpm"):
        parser.add_argument("--" + flag, type=Path, required=True)
    for flag in ("rootfs-sha256", "rpm-sha256", "agent-sha256"):
        parser.add_argument("--" + flag, required=True)
    run(parser.parse_args())
