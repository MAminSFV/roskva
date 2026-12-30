# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Stage a signed, static APT snapshot. No publication or private key generation."""
import argparse
from datetime import datetime, timedelta, timezone
from email.parser import Parser
from email.utils import format_datetime
import gzip
from hashlib import sha256
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from runtime import PACKAGE, ROOT, digest
from versions import DEBIAN

ARCHES = ("amd64", "arm64")
FILENAME = re.compile(rf"{PACKAGE}_({DEBIAN})_(amd64|arm64)\.deb")


def package_records(inputs, root):
    """Copy only checksummed, matching architecture pairs from verified release folders."""
    records = {arch: {} for arch in ARCHES}
    pool = root / "pool/main"
    pool.mkdir(parents=True)
    for folder in inputs:
        sums = (folder / "SHA256SUMS").read_text().splitlines()
        for source in sorted(folder.glob("*.deb")):
            match = FILENAME.fullmatch(source.name)
            if not match or source.is_symlink() or not source.is_file():
                raise ValueError(f"unexpected Debian input: {source.name}")
            version, arch = match.groups()
            if version in records[arch]:
                raise ValueError(f"duplicate package: {source.name}")
            target = pool / source.name
            shutil.copyfile(source, target)
            checksum = digest(target)
            if not any(line in (f"{checksum}  {source.name}", f"{checksum}  ./{source.name}") for line in sums):
                raise ValueError(f"missing or incorrect checksum: {source.name}")
            control = subprocess.check_output(["dpkg-deb", "--field", target], text=True)
            fields = Parser().parsestr(control)
            for key, value in (("Package", PACKAGE), ("Version", version), ("Architecture", arch)):
                if fields.get_all(key) != [value]:
                    raise ValueError(f"{key} mismatch: {source.name}")
            if any(key in fields for key in ("Filename", "Size", "SHA256")):
                raise ValueError("unexpected index metadata in package control")
            records[arch][version] = (
                f"{control.rstrip()}\nFilename: pool/main/{target.name}\n"
                f"Size: {target.stat().st_size}\nSHA256: {checksum}\n\n"
            )
    if not records["amd64"] or records["amd64"].keys() != records["arm64"].keys():
        raise ValueError("every version requires both amd64 and arm64 packages")
    return records


def suite_name(version):
    return "rc" if "~rc." in version else "stable"


def index_data(records, channel, versions=None):
    if versions is None:
        versions = records.keys()
    return "".join(records[v] for v in sorted(versions) if suite_name(v) == channel).encode()


def write_by_hash(directory, data):
    # Pages publishes regular files. A new canonical index must not mutate a cached one.
    checksum = sha256(data).hexdigest()
    folder = directory / "by-hash/SHA256"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / checksum).write_bytes(data)
    return checksum


def write_indexes(root, records, channel):
    suite = root / "dists" / channel
    now = datetime.now(timezone.utc)
    release = [
        "Origin: Roskva", "Label: Roskva", f"Suite: {channel}", f"Codename: {channel}",
        f"Date: {format_datetime(now, usegmt=True)}",
        f"Valid-Until: {format_datetime(now + timedelta(days=30), usegmt=True)}",
        "Architectures: " + " ".join(ARCHES), "Components: main", "Acquire-By-Hash: yes", "SHA256:",
    ]
    for arch in ARCHES:
        directory = suite / "main" / f"binary-{arch}"
        directory.mkdir(parents=True)
        data = index_data(records[arch], channel)
        for name, content in (("Packages", data), ("Packages.gz", gzip.compress(data, mtime=0))):
            path = directory / name
            path.write_bytes(content)
            checksum = write_by_hash(directory, content)
            release.append(f" {checksum} {len(content)} {path.relative_to(suite)}")
    (suite / "Release").write_text("\n".join(release) + "\n")
    return suite


def previous_versions(previous, root):
    """Require every previously published package to remain available byte for byte."""
    pool = previous / "pool/main"
    if pool.resolve() != pool or not pool.is_dir():
        raise ValueError("missing or unsafe previous package pool")
    versions = {arch: set() for arch in ARCHES}
    for old in pool.glob("*.deb"):
        match = FILENAME.fullmatch(old.name)
        if not match or old.is_symlink() or not old.is_file():
            raise ValueError(f"unexpected previous package: {old.name}")
        new = root / "pool/main" / old.name
        if not new.is_file() or digest(old) != digest(new):
            raise ValueError(f"missing or changed published package: {old.name}")
        version, arch = match.groups()
        versions[arch].add(version)
    if not versions["amd64"] or versions["amd64"] != versions["arm64"]:
        raise ValueError("incomplete previous package pairs")
    return versions["amd64"]


def retain_indexes(previous, root, records):
    """Keep only the canonical indexes from a previously verified local snapshot."""
    previous = previous.resolve(strict=True)
    versions = previous_versions(previous, root)
    channels = {suite_name(v) for v in versions}
    if {p.name for p in (previous / "dists").iterdir()} != channels:
        raise ValueError("previous suites do not match the package pool")
    for channel in channels:
        suite = previous / "dists" / channel
        release = suite / "Release"
        if release.resolve() != release or not release.is_file():
            raise ValueError(f"missing or unsafe previous Release: {channel}")
        hashes, = Parser().parsestr(release.read_text()).get_all("SHA256", [])
        rows = {tuple(line.split()) for line in hashes.strip().splitlines()}
        for arch in ARCHES:
            directory = Path("main") / f"binary-{arch}"
            expected = index_data(records[arch], channel, versions)
            for name in ("Packages", "Packages.gz"):
                path = suite / directory / name
                if path.resolve() != path or not path.is_file():
                    raise ValueError(f"missing or unsafe previous index: {path}")
                content = path.read_bytes()
                row = (sha256(content).hexdigest(), str(len(content)), str(directory / name))
                if row not in rows or (gzip.decompress(content) if name.endswith(".gz") else content) != expected:
                    raise ValueError(f"previous index mismatch: {path}")
                write_by_hash(root / "dists" / channel / directory, content)


def sign(root, suite, fingerprint):
    if not re.fullmatch(r"[a-fA-F0-9]{40}", fingerprint):
        raise ValueError("supply the full 40-hex primary signing key fingerprint")
    keyring = root / "roskva.gpg"
    gpg = ["gpg", "--batch", "--no-options"]
    if not keyring.exists():
        subprocess.run([*gpg, "--output", keyring, "--export-options", "export-minimal",
                        "--export", fingerprint], check=True)
    signer = [*gpg, "--local-user", fingerprint, "--digest-algo", "SHA256", "--armor"]
    release = suite / "Release"
    for name, mode in (("InRelease", "--clearsign"), ("Release.gpg", "--detach-sign")):
        signature = suite / name
        subprocess.run([*signer, "--output", signature, mode, release], check=True)
        args = [signature] if name == "InRelease" else [signature, release]
        subprocess.run(["gpgv", "--keyring", keyring.resolve(), *args], check=True)


def build(inputs, output, fingerprint, previous=()):
    if output.exists():
        raise FileExistsError(f"use a fresh snapshot path: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        root = Path(temp) / "repo"
        records = package_records(inputs, root)
        suites = [write_indexes(root, records, c) for c in sorted({suite_name(v) for v in records["amd64"]})]
        for snapshot in previous:
            retain_indexes(snapshot, root, records)
        for suite in suites:
            sign(root, suite, fingerprint)
        for name in ("install.sh", "index.html"):
            shutil.copyfile(Path(__file__).with_name(name), root / name)
        for name in ("LICENSE", "NOTICE"):
            shutil.copyfile(ROOT / name, root / name)
        (root / ".nojekyll").touch()
        for path in [root, *root.rglob("*")]:
            path.chmod(0o755 if path.is_dir() else 0o644)
        root.rename(output)
    for name in ("roskva.gpg", "install.sh"):
        print(f"{digest(output / name)}  {name}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--packages", type=Path, required=True, action="append",
                        help="directory with reviewed .debs and SHA256SUMS, repeat to retain older versions")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--previous", type=Path, action="append", default=[],
                        help="verified prior snapshot root, repeat for the last two distinct index generations")
    parser.add_argument("--fingerprint", required=True)
    args = parser.parse_args()
    build(args.packages, args.output, args.fingerprint, args.previous)
