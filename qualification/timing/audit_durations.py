# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Replay paired 100 Hz runs and locate duration outliers in the independent release grid."""
import argparse
import hashlib
import json
from pathlib import Path

from callable_audit import audit as audit_callable


def audit(directory):
    names = ("duration-limits.json", "callback/witness.json", "otlp-timer-spans.json")
    inputs = {name: (directory / name).read_bytes() for name in names}
    limits, witness, spans = (json.loads(inputs[name]) for name in names)
    measured = witness["rows"]
    grid = [*measured, *witness["outside_window_rows"]]
    durations = [end - start for _, start, end in grid]
    if "duration_boundary" in limits:
        if limits["duration_boundary"] != "callable":
            raise ValueError("unknown timing boundary")
        inputs["callback-edges.json"] = (directory / "callback-edges.json").read_bytes()
        probe = json.loads(inputs["callback-edges.json"])
        result = audit_callable(witness, probe, spans, limits["duration_tolerance_ns"], limits["clock_budget_ns"])
        durations = [row["python_duration_ns"] for row in result["rows"]]
    identities = {(s["process"], s["entity"]) for s in spans}
    if len(identities) != 1 or not grid or len(spans) != len(grid):
        raise ValueError(f"{directory}: expected a single complete timer series")
    differences, outliers = [], []
    for index, (span, (due, start, end)) in enumerate(zip(spans, grid, strict=True), 1):
        if (span["invocation"], span["runtime"], span["outcome"]) != (index, "rclpy", "ok"):
            raise ValueError(f"{directory}: timer span sequence differs at {index}")
        reference = durations[index - 1]
        excess = span["duration_ns"] - reference
        differences.append(excess)
        if abs(excess) > limits["duration_tolerance_ns"]:
            outliers.append({"invocation": index, "inside_window": index <= len(measured),
                             "witness_duration_ns": reference, "otlp_duration_ns": span["duration_ns"],
                             "otlp_minus_witness_ns": excess, "start_jitter_ns": start - due,
                             "release_to_finish_ns": end - due})
    return {"directory": directory.as_posix(),
            "input_sha256": {key: hashlib.sha256(data).hexdigest() for key, data in inputs.items()},
            "duration_tolerance_ns": limits["duration_tolerance_ns"], "matched": len(differences),
            "min_otlp_minus_witness_ns": min(differences), "max_otlp_minus_witness_ns": max(differences),
            "outliers": outliers}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("campaigns", nargs="+", type=Path, help="paired baseline/callback evidence directory")
    results = [audit(path) for path in parser.parse_args().campaigns]
    print(json.dumps({"campaigns": results, "matched": sum(r["matched"] for r in results),
                      "outliers": sum(len(r["outliers"]) for r in results)}, indent=2))
