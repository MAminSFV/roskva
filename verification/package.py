# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Assemble the full qualification kit or the independent clock and scope qualification kit."""
import argparse
import hashlib
import json
import os
import platform
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deployment"))
from inventory import SIGNAL_TESTS, copy_sources, profile_library, qualification_sources, sources, verify_archive

TARGETS = {
    "x86_64-apple-darwin": ("darwin", "x86_64"),
    "x86_64-unknown-linux-gnu": ("linux", "x86_64"),
    "aarch64-unknown-linux-gnu": ("linux", "aarch64"),
    "armv7-unknown-linux-gnueabihf": ("linux", "armv7hf"),
    "x86_64-pc-windows-gnu": ("windows", "x86_64-gnu"),
    "x86_64-pc-windows-msvc": ("windows", "amd64"),
}


def source_members():
    for name, source in qualification_sources(ROOT).items():
        yield source, name


def stage_source(output):
    copy_sources(output, qualification_sources(ROOT))


def build(output, target, native_target=None, with_client_service_provider=False):
    root = Path(__file__).resolve().parents[1]
    release_target = target or native_target
    os_name, arch = (TARGETS[release_target] if release_target else
                     (platform.system().lower(), platform.machine().lower()))
    name = "roskva-agent.exe" if os_name == "windows" else "roskva-agent"
    target_dir = Path(os.environ.get("CARGO_TARGET_DIR", root / "target"))
    binary = target_dir / (target or "") / "release" / name
    library = profile_library(os_name)
    files = [(binary, name), (binary.with_name(library), library), *source_members()]
    destination = output / f"roskva-{os_name}-{arch}.zip"
    metadata = {"distribution": "qualification-kit", "system": os_name, "arch": arch, "rust_target": release_target,
                "ros_distro": "lyrical", "qualification": "candidate"}
    if not with_client_service_provider:
        write_archive(destination, files, metadata)
        return
    if (native_target not in ("x86_64-unknown-linux-gnu", "aarch64-unknown-linux-gnu") or
            (platform.system(), platform.machine()) != ("Linux", arch)):
        raise ValueError("client service provider requires a native Linux AMD64 or ARM64 ROS build")
    with tempfile.TemporaryDirectory() as temporary:
        subprocess.run(["cmake", "-S", str(root / "native/client_service_provider"), "-B", temporary,
                        "-DCMAKE_BUILD_TYPE=Release", "-DCMAKE_SKIP_RPATH=ON"], check=True)
        subprocess.run(["cmake", "--build", temporary], check=True)
        library = Path(temporary) / "libroskva_client_service.so"
        abi_paths = (Path(temporary) / "client-service-abi.txt").read_text().splitlines()
        metadata["client_service_abi"] = {
            soname: hashlib.sha256(Path(path).read_bytes()).hexdigest()
            for soname, path in zip(("librcl.so", "librmw_implementation.so"), abi_paths, strict=True)
        }
        files.append((library, "launch/" + library.name))
        write_archive(destination, files, metadata)


def build_signal_tests(output):
    files = [(source, name) for name, source in sources(ROOT, SIGNAL_TESTS).items()]
    write_archive(output / "roskva-clock-scope-tests.zip", files,
                  {"ros_distro": "lyrical", "suites": ["clock", "scopes"]})


def write_archive(destination, files, metadata):
    destination.parent.mkdir(parents=True, exist_ok=True)
    checksums = {}
    # Staging creates fresh file timestamps. Pin every ZIP entry, including the generated manifest.
    epoch = int(os.environ.get("SOURCE_DATE_EPOCH", "315532800"))
    stamp = time.gmtime(max(epoch, 315532800))[:6]
    def entry(name, executable=False):
        # Git records executability. The checkout's umask must not affect ZIP permissions.
        info = ZipInfo(name, stamp)
        info.create_system = 3
        info.external_attr = (stat.S_IFREG | (0o755 if executable else 0o644)) << 16
        return info

    with tempfile.TemporaryDirectory(dir=destination.parent) as staging:
        candidate = Path(staging) / destination.name
        with ZipFile(candidate, "w", ZIP_DEFLATED) as archive:
            for path, member in files:
                if member in checksums or member == "manifest.json" or path.is_symlink() or not path.is_file():
                    raise ValueError(f"invalid or duplicate archive member: {member}")
                data = path.read_bytes()
                checksums[member] = hashlib.sha256(data).hexdigest()
                info = entry(member, path.stat().st_mode & stat.S_IXUSR)
                archive.writestr(info, data, compress_type=ZIP_DEFLATED)
            manifest = {**metadata, "sha256": checksums}
            archive.writestr(entry("manifest.json"), json.dumps(manifest, indent=2),
                             compress_type=ZIP_DEFLATED)
        verify_archive(candidate, manifest)
        candidate.replace(destination)
    print(destination)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--target", choices=sorted(TARGETS), help="package the matching Cargo cross-target release directory")
    mode.add_argument("--native-target", choices=sorted(TARGETS),
                      help="record the native Rust build triple and package target/release")
    mode.add_argument("--signal-tests", action="store_true", help="package the standalone clock and scope tests")
    mode.add_argument("--stage-source", action="store_true", help="stage the qualification sources in a new directory")
    parser.add_argument("--with-client-service-provider", action="store_true",
                        help="build and include the opt-in client provider in a native Lyrical Linux archive")
    args = parser.parse_args()
    if args.stage_source:
        if args.with_client_service_provider:
            parser.error("build the provider after staging the source")
        stage_source(args.output)
    elif args.signal_tests:
        if args.with_client_service_provider:
            parser.error("the client service provider belongs in the product archive")
        build_signal_tests(args.output)
    else:
        build(args.output, args.target, args.native_target, args.with_client_service_provider)
