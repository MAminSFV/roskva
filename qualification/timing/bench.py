# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Run one predeclared wheel workload condition and score it against fixed limits."""

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import subprocess
import sys


# Allowed difference between the reported callback and its independent timing witness.
DEFAULT_TOLERANCE_NS = 250_000


def percentile(values, fraction):
    if not values:
        return None
    return sorted(values)[math.ceil(len(values) * fraction) - 1]


def score(raw, limits):
    period = raw["period_ns"]
    first = raw["first_release_ns"]
    uncertainty = raw["anchor_error_ns"]
    periods = limits["periods"]
    seen = set()
    jitter, duration, response = [], [], []
    issues = []
    if uncertainty >= period // 2 or uncertainty > limits["max_anchor_error_us"] * 1000:
        issues.append("clock grid calibration exceeds declared tolerance")
    for due, start, end in raw["rows"]:
        index = (due - first + period // 2) // period
        if not 0 <= index < periods or index in seen:
            issues.append("duplicate or out-of-range release")
            continue
        if abs(due - (first + index * period)) > uncertainty or start < due or end < start:
            issues.append("witness timestamps disagree with the release grid")
            continue
        seen.add(index)
        jitter.append((start - due) / 1000)
        duration.append((end - start) / 1000)
        response.append((end - due) / 1000)
    missing = periods - len(seen)
    late = sum(elapsed > limits["deadline_us"] for elapsed in response)
    summary = {"expected": periods, "completed": len(seen), "missing": missing,
               "deadline_misses": missing + late, "p99_start_jitter_us": percentile(jitter, 0.99),
               "p50_callback_us": percentile(duration, 0.5), "p99_callback_us": percentile(duration, 0.99),
               "p99_release_to_finish_us": percentile(response, 0.99),
               "completed_hz": len(seen) * 1e9 / (period * periods),
               "cpu_percent_one_core": raw["cpu_percent_one_core"], "peak_rss_bytes": raw["peak_rss_bytes"]}
    for value, maximum in [("missing", "max_missing"), ("deadline_misses", "max_deadline_misses"),
                           ("p99_start_jitter_us", "max_p99_jitter_us"),
                           ("cpu_percent_one_core", "max_cpu_percent_one_core")]:
        if summary[value] is None or summary[value] > limits[maximum]:
            issues.append(f"{value} exceeds limit or is unavailable")
    if limits.get("max_rss_bytes") is not None:
        if summary["peak_rss_bytes"] is None or summary["peak_rss_bytes"] > limits["max_rss_bytes"]:
            issues.append("peak RSS exceeds limit or is unavailable")
    return summary, issues


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limits", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path, help="new evidence directory")
    parser.add_argument("--mode", choices=["off", "graph", "selected", "callback"], required=True)
    parser.add_argument("--regime", choices=["healthy", "saturated", "gateway-outage"], default="healthy")
    parser.add_argument("--launcher-argv", help='JSON list replacing the Python invocation, e.g. ["python3", ".../launcher.py", "run", "..."]')
    parser.add_argument("--baseline", type=Path, help="off-mode result.json for the same limits, CPU and runtime")
    args = parser.parse_args()
    config = args.limits.read_bytes()
    limits = json.loads(config)
    needed = {"periods", "work_us", "max_anchor_error_us", "deadline_us", "max_missing", "max_deadline_misses",
              "max_p99_jitter_us", "max_cpu_percent_one_core", "max_p99_jitter_increase_us"}
    if not needed <= limits.keys() or any(type(limits[k]) not in (int, float)
            or not math.isfinite(limits[k]) or limits[k] < 0 for k in needed):
        parser.error("invalid timing profile; provide all finite nonnegative limits")
    if any(type(limits[k]) is not int for k in ["periods", "work_us", "max_missing", "max_deadline_misses"]):
        parser.error("periods, work and miss thresholds require integers")
    if not 2 <= limits["periods"] <= 100000 or not 0 <= limits["work_us"] <= 100000:
        parser.error("invalid fixture size or work duration")
    if "max_rss_bytes" in limits and limits["max_rss_bytes"] is not None and (
            type(limits["max_rss_bytes"]) is not int or limits["max_rss_bytes"] <= 0):
        parser.error("RSS budget must be positive bytes or null")
    prefix = json.loads(args.launcher_argv) if args.launcher_argv else [sys.executable]
    if not isinstance(prefix, list) or not prefix or not all(isinstance(x, str) and x for x in prefix):
        parser.error("--launcher-argv must be a nonempty JSON string list")
    if args.mode == "callback" and not args.launcher_argv:
        parser.error("callback condition needs an explicit launch command")
    if args.mode != "off" and not args.baseline:
        parser.error("attach a baseline for every measured condition")
    fixture = Path(__file__).with_name("wheel.py").resolve()
    args.out.mkdir(parents=True, exist_ok=False)
    witness = args.out.resolve() / "witness.json"
    cmd = [*prefix, str(fixture), "--periods", str(limits["periods"]), "--work-us", str(limits["work_us"]),
           "--witness", str(witness)]
    if args.mode == "selected":
        cmd.append("--require-reader")
    identity = {"os": platform.platform(), "cpu": platform.machine(), "python": platform.python_version(),
                "ros_distro": os.environ.get("ROS_DISTRO"), "fixture_sha256": hashlib.sha256(fixture.read_bytes()).hexdigest(),
                "limits_sha256": hashlib.sha256(config).hexdigest()}
    manifest = {"identity": identity, "mode": args.mode, "regime": args.regime, "command": cmd, "limits": limits}
    (args.out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    subprocess.run(cmd, check=True, timeout=30 + limits["periods"] * 0.01)
    raw = json.loads(witness.read_bytes())
    identity.update({name: raw[name] for name in ("rmw", "rclpy", "cpu", "python", "ros_distro")})
    summary, issues = score(raw, limits)
    if args.baseline:
        baseline = json.loads(args.baseline.read_bytes())
        if (baseline["identity"] != identity or baseline["mode"] != "off"
                or baseline["workload_verdict"] != "pass"):
            issues.append("baseline is incompatible or did not pass")
        else:
            previous = baseline["summary"]["p99_start_jitter_us"]
            current = summary["p99_start_jitter_us"]
            if current is None or previous is None or current - previous > limits["max_p99_jitter_increase_us"]:
                issues.append("p99 start-jitter increase exceeds baseline allowance")
    result = {"identity": identity, "mode": args.mode, "regime": args.regime, "summary": summary,
              "issues": issues, "workload_verdict": "fail" if issues else "pass"}
    (args.out / "result.json").write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=2))
    return int(bool(issues))


if __name__ == "__main__":
    sys.exit(main())
