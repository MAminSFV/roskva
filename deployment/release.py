# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Build and verify native packages from committed source in disposable containers."""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import tomllib
from zipfile import ZipFile

from inventory import RELEASE_INPUTS as INPUTS, profile_library
from runtime import ROOT, AGENT, PACKAGE, architecture, digest
from versions import debian_version, version

IMAGES = json.loads((ROOT / "deployment/release-images.json").read_bytes())


def run(*args, **kwargs):
    subprocess.run(args, check=True, **kwargs)


def read(*args):
    return subprocess.check_output(args, text=True).strip()


def preflight():
    if read("git", "status", "--porcelain", "--untracked-files=normal"):
        raise SystemExit("Release builds require a clean checkout. Use just package for local edits.")
    revision = read("git", "rev-parse", "HEAD")
    if os.environ.get("GITHUB_SHA", revision) != revision:
        raise SystemExit("checkout differs from the workflow revision")
    if os.environ.get("GITHUB_REF_TYPE") == "tag" and os.environ.get("GITHUB_REF_NAME") != "v" + version():
        raise SystemExit("release tag must equal v + Cargo.toml version")
    if not all(re.fullmatch(r"[^ ]+@sha256:[0-9a-f]{64}", value) for value in IMAGES.values()):
        raise SystemExit("all release images require digest pins")
    return revision, read("git", "show", "-s", "--format=%ct", revision)


def build(work, revision, epoch):
    source, products = work / "src", work / "products"
    source.mkdir(parents=True)
    products.mkdir()
    tar = work / "source.tar"
    run("git", "archive", "-o", tar, revision, "--", *INPUTS)
    run("tar", "-xf", tar, "-C", source)
    mounts = ["--rm", "--user", f"{os.getuid()}:{os.getgid()}", "-v", f"{source}:/src:ro",
              "-v", f"{work}:/out", "-w", "/src", "-e", f"SOURCE_DATE_EPOCH={epoch}"]
    channel = tomllib.loads((source / "rust-toolchain.toml").read_text())["toolchain"]["channel"]
    run("docker", "run", *mounts, "-e", f"RUSTUP_TOOLCHAIN={channel}",
        "-e", "CARGO_HOME=/tmp/cargo", "-e", "CARGO_TARGET_DIR=/tmp/target",
        IMAGES["builder"], "sh", "-ec",
        "rustc -Vv > /out/rustc.txt; cargo build --locked --release -j2; "
        "cargo run --locked --release -j2 --example grafana -- --check; "
        f"cp /tmp/target/release/{AGENT} /tmp/target/release/{profile_library('linux')} /out/")
    rustc = (work / "rustc.txt").read_text()
    if not rustc.startswith(f"rustc {channel} "):
        raise SystemExit("release builder differs from rust-toolchain.toml")
    run("docker", "run", *mounts, "--network", "none", "--entrypoint", "python3",
        "-e", f"ROSKVA_BUILD_REVISION={revision}", IMAGES["ros"], "deployment/runtime.py",
        "--binary", "/out/" + AGENT, "--output", "/out/products", "--kit")
    return products


def compare(first, second, arch):
    release = version()
    expected = {f"roskva-runtime-{release}-linux-{arch}.zip",
                f"roskva-work-kit-{release}-linux-{arch}.zip",
                f"{PACKAGE}_{debian_version(release)}_{arch}.deb"}
    for folder in (first, second):
        if {path.name for path in folder.iterdir()} != expected:
            raise ValueError("incomplete or unexpected release package set")
    for name in sorted(expected):
        if digest(first / name) != digest(second / name):
            raise ValueError(f"independent package builds differ for {name}")


def smoke(work, products, arch):
    source = work / "src"
    archive, = products.glob("roskva-runtime-*.zip")
    folder = work / "installed"
    with ZipFile(archive) as zipped:
        zipped.extractall(folder)
        for name in [AGENT, "roskva"]:
            if (zipped.getinfo(name).external_attr >> 16) & 0o111 != 0o111:
                raise ValueError(f"missing execute permission on {name}")
            (folder / name).chmod(0o755)
    run("docker", "run", "--rm", "--network", "none", "-v", f"{folder}:/runtime:ro",
        "-v", f"{source}:/src:ro", IMAGES["ros"], "bash", "-ec",
        "/runtime/roskva guide > /dev/null && /runtime/roskva doctor --strict --launch && "
        "python3 -I -B /src/qualification/profile_abi.py /runtime && "
        "python3 /src/qualification/recovery_smoke.py --agent /runtime/roskva-agent")
    # Install the exact package for distribution in a fresh, offline ROS environment.
    deb, = products.glob("*.deb")
    run("docker", "run", "--rm", "--network", "none", "-v", f"{folder}:/runtime:ro",
        "-v", f"{source}:/src:ro", "-v", f"{deb}:/tmp/agent.deb:ro",
        IMAGES["ros"], "bash", "-ec",
        f'test "$(dpkg --print-architecture)" = "{arch}"; dpkg -i /tmp/agent.deb; '
        f'test "$(dpkg-query -W -f=\'${{Version}}\' {PACKAGE})" = "{debian_version(version())}"; '
        "test -s /usr/share/doc/ros-lyrical-roskva-agent/copyright; "
        "diff -r /runtime /usr/lib/roskva; "
        "python3 -I -B /src/qualification/profile_abi.py /usr/lib/roskva; "
        f'test "$(roskva --version)" = "{version()}"; '
        "roskva doctor --strict --launch; "
        "roskva guide > /dev/null; roskva preview --seconds 1; "
        "python3 /src/qualification/export_smoke.py --agent /usr/bin/roskva-agent --out /tmp/export.json; "
        "dpkg -r ros-lyrical-roskva-agent; test ! -e /usr/bin/roskva; "
        "test ! -e /usr/bin/roskva-agent; test ! -e /usr/lib/roskva")


def inventory(work, products, name):
    # Include the locked Rust dependency graph with the native executable.
    shutil.copyfile(work / "src/Cargo.lock", work / "installed/Cargo.lock")
    path = products / f"{name}-runtime.spdx.json"
    with path.open("wb") as output:
        run("docker", "run", "--rm", "--network", "none", "-e", "SYFT_CHECK_FOR_APP_UPDATE=false",
            "-v", f"{work / 'installed'}:/input:ro", IMAGES["syft"], "scan", "dir:/input",
            "--source-name", "roskva-runtime", "--source-version", version(),
            "-o", "spdx-json", stdout=output)
    packages = json.loads(path.read_bytes())["packages"]
    if not any(item["name"] == "reqwest" for item in packages):
        raise ValueError("SBOM lacks reqwest")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    os.chdir(ROOT)
    revision, epoch = preflight()
    arch = architecture()
    if arch not in ("arm64", "amd64"):
        parser.error("use an ARM64 or AMD64 Docker host")
    name = f"roskva-{version()}-linux-{arch}"
    base = ROOT / "dist" / "release"
    base.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=base) as temp:
        work = Path(temp) / "first"
        products = build(work, revision, epoch)
        compare(products, build(Path(temp) / "second", revision, epoch), arch)
        print("Independent runtime ZIP, work kit and Debian builds are byte-identical", flush=True)
        smoke(work, products, arch)
        inventory(work, products, name)
        record = {"version": version(), "revision": revision, "arch": arch, "epoch": int(epoch),
                  "inputs": IMAGES, "rustc": (work / "rustc.txt").read_text(),
                  "cargo_lock_sha256": digest(work / "src/Cargo.lock"),
                  "agent_sha256": digest(work / AGENT), "independent_rebuild": True}
        (products / f"{name}-provenance.json").write_text(json.dumps(record, indent=2) + "\n")
        sums = "".join(f"{digest(path)}  {path.name}\n" for path in sorted(products.iterdir()))
        (products / "SHA256SUMS").write_text(sums)
        output = base / arch
        if output.exists():
            output.rename(Path(temp) / "previous")
        products.rename(output)
        print(f"Verified packages in {output}")


if __name__ == "__main__":
    main()
