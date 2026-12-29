# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Score the independent virtual timer and service handler witnesses in the stock fixture."""
import argparse
import json
from pathlib import Path

from dispatch_timing import CALIBRATION, LIMITS, Row, compare_interval


KINDS = {"timer": ("local", ""), "service": ("rmw", "/wheel/probe_service")}
HANDLER_FLOOR_NS = {"timer": 3_000_000, "service": 6_000_000}
DISPATCH = "ros2.executor.dispatch"
COUNT = 6
PERIOD_NS = 40_000_000
DEADLINE_NS = 10_000_000


def parse_witness(witness):
    ledgers = {}
    for line in witness.splitlines():
        kind, *items = line.split()
        if kind not in KINDS or kind in ledgers:
            raise ValueError("unexpected or repeated handler ledger")
        fields = dict(item.split("=", 1) for item in items)
        calibration = {key: int(fields[key]) for key in CALIBRATION}
        if (min(calibration.values()) < 0 or
                min(calibration["steady_resolution_ns"], calibration["system_resolution_ns"]) < 1):
            raise ValueError("invalid clock calibration")
        rows = [Row(*map(int, item.split(","))) for item in fields["boundary_rows"].split("|") if item]
        identity = {name: int(fields[name]) for name in ("pid", "dispatches", "callables")}
        ledgers[kind] = (identity, calibration, rows)
    if ledgers.keys() != KINDS.keys():
        raise ValueError("missing independent handler ledger")
    return ledgers


def probe_series(spans):
    # The isolated component owns a single armed timer. Include *every* timer
    # and select the service by its public name before checking kind and identity.
    series = {"timer": [], "service": []}
    for span in spans:
        if span.get("ros2.entity") == KINDS["service"][1]:
            kind = "service"
        elif span.get("ros2.kind") == "timer":
            kind = "timer"
        else:
            continue
        delivery, entity = KINDS[kind]
        labels = (span["name"], span["ros2.boundary"], span["ros2.runtime"], span["ros2.kind"],
                  span["ros2.entity"], span["ros2.delivery"], span["ros2.outcome"])
        if labels != (DISPATCH, DISPATCH, "rclcpp", kind, entity, delivery, "unknown"):
            raise ValueError(f"wrong {kind} boundary, runtime, identity, delivery or outcome")
        if (not span["ros2.process.instance"] or not span["ros2.entity.instance"] or
                type(span["start"]) is not int or type(span["end"]) is not int or
                not 0 < span["start"] <= span["end"] or int(span["ros2.invocation"]) < 1):
            raise ValueError(f"invalid {kind} identity or interval")
        series[kind].append(span)

    processes, invocations, entities = set(), set(), set()
    for kind, records in series.items():
        if len(records) != COUNT:
            raise ValueError(f"expected {COUNT} {kind} dispatches, saw {len(records)}")
        instances = {s["ros2.entity.instance"] for s in records}
        if len(instances) != 1 or instances & entities:
            raise ValueError(f"expected a distinct, stable {kind} entity instance")
        entities.update(instances)
        processes.update(s["ros2.process.instance"] for s in records)
        invocations.update(int(s["ros2.invocation"]) for s in records)
        records.sort(key=lambda s: int(s["ros2.invocation"]))
    if len(processes) != 1 or len(invocations) != COUNT * len(KINDS):
        raise ValueError("probe measurements must have one process and distinct invocation IDs")
    return series


def reset_bracket(witness, limits):
    """Bound the stock reset clock read without consulting the executor's due time."""
    timer, = [line for line in witness.splitlines() if line.startswith("timer ")]
    samples = [item.split("=", 1) for item in timer.split()[1:] if item.startswith("reset_")]
    fields = {key: int(value) for key, value in samples}
    if len(samples) != len(fields):
        raise ValueError("duplicate timer reset field")
    before, after = fields.pop("reset_before_ns"), fields.pop("reset_after_ns")
    # Arm and timer share a mutually exclusive group. Even a precise clock
    # sample cannot validate an envelope that runs into the first dispatch.
    _, _, rows = parse_witness(witness)["timer"]
    if len(rows) != COUNT or any(after >= row.entry_before for row in rows):
        raise ValueError("incomplete series or reset overlaps timer dispatch")
    # Historical witnesses only bounded the entire reset. Never substitute a
    # narrower interval for those trials or fall back on a partial clock sample.
    if fields:
        if set(fields) != {"reset_clock_reads", "reset_clock_before_ns", "reset_clock_ns", "reset_clock_after_ns"}:
            raise ValueError("invalid timer reset clock fields")
        first, last = fields["reset_clock_before_ns"], fields["reset_clock_after_ns"]
        if (fields["reset_clock_reads"] != 1 or
                not 0 < before <= first <= fields["reset_clock_ns"] <= last <= after):
            raise ValueError("invalid timer reset clock observation")
        before, after = first, last
    if not 0 < before <= after or after - before > limits["max_clock_uncertainty_ns"]:
        raise ValueError("uncertain timer reset bracket")
    return before, after


def check_schedule(witness, spans, limits):
    """Check both timer endpoints against the stock fixture's independent release grid."""
    before, after = reset_bracket(witness, limits)
    _, calibration, rows = parse_witness(witness)["timer"]
    records = probe_series(spans)["timer"]
    for span in spans:
        if span["ros2.kind"] != "timer" and any(k.startswith("ros2.timer.") for k in span):
            raise ValueError("unexpected schedule on non-timer dispatch")
    tick = calibration["steady_resolution_ns"]
    errors, misses = [], []
    for step, (span, row) in enumerate(zip(records, rows, strict=True), 1):
        delay = span["ros2.timer.start_delay_ns"]
        finish = span["ros2.timer.release_to_finish_ns"]
        deadline = span["ros2.timer.deadline_ns"]
        missed = span["ros2.timer.deadline_missed"]
        if (any(type(value) is not int for value in (delay, finish, deadline)) or delay < 0 or
                finish != delay + span["end"] - span["start"] or deadline != DEADLINE_NS or
                missed is not (finish > deadline)):
            raise ValueError(f"timer {step}: inconsistent deadline fields")
        earliest = before + step * PERIOD_NS - 2 * tick
        latest = after + step * PERIOD_NS + 2 * tick
        # Include both ends of the independent reset bracket in each error bound.
        error = max(abs(point - (stamp - release))
                    for point, stamp in ((delay, row.entry_before), (finish, row.exit_after))
                    for release in (earliest, latest))
        if error > limits["max_error_ns"]:
            raise ValueError(f"timer {step}: schedule differs from independent release")
        if (row.exit_after - latest <= deadline < row.exit_after - earliest or
                missed != (row.exit_after - latest > deadline)):
            raise ValueError(f"timer {step}: deadline verdict differs or is ambiguous")
        errors.append(error)
        misses.append(missed)
    if not misses[0] or records[0]["ros2.timer.start_delay_ns"] <= DEADLINE_NS or all(misses):
        raise ValueError("expected a late first entry and at least one timely completion")
    return {"checks": len(records), "misses": sum(misses), "max_error_ns": max(errors)}


def compare(witness, spans, limits):
    tolerance, clock_budget = limits["max_error_ns"], limits["max_clock_uncertainty_ns"]
    if not 0 < clock_budget < tolerance:
        raise ValueError("invalid handler timing limits")
    failures, uncertainties = [], []
    result = {"limits": dict(limits), "verdict": "inconclusive", "failures": failures,
              "uncertainties": uncertainties, "kinds": {}}
    try:
        ledgers = parse_witness(witness)
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        uncertainties.append(f"invalid independent witness: {exc}")
        return result
    try:
        series = probe_series(spans)
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        failures.append(f"invalid OTLP handler series: {exc}")
        result["verdict"] = "fail"
        return result

    # Interval scoring also accepts older witnesses without schedule evidence.
    # Keep these diagnostics independent of the wall clock and the verdict.
    try:
        reset = reset_bracket(witness, limits)
    except (KeyError, ValueError):
        reset = None

    for kind, (identity, calibration, rows) in ledgers.items():
        records = []
        result["kinds"][kind] = {"witness_identity": identity, "calibration": calibration, "dispatches": records}
        if (identity["dispatches"], identity["callables"]) != (COUNT, COUNT):
            failures.append(f"{kind}: total dispatch or callable count differs from the workload")
        # This rclcpp provider prefixes the process instance with the native PID.
        process = series[kind][0]["ros2.process.instance"]
        if identity["pid"] <= 0 or not process.startswith(f"{identity['pid']}-"):
            failures.append(f"{kind}: provider process differs from the independent witness")
        if len(rows) != COUNT:
            uncertainties.append(f"{kind}: expected {COUNT} independent intervals, saw {len(rows)}")
            continue
        calibrated = max(calibration.values()) <= clock_budget
        if not calibrated:
            uncertainties.append(f"{kind}: calibration exceeds frozen clock budget")
        previous_end = None
        for step, (row, span) in enumerate(zip(rows, series[kind], strict=True), 1):
            label = f"{kind} {step}"
            if row.calls != 1:
                failures.append(f"{label}: expected one user call, saw {row.calls}")
            stamps = (row.entry_before, row.entry_after, row.exit_before, row.exit_after)
            if tuple(sorted(stamps)) != stamps or (previous_end is not None and row.entry_before < previous_end):
                uncertainties.append(f"{label}: invalid steady-clock ordering")
                continue
            previous_end = row.exit_after
            record = compare_interval(row, span, calibration["steady_resolution_ns"],
                                      calibration["system_resolution_ns"], clock_budget)
            if kind == "timer" and reset is not None and calibrated:
                delay = span.get("ros2.timer.start_delay_ns")
                finish = span.get("ros2.timer.release_to_finish_ns")
                if (type(delay) is int and delay >= 0 and type(finish) is int and
                        finish - delay == span["end"] - span["start"]):
                    # A positive gap means the recorder started before handler
                    # entry or stopped after handler exit. Both use one release.
                    tick = calibration["steady_resolution_ns"]
                    earliest = reset[0] + step * PERIOD_NS - 2 * tick
                    latest = reset[1] + step * PERIOD_NS + 2 * tick
                    record["steady_gap_bounds_ns"] = {
                        "entry": [row.entry_before - latest - delay, row.entry_before - earliest - delay],
                        "exit": [earliest + finish - row.exit_after, latest + finish - row.exit_after],
                    }
            records.append({"step": step, **record})
            if record["witness_duration_ns"] < HANDLER_FLOOR_NS[kind]:
                failures.append(f"{label}: witness missed the controlled handler work")
            bounds = record["absolute_error_bounds_ns"]
            if "start" not in bounds:
                uncertainties.append(f"{label}: Unix placement unavailable")
            for field, (low, high) in bounds.items():
                if low > tolerance:
                    failures.append(f"{label}: {field} exceeds tolerance")
                elif high > tolerance:
                    uncertainties.append(f"{label}: {field} error straddles tolerance")
    result["verdict"] = "fail" if failures else ("inconclusive" if uncertainties else "pass")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--limits", type=Path, default=LIMITS)
    args = parser.parse_args()
    report = json.loads(args.report.read_bytes())
    result = compare(report["witness"], report["spans"], json.loads(args.limits.read_bytes()))
    print(json.dumps(result, indent=2))
    raise SystemExit(int(result["verdict"] != "pass"))
