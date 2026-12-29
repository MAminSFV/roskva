# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Validate fresh LCOV reports and render a GitHub job summary without artifact storage."""
import html
from pathlib import Path
import sys


def line_counts(path):
    fields = {}
    for line in path.read_text().splitlines():
        key, _, value = line.partition(":")
        if key in ("SF", "LF", "LH"):
            if key in fields:
                raise ValueError(f"{path}: duplicate {key}")
            fields[key] = value
        elif line == "end_of_record":
            source = Path(fields["SF"]).resolve().relative_to(Path.cwd())
            # Empty Python packages can have a source record with no executable lines.
            if "LF" in fields or "LH" in fields:
                hits, lines = int(fields["LH"]), int(fields["LF"])
                if not 0 <= hits <= lines:
                    raise ValueError(f"{source}: inconsistent line counts")
                if lines:
                    yield source, hits, lines
            fields.clear()
    if fields:
        raise ValueError(f"{path}: incomplete LCOV record")


def summary(directory):
    totals, details = [], []
    for name in ("rust", "python", "recorder"):
        measured = covered = 0
        for path, hits, lines in line_counts(directory / f"{name}.lcov"):
            covered += hits
            measured += lines
            label = html.escape(str(path)).replace("|", "&#124;")
            details.append(f"| <code>{label}</code> | {hits}/{lines} | {hits / lines:.1%} |")
        if not covered:
            raise ValueError(f"{name}: expected a report with covered lines")
        totals.append(f"| {name} | {covered}/{measured} | {covered / measured:.1%} |")
    return "\n".join(["## Line coverage", "", "| Suite | Covered | Coverage |", "|---|---:|---:|",
                      *totals, "", "<details><summary>Coverage by file</summary>", "",
                      "| Source | Covered | Coverage |", "|---|---:|---:|", *details, "", "</details>"])


if __name__ == "__main__":
    print(summary(Path(sys.argv[1])))
