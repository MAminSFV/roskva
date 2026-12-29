# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Check minimal Roskva ZIPs with and without a signed-reader module against a target rootfs."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import zipfile


MODULE = "observer/secure_readers.py"
FILES = Path(__file__).resolve().parent / "meta-roskva/recipes-ros2/roskva/files"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def variant(archive, out, module, *, declared, present, wrong_hash=False):
    with zipfile.ZipFile(archive) as source, zipfile.ZipFile(out, "w") as target:
        manifest = json.loads(source.read("manifest.json"))
        assert MODULE not in source.namelist() and MODULE not in manifest["sha256"]
        if declared:
            manifest["sha256"][MODULE] = "0" * 64 if wrong_hash else digest(module)
        for entry in source.infolist():
            data = json.dumps(manifest).encode() if entry.filename == "manifest.json" else source.read(entry)
            target.writestr(entry, data)
        if present:
            target.writestr(zipfile.ZipInfo(MODULE), module)


def run(args):
    module = args.module.read_bytes()
    results = {}
    with tempfile.TemporaryDirectory() as scratch:
        root = Path(scratch)
        cases = [
            ("minimal", None, ""),
            ("declared", {"declared": True, "present": True}, ""),
            ("missing", {"declared": True, "present": False}, "must match the release manifest"),
            ("undeclared", {"declared": False, "present": True}, "must match the release manifest"),
            ("wrong_digest", {"declared": True, "present": True, "wrong_hash": True}, "member checksum mismatch"),
        ]
        if args.secured_archive:
            assert args.secured_sha256 and digest(args.secured_archive.read_bytes()) == args.secured_sha256
            cases.append(("issued_secured_release", None, ""))
        for case, options, expected in cases:
            archive = args.archive
            if case == "issued_secured_release":
                archive = args.secured_archive
            elif options:
                archive = root / (case + ".zip")
                variant(args.archive, archive, module, **options)
            staged, installed = root / (case + "-stage"), root / (case + "-install")
            tool = [sys.executable, str(FILES / "stage_release.py")]
            identity = digest(archive.read_bytes())
            result = subprocess.run(tool + ["stage", "--archive", str(archive), "--sha256", identity,
                                    "--arch", "aarch64", "--out", str(staged)], capture_output=True, text=True)
            report = {"archive_sha256": identity, "stage_exit": result.returncode}
            results[case] = report
            if expected:
                assert result.returncode and expected in result.stderr and not staged.exists(), case
                report["cause"] = result.stderr.splitlines()[-1]
                continue
            result.check_returncode()
            install = tool + ["install", "--stage", str(staged), "--dest", str(installed), "--root", str(args.rootfs),
                              "--libdir", "/usr/lib", "--base-libdir", "/lib", "--bindir", "/usr/bin",
                              "--libexecdir", "/usr/libexec", "--observer-wrapper", str(FILES / "observer.sh.in"),
                              "--observer"]
            installed_result = subprocess.run(install, capture_output=True, text=True, check=True)
            payload = installed / "usr/libexec/roskva" / MODULE
            assert payload.exists() == (case in ("declared", "issued_secured_release"))
            report["installed_module_sha256"] = digest(payload.read_bytes()) if payload.exists() else None
            report["agent_sha256"] = digest((installed / "usr/bin/roskva-agent").read_bytes())
            report["abi"] = json.loads(installed_result.stdout)
            if payload.exists():
                assert report["installed_module_sha256"] == digest(module)
                (staged / MODULE).write_bytes(b"# deliberately altered after staging\n")
                rejected = subprocess.run(install, capture_output=True, text=True)
                assert rejected.returncode and "staged member changed" in rejected.stderr
                report["altered_staged_module_exit"] = rejected.returncode
    return {"release_input_sha256": digest(args.archive.read_bytes()), "observer_source_sha256": digest(module),
            "implementation_sha256": digest((FILES / "stage_release.py").read_bytes()),
            "reference": "Minimal and optional secured ZIPs are supplied by the caller. Other cases use generated variants. No ROS runtime in these checks.",
            "cases": results}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("archive", "rootfs", "module", "out"):
        parser.add_argument("--" + key, type=Path, required=True)
    parser.add_argument("--secured-archive", type=Path)
    parser.add_argument("--secured-sha256")
    args = parser.parse_args()
    args.out.write_text(json.dumps(run(args), indent=2) + "\n")
