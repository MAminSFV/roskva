# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Assemble a native operator ZIP and Debian package from the same staged files."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import stat
import subprocess
import sys
import tempfile
import time
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

if __package__:
    from .inventory import AGENT, EXECUTABLES, LICENSE_FILES, RUNTIME_PATHS, copy_sources, profile_library, runtime_sources, verify_archive as check_zip
    from .versions import debian_version, version
    from .webdocs import render
else:
    from inventory import AGENT, EXECUTABLES, LICENSE_FILES, RUNTIME_PATHS, copy_sources, profile_library, runtime_sources, verify_archive as check_zip
    from versions import debian_version, version
    from webdocs import render

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "ros-lyrical-roskva-agent"


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def architecture():
    cpu = platform.machine()
    return {"x86_64": "amd64", "aarch64": "arm64"}.get(cpu, cpu)


def validate_binary(binary, system, arch):
    if system == "linux":
        with binary.open("rb") as stream:
            header = stream.read(20)
        machine = int.from_bytes(header[18:20], "little")
        if header[:6] != b"\x7fELF\x02\x01" or {62: "amd64", 183: "arm64"}.get(machine) != arch:
            raise ValueError("expected a native Linux amd64 or arm64 release build")
    if subprocess.check_output([binary, "--version"], text=True).strip() != version():
        raise ValueError("release binary version differs from Cargo.toml")
    # The pre-rename agent reports the same RC version but reads different settings.
    if not subprocess.check_output([binary, "--help"], text=True).startswith(AGENT + " "):
        raise ValueError(f"expected a {AGENT} binary")
    library = binary.with_name(profile_library(system))
    if library.is_symlink() or not library.is_file():
        raise ValueError(f"expected a native {library.name} alongside {AGENT}")
    # Check in an isolated interpreter. A library with the wrong architecture,
    # missing symbol or incompatible ABI must never make it into a native build.
    subprocess.run([sys.executable, "-I", "-c",
                    "import ctypes, sys; lib = ctypes.CDLL(sys.argv[1]); "
                    "sys.exit(lib.roskva_profile_abi() != 2)", library.resolve()], check=True)


def stage(folder, binary, metadata):
    files = runtime_sources(ROOT)
    files[AGENT] = binary
    library = profile_library(metadata.get("system"))
    files[library] = binary.with_name(library)
    copy_sources(folder, files, runtime=True)
    checksums = {name: digest(folder / name) for name in sorted(files)}
    page = folder / "GETTING_STARTED.html"
    page.write_bytes(render())
    page.chmod(0o644)
    checksums[page.name] = digest(page)
    manifest = {**metadata, "sha256": checksums}
    (folder / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    return manifest


def write_zip(target, entries, epoch):
    stamp = time.gmtime(max(epoch, 315532800))[:6]
    with ZipFile(target, "w") as output:
        for name, content in entries:
            info = ZipInfo(name, stamp)
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | (0o755 if name in EXECUTABLES else 0o644)) << 16
            output.writestr(info, content, compress_type=ZIP_DEFLATED)


def archive(folder, target, manifest, epoch):
    entries = ((name, (folder / name).read_bytes()) for name in [*sorted(manifest["sha256"]), "manifest.json"])
    write_zip(target, entries, epoch)
    verify_archive(target, manifest)


def work_kit(target, packages, epoch):
    if sorted(p.suffix for p in packages) != [".deb", ".zip"]:
        raise ValueError("work kit requires one runtime ZIP and one Debian package")
    sources = {p.name: p for p in packages}
    sources.update({name: ROOT / name for name in (*LICENSE_FILES, "GETTING_STARTED.md")})
    files = {name: source.read_bytes() for name, source in sources.items()}
    files["GETTING_STARTED.html"] = render()
    files = dict(sorted(files.items()))
    hashes = "".join(f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in files.items())
    files["SHA256SUMS"] = hashes.encode()
    write_zip(target, files.items(), epoch)
    with ZipFile(target) as kit:
        if kit.namelist() != list(files) or any(kit.read(name) != data for name, data in files.items()):
            raise ValueError("work kit failed verification")


def verify_archive(path, manifest):
    library = profile_library(manifest.get("system"))
    if set(manifest["sha256"]) != {*RUNTIME_PATHS, AGENT, library, "GETTING_STARTED.html"}:
        raise ValueError("unexpected runtime contents")
    check_zip(path, manifest)


def debian(root, destination, arch, epoch):
    if subprocess.check_output(["dpkg", "--print-architecture"], text=True).strip() != arch:
        raise ValueError("dpkg architecture differs from the build")
    (root / "usr/bin").mkdir()
    for name in sorted(EXECUTABLES):
        (root / "usr/bin" / name).symlink_to("../lib/roskva/" + name)
    docs = root / "usr/share/doc" / PACKAGE
    docs.mkdir(parents=True)
    payload = root / "usr/lib/roskva"
    (docs / "copyright").write_bytes(b"\n".join(
        (payload / name).read_bytes() for name in LICENSE_FILES))
    (root / "DEBIAN").mkdir()
    # Remove only bytecode associated with this package, including files
    # created during an administrator's diagnostic run.
    prerm = root / "DEBIAN/prerm"
    prerm.write_text(f"#!/bin/sh\nset -e\npy3clean -p {PACKAGE}\n")
    (root / "DEBIAN/control").write_text(f"""Package: {PACKAGE}
Version: {debian_version(version())}
Architecture: {arch}
Maintainer: M. Amin Safavi <39574137+MAminSFV@users.noreply.github.com>
Section: utils
Priority: optional
Depends: libc6 (>= 2.43), libgcc-s1, python3, ros-lyrical-rclpy, ros-lyrical-ros2launch
Description: Local ROS 2 graph observation and opt-in Python callback tracing
 Exports metrics, logs and traces to an OTLP HTTP collector.
""")
    for path in [root, *root.rglob("*")]:
        if not path.is_symlink():
            if path.is_dir():
                path.chmod(0o755)
            elif path == prerm:
                path.chmod(0o755)
            elif path.name not in EXECUTABLES:
                path.chmod(0o644)
        os.utime(path, (epoch, epoch), follow_symlinks=False)
    subprocess.run(["dpkg-deb", "--build", "--root-owner-group", "--threads-max=1", root, destination],
                   env={**os.environ, "SOURCE_DATE_EPOCH": str(epoch)}, check=True)


def metadata(system, arch):
    epoch = int(os.environ.get("SOURCE_DATE_EPOCH", "315532800"))
    revision = os.environ.get("ROSKVA_BUILD_REVISION")
    return {"version": version(), "system": system, "arch": arch, "ros_distro": "lyrical",
            "distribution": "runtime", "qualification": "candidate",
            "revision": revision or "local-workspace", "source_date_epoch": epoch,
            "cargo_lock_sha256": digest(ROOT / "Cargo.lock")}


def build(output, *, deb=False, zip_file=True, binary=None, kit=False):
    if kit:
        deb = zip_file = True
    arch, system = architecture(), platform.system().lower()
    binary = binary or Path(os.environ.get("CARGO_TARGET_DIR", ROOT / "target")) / "release" / AGENT
    binary = binary.resolve()
    validate_binary(binary, system, arch)
    manifest_fields = metadata(system, arch)
    epoch = manifest_fields["source_date_epoch"]
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output) as staging:
        temp = Path(staging)
        root = temp / "root"
        folder = root / "usr/lib/roskva"
        manifest = stage(folder, binary, manifest_fields)
        products = []
        if zip_file:
            path = temp / f"roskva-runtime-{version()}-{system}-{arch}.zip"
            archive(folder, path, manifest, epoch)
            products.append(path)
        if deb:
            path = temp / f"{PACKAGE}_{debian_version(version())}_{arch}.deb"
            debian(root, path, arch, epoch)
            products.append(path)
        if kit:
            path = temp / f"roskva-work-kit-{version()}-{system}-{arch}.zip"
            work_kit(path, products, epoch)
            products.append(path)
        for path in products:
            print(path.replace(output / path.name))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--binary", type=Path)
    parser.add_argument("--deb", action="store_true")
    parser.add_argument("--kit", action="store_true", help="include both packages, guide and local dashboard")
    args = parser.parse_args()
    build(args.output, deb=args.deb, binary=args.binary, kit=args.kit)
