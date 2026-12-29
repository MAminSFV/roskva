# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Translate the Cargo release identity at distribution boundaries."""
import argparse
from pathlib import Path
import re
import tomllib

ROOT = Path(__file__).resolve().parents[1]
NUMBER = r"(?:0|[1-9][0-9]*)"
BASE = rf"{NUMBER}\.{NUMBER}\.{NUMBER}"
POSITIVE = r"[1-9][0-9]*"
CARGO = re.compile(rf"{BASE}(?:-rc\.{POSITIVE})?")
DEBIAN = rf"{BASE}(?:~rc\.{POSITIVE})?-{POSITIVE}"


def validate(value):
    if not CARGO.fullmatch(value):
        raise ValueError("expected X.Y.Z or X.Y.Z-rc.N with a positive RC number")
    return value


def version():
    return validate(tomllib.loads((ROOT / "Cargo.toml").read_text())["package"]["version"])


def python_version(value):
    return validate(value).replace("-rc.", "rc")


def debian_version(value):
    return validate(value).replace("-rc.", "~rc.") + "-1"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("format", choices=("cargo", "python", "debian", "tag"))
    args = parser.parse_args()
    release = version()
    print({"cargo": release, "python": python_version(release),
           "debian": debian_version(release), "tag": "v" + release}[args.format])
