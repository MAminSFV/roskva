# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Emit an anonymous GNU ld export map from a fingerprinted stock native rclcpp."""
import argparse
import hashlib
from pathlib import Path
import re
import subprocess

parser = argparse.ArgumentParser()
parser.add_argument("stock", type=Path)
parser.add_argument("output", type=Path)
parser.add_argument("--sha256", required=True)
args = parser.parse_args()
if hashlib.sha256(args.stock.read_bytes()).hexdigest() != args.sha256:
    raise SystemExit("stock ELF does not match the evidence input")
rows = subprocess.check_output(["nm", "-D", "--defined-only", "--format=posix", str(args.stock)], text=True)
names = sorted({row.split()[0] for row in rows.splitlines()})
if not names or not all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.$]*", name) for name in names):
    raise SystemExit("export map requires ordinary unversioned ELF names")
with args.output.open("x") as out:
    out.write("{\n  global:\n")
    for name in names:
        out.write(f'    "{name}";\n')
    out.write("  local: *;\n};\n")
