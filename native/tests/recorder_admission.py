# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Check a compiled recorder_admission against bounded below/full/over-capacity expectations."""

import argparse
import json
from pathlib import Path
import subprocess


def check(rows):
    if [r["round"] for r in rows] != list(range(19)):
        raise AssertionError("missing or repeated trial")
    for row in rows:
        offered = row["offered"]
        admitted = row["admitted"]
        expected = min(512, offered)
        if not row["ordered_and_intact"] or admitted != expected or row["dropped"] != offered - expected:
            raise AssertionError(f"trial {row['round']}: {admitted} admissions and {row['dropped']} losses for {offered} offers")
        if sum(map(len, row["ordinals"])) != admitted:
            raise AssertionError("admission count disagrees with recorded ordinals")
        for source in row["ordinals"]:
            if sorted(set(source)) != source or not all(0 <= i < row["per_producer"] for i in source):
                raise AssertionError("duplicate, missing identity, or out-of-order completion")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("driver", type=Path)
    parser.add_argument("--raw", type=Path, help="new NDJSON evidence file")
    options = parser.parse_args()
    raw = subprocess.check_output([str(options.driver.resolve(strict=True))], timeout=30)
    if options.raw:
        with options.raw.open("xb") as capture:
            capture.write(raw)
    check([json.loads(line) for line in raw.splitlines()])
    print("PASS: two-producer admission, per-producer order, 512-slot saturation and reuse")
