# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Report wheel deadlines even when a separate measurement invalidates a V5 trial."""
import argparse
import json
from pathlib import Path

from bench import score
from target_score import parse, require, score_campaign, witness_identity


def wheel_totals(directory):
    report = score_campaign(directory)
    require(report == parse(directory / "score.json"), "independent replay differs from retained score")
    manifest = parse(directory / "manifest.json")
    plan = parse(directory / "plan.json")
    limits = parse(directory / "wheel-limits.json")
    results = {**report["ordinary_controls"], **report["cases"]}
    trials = {}
    unavailable = {}
    for name, result in results.items():
        timing = result.get("timing")
        issues = result.get("workload_issues", result.get("issues", []))
        if timing is None:
            # Only supplement a case whose wheel can be tied to its ordinary control.
            try:
                require(name in report["cases"], "ordinary timing unavailable")
                path = directory / name
                require(not (path / "error.json").exists(), "case acquisition failed")
                rep, regime, mode = name.split("-")
                case = parse(path / "case.json")
                require((case["scope"], case["mode"], case["regime"]) == (name, mode, regime),
                        "case identity differs")
                witness = parse(path / "witness.json")
                control = report["ordinary_controls"][rep + "-ordinary"]
                require(witness_identity(witness, plan, manifest) == control["identity"]
                        and case["exe_before"]["wheel"] == control["exe_sha256"]
                        and parse(path / "exe-after.json")["wheel"] == control["exe_sha256"],
                        "wheel runtime or executable differs")
                timing, issues = score(witness, limits)
            except (OSError, ValueError, TypeError, KeyError, IndexError, ArithmeticError) as exc:
                unavailable[name] = str(exc)
                continue
        trials[name] = {k: timing[k] for k in ("expected", "completed", "missing", "deadline_misses")}
        trials[name]["workload_issues"] = issues
        trials[name]["supplemental"] = "timing" not in result
    totals = {k: sum(r[k] for r in trials.values()) for k in ("expected", "completed", "missing", "deadline_misses")}
    return {"qualification_verdict": report["qualification_verdict"],
            "measurement_complete": report["measurement_complete"],
            "planned_releases": (len(manifest.get("clean_controls", [])) + len(manifest["cases"])) * limits["periods"], "covered_releases": totals.pop("expected"),
            **totals, "unavailable": unavailable, "trials": trials}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    print(json.dumps(wheel_totals(args.directory), indent=2))
