# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Score the serial wheel's independent virtual-handler witness against decoded OTLP spans."""
from dataclasses import dataclass
import json
from pathlib import Path


LIMITS = Path(__file__).with_name("dispatch-timing-limits.json")
CALIBRATION = ("steady_resolution_ns", "system_resolution_ns", "steady_read_p99_ns",
               "anchor_read_p99_ns")


@dataclass(frozen=True)
class Row:
    entry_before: int
    entry_unix: int
    entry_after: int
    exit_before: int
    exit_unix: int
    exit_after: int
    calls: int


def error_bounds(value, low, high):
    """Smallest and largest absolute difference from any time inside the bracket."""
    return [max(low - value, value - high, 0), max(abs(value - low), abs(value - high))]


def offset_bounds(before, unix, after, clock_error):
    # Unix minus steady offset at the wall-clock read, including tick quantization.
    return (unix - after - clock_error, unix - before + clock_error)


def ordered_spans(spans, delivery):
    # The driver releases serial steps into one mutually exclusive group.
    # Invocation numbers preserve completion order across OTLP export batches.
    identities = {(s["ros2.process.instance"], s["ros2.entity.instance"]) for s in spans}
    ids = [int(s["ros2.invocation"]) for s in spans]
    if len(spans) != 6 or len(set(ids)) != 6 or min(ids) < 1 or len(identities) != 1:
        raise ValueError("expected six distinct invocations from one process and entity")
    for span in spans:
        if (span["name"], span["ros2.kind"], span["ros2.runtime"], span["ros2.entity"],
                span["ros2.delivery"]) != ("ros2.executor.dispatch", "subscription", "rclcpp",
                                           "/wheel/ticks", delivery):
            raise ValueError("wrong dispatch boundary, runtime, entity or delivery")
        if type(span["start"]) is not int or type(span["end"]) is not int or not (
                0 < span["start"] <= span["end"]):
            raise ValueError("missing or invalid OTLP interval")
    return sorted(spans, key=lambda span: int(span["ros2.invocation"]))


def compare_interval(row, span, tick, wall_tick, clock_budget):
    duration = row.exit_after - row.entry_before
    bounds = {"duration": error_bounds(span["end"] - span["start"],
                                       max(0, duration - 2 * tick), duration + 2 * tick)}
    entry = offset_bounds(row.entry_before, row.entry_unix, row.entry_after, tick + wall_tick)
    exit_ = offset_bounds(row.exit_before, row.exit_unix, row.exit_after, tick + wall_tick)
    # A change in the wall/steady offset can invalidate Unix placement while
    # preserving the monotonic duration measurement.
    offset_change = max(0, entry[0] - exit_[1], exit_[0] - entry[1])
    uncertainty = max(entry[1] - entry[0], exit_[1] - exit_[0], offset_change)
    if uncertainty <= clock_budget and min(row.entry_unix, row.exit_unix) > 0:
        for key, value, steady, offset in (("start", span["start"], row.entry_before, entry),
                                           ("end", span["end"], row.exit_after, exit_)):
            bounds[key] = error_bounds(value, steady + offset[0], steady + offset[1])
    return {"invocation": span["ros2.invocation"], "callable_count": row.calls,
            "witness_duration_ns": duration, "absolute_error_bounds_ns": bounds}


def compare(witness, spans, delivery, limits):
    tolerance = limits["max_error_ns"]
    clock_budget = limits["max_clock_uncertainty_ns"]
    if not (0 < clock_budget < tolerance):
        raise ValueError("invalid dispatch timing limits")
    fields = dict(item.split("=", 1) for item in witness.split())
    failures = []
    uncertain = []
    result = {"limits": dict(limits), "verdict": "inconclusive", "failures": failures,
              "uncertainties": uncertain, "dispatches": []}
    try:
        calibration = {name: int(fields[name]) for name in CALIBRATION}
        rows = [Row(*map(int, raw.split(","))) for raw in fields["boundary_rows"].split("|") if raw]
    except (KeyError, TypeError, ValueError):
        uncertain.append("missing or malformed independent handler witness")
        return result
    result["calibration"] = calibration
    tick = calibration["steady_resolution_ns"]
    wall_tick = calibration["system_resolution_ns"]
    if min(tick, wall_tick) < 1 or any(value < 0 for value in calibration.values()):
        uncertain.append("invalid clock calibration")
        return result
    if max(calibration.values()) > clock_budget:
        uncertain.append("calibration exceeds the predeclared clock budget")
    if len(rows) != 6:
        uncertain.append(f"expected six independent dispatches, observed {len(rows)}")
        return result
    try:
        ordered = ordered_spans(spans, delivery)
    except (KeyError, ValueError, TypeError) as exc:
        failures.append(f"invalid OTLP dispatch series: {exc}")
        result["verdict"] = "fail"
        return result

    previous_end = None
    for step, (row, span) in enumerate(zip(rows, ordered, strict=True), 1):
        if row.calls != int(step < 6):
            failures.append(f"step {step}: independent callable count {row.calls}")
        stamps = (row.entry_before, row.entry_after, row.exit_before, row.exit_after)
        if tuple(sorted(stamps)) != stamps or (
                previous_end is not None and row.entry_before < previous_end):
            uncertain.append(f"step {step}: invalid steady-clock ordering")
            continue
        previous_end = row.exit_after
        record = compare_interval(row, span, tick, wall_tick, clock_budget)
        if "start" not in record["absolute_error_bounds_ns"]:
            uncertain.append(f"step {step}: clock step or insufficient Unix anchor precision")
        result["dispatches"].append({"step": step, **record})
        for name, (low, high) in record["absolute_error_bounds_ns"].items():
            if low > tolerance:
                failures.append(f"step {step}: {name} exceeds tolerance")
            elif high > tolerance:
                uncertain.append(f"step {step}: {name} error straddles tolerance")
    result["verdict"] = "fail" if failures else ("inconclusive" if uncertain else "pass")
    return result


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path, help="qualification report with raw witness and spans")
    parser.add_argument("--limits", type=Path, default=LIMITS)
    args = parser.parse_args()
    report = json.loads(args.report.read_text())
    scored = compare(report["witness"], report["spans"], report["delivery"], json.loads(args.limits.read_text()))
    print(json.dumps(scored, indent=2))
    raise SystemExit(0 if scored["verdict"] == "pass" else 1)
