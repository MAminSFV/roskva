# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Read-only health check for the signed Roskva APT repository."""
import argparse
from datetime import datetime, timedelta, timezone
from email.parser import Parser
from email.utils import format_datetime, parsedate_to_datetime
from hashlib import sha256
from pathlib import Path
import re
import subprocess
import tempfile


REPO = "https://maminsfv.github.io/roskva/apt"
KEY_SHA256 = "fbb66c6ad1692d1bf0a19fd20055c323b500ca3a11664de99300b71ec8ea26b3"


def download(name):
    return subprocess.check_output(["curl", "-qfsS", "--proto", "=https", "--max-time", "15",
                                    "--max-filesize", "1048576", "--retry", "1", f"{REPO}/{name}"])


def verified_release(read, suite):
    key = read("roskva.gpg")
    if sha256(key).hexdigest() != KEY_SHA256:
        raise ValueError("APT signing key does not match the trusted pin")
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        (root / "roskva.gpg").write_bytes(key)
        for name in ("InRelease", "Release", "Release.gpg"):
            (root / name).write_bytes(read(f"dists/{suite}/{name}"))

        def verify(*args):
            # Use stdout for the verified content. Some gpgv versions leave file output as .part.
            result = subprocess.run(
                ["gpgv", "--keyring", root / "roskva.gpg", "--status-fd", "2", *args],
                cwd=root, check=True, capture_output=True)
            status = result.stderr
            if b"[GNUPG:] VALIDSIG " not in status or re.search(rb"\[GNUPG:\] (EXPSIG|EXPKEYSIG|REVKEYSIG) ", status):
                raise ValueError("APT signature or signing key is invalid, expired or revoked")
            return result.stdout

        data = verify("--output", "-", "InRelease")
        verify("Release.gpg", "Release")
        if data != (root / "Release").read_bytes():
            raise ValueError("InRelease and Release differ")
        return data


def check(read, suite, now):
    release = Parser().parsestr(verified_release(read, suite).decode("ascii"))
    for name, expected in (("Origin", "Roskva"), ("Suite", suite), ("Codename", suite), ("Acquire-By-Hash", "yes")):
        if release.get_all(name) != [expected]:
            raise ValueError(f"Unexpected or missing {name}")

    def timestamp(name):
        value, = release.get_all(name, [])
        stamp = parsedate_to_datetime(value)
        if stamp.tzinfo != timezone.utc or format_datetime(stamp, usegmt=True) != value:
            raise ValueError(f"Invalid {name}")
        return stamp

    start, end = timestamp("Date"), timestamp("Valid-Until")
    if start > now + timedelta(seconds=10) or not timedelta(0) < end - start <= timedelta(days=30):
        raise ValueError("Invalid APT validity window")
    remaining = end - now
    if remaining <= timedelta(days=9):
        level = "expired" if remaining <= timedelta(0) else "critical" if remaining <= timedelta(days=7) else "renewal due"
        raise ValueError(f"{suite} metadata {level}. Valid until {end.isoformat()}. Re-sign and deploy the snapshot.")

    hashes, = release.get_all("SHA256", [])
    expected = {f"main/binary-{arch}/Packages{ext}" for arch in ("amd64", "arm64") for ext in ("", ".gz")}
    for row in hashes.strip().splitlines():
        digest, size, name = row.split()
        if name not in expected or not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError("Unexpected APT index entry")
        expected.remove(name)
        index = read(f"dists/{suite}/{Path(name).parent}/by-hash/SHA256/{digest}")
        if not index or str(len(index)) != size or sha256(index).hexdigest() != digest:
            raise ValueError(f"Invalid by-hash index for {name}")
    if expected:
        raise ValueError("Missing APT indexes")
    print(f"{suite} signatures and by-hash indexes verified. Valid until {end.isoformat()}.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=("rc", "stable"), default="rc")
    parser.add_argument("--snapshot", type=Path, help="Check a local snapshot instead of GitHub Pages")
    args = parser.parse_args()
    try:
        check((lambda name: (args.snapshot / name).read_bytes()) if args.snapshot else download,
              args.suite, datetime.now(timezone.utc))
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        raise SystemExit(f"::error title=APT repository health::{exc}")
