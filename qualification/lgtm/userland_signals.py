# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Run the external clock, robot-scope TLS or SROS2 fixture inside a pinned RoboStack userspace."""

import argparse
import hashlib
import json
from pathlib import Path
import platform
import runpy
import sys
from zipfile import ZipFile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trial", type=Path)
    parser.add_argument("suite", choices=("clock", "scopes", "export", "access", "ack"))
    parser.add_argument("domain", type=int, nargs="?")
    parser.add_argument("out", type=Path)
    parser.add_argument("--keystore", type=Path, help="externally provisioned SROS2 enclaves")
    args = parser.parse_args()
    if args.suite not in ("export", "ack") and args.domain is None:
        parser.error("the ROS fixture needs a first domain")
    trial = args.trial.resolve()
    product = trial / "product"
    archive = trial / "core.zip"
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    with ZipFile(archive) as sealed:
        members = [entry for entry in sealed.infolist() if not entry.is_dir()]
        for entry in members:
            if (product / entry.filename).read_bytes() != sealed.read(entry):
                raise ValueError(f"Installed file differs from archive: {entry.filename}")
    sys.path.insert(0, str(trial / "verification/decoder"))
    from rclpy.utilities import get_rmw_implementation_identifier

    fixture = {"clock": "clock/qualify.py", "scopes": "security/scopes.py", "export": "export_smoke.py",
               "access": "security/access.py", "ack": "outage/partial.py"}[args.suite]
    script = trial / "verification" / fixture
    identity = {"os": platform.freedesktop_os_release(), "libc": platform.libc_ver(),
                "kernel": platform.release(), "machine": platform.machine(), "python": sys.version,
                "rmw": get_rmw_implementation_identifier(), "verified_members": len(members),
                "archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest()}
    (out / "identity.json").write_text(json.dumps(identity, indent=2) + "\n")
    sys.path.insert(0, str(script.parent))
    sys.argv = [str(script), "--agent", str(product / "roskva-agent")]
    if args.suite == "export":
        sys.argv.extend(["--out", str(out / "gateway.json")])
    elif args.suite == "ack":
        sys.argv.extend(["--out", str(out / "case")])
    elif args.suite == "access":
        sys.argv.extend(["--product-root", str(product), "--domain", str(args.domain), "--discover-types",
                         "--out", str(out / "result.json")])
        if args.keystore:
            sys.argv.extend(["--keystore", str(args.keystore)])
    else:
        sys.argv.extend(["--product-root", str(product), "--first-domain", str(args.domain),
                         "--out", str(out / "case")])
    if args.suite == "clock":
        sys.argv.extend(["--reference-archive", str(archive)])
    runpy.run_path(str(script), run_name="__main__")


if __name__ == "__main__":
    main()
