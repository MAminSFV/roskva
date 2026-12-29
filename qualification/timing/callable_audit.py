# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Compare ROS in-body, Python call/return and exported intervals for a serial wheel."""
import argparse
import json
from pathlib import Path

CLOCK_BUDGET_NS = 25_000


def invocation_durations(witness, probe, pid):
    """Return independent entry-to-return durations in serial invocation order."""
    if probe["pid"] != pid or probe["qualname"] != "main.<locals>.tick":
        raise ValueError("callable witness belongs to a different process or function")
    result = audit(witness, probe, None, 0, CLOCK_BUDGET_NS)
    return [row["python_duration_ns"] for row in result["rows"]]


def audit(witness, probe, spans, tolerance, clock_budget):
    from itertools import chain

    # For identical monotonic epochs every bracket encloses the ROS timestamp.
    # Establish this independently before and after the wheel.
    anchors = probe["ros_anchors_before"] + probe["ros_anchors_after"]
    if (not probe["ros_anchors_before"] or not probe["ros_anchors_after"]
            or any(not 0 < left <= ros <= right for left, ros, right in anchors)):
        raise ValueError("ROS steady clock and Python monotonic clock did not agree")
    if any(min(right-left for left, _, right in group) > clock_budget
           for group in (probe["ros_anchors_before"], probe["ros_anchors_after"])):
        raise ValueError("monotonic clock comparison has insufficient precision")
    grid = list(chain(witness["rows"], witness["outside_window_rows"]))
    events = probe["events"]
    if not grid or len(events) != 2 * len(grid) or (spans is not None and len(spans) != len(grid)):
        raise ValueError("event, independent witness or OTLP counts disagree")
    if any(len(event) != 4 or any(type(v) is not int for v in event[1:]) for event in events):
        raise ValueError("invalid callable timestamp")
    if probe["ros_anchors_before"][-1][2] > events[0][1] or events[-1][3] > probe["ros_anchors_after"][0][0]:
        raise ValueError("clock calibration does not bracket the callable witness")
    rows = []
    for i, (due, body_start, body_end) in enumerate(grid):
        start, end = events[2*i:2*i+2]
        if (start[0], end[0]) != ("entry", "return") or not (
                0 < start[1] <= start[3] <= body_start <= body_end <= end[1] <= end[3]):
            raise ValueError(f"wheel event order differs at invocation {i+1}")
        if i and events[2*i-1][3] > start[1]:
            raise ValueError("overlapping serial invocations")
        row = {"invocation": i + 1, "release_ns": due, "entry_to_body_ns": body_start - start[1],
               "body_duration_ns": body_end - body_start, "body_to_return_ns": end[1] - body_end,
               "python_duration_ns": end[1] - start[1]}
        if spans is not None:
            s = spans[i]
            if (s["invocation"] != i+1 or not s["process"].startswith(f"{probe['pid']}-")
                    or (s["runtime"], s["outcome"]) != ("rclpy", "ok")
                    or not (0 < s["start"] <= s["end"]) or s["duration_ns"] != s["end"] - s["start"]):
                raise ValueError("wrong span identity, order, outcome or endpoints")
            row.update(provider_ns=s["duration_ns"], provider_minus_body_ns=s["duration_ns"]-row["body_duration_ns"],
                       provider_minus_python_ns=s["duration_ns"]-row["python_duration_ns"])
            entry_offset = (start[2]-start[3], start[2]-start[1])
            end_offset = (end[2]-end[3], end[2]-end[1])
            if (max(start[3]-start[1], end[3]-end[1], entry_offset[0]-end_offset[1],
                    end_offset[0]-entry_offset[1]) <= clock_budget and min(start[2], end[2]) > 0):
                row.update(entry_minus_span_start_bounds_ns=[start[1]+v-s["start"] for v in entry_offset],
                           span_end_minus_return_bounds_ns=[s["end"]-end[1]-v for v in reversed(end_offset)])
        rows.append(row)
    return {"matched": len(rows), "rows": rows, "duration_tolerance_ns": tolerance,
            "duration_outliers": [r["invocation"] for r in rows if abs(r.get("provider_minus_python_ns", 0)) > tolerance],
            "body_outliers": [r["invocation"] for r in rows if abs(r.get("provider_minus_body_ns", 0)) > tolerance],
            "unix_placement_unavailable": [r["invocation"] for r in rows if spans is not None
                                           and "entry_minus_span_start_bounds_ns" not in r]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("witness", "probe", "limits"):
        parser.add_argument("--"+name, required=True, type=Path)
    parser.add_argument("--spans", type=Path)
    args = parser.parse_args()
    def read(path):
        return json.loads(path.read_bytes())
    limits = read(args.limits)
    print(json.dumps(audit(read(args.witness), read(args.probe), read(args.spans) if args.spans else None,
                           limits["duration_tolerance_ns"], limits["clock_budget_ns"]), indent=2))
