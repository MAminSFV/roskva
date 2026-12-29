# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Compare same-thread nested service and timer dispatches to the stock fixture clocks."""
import argparse
import json
from pathlib import Path
import re

from dispatch_timing import CALIBRATION, LIMITS, Row, compare_interval

OUTER_SERVICE = "/wheel/nested_step"
DISPATCH = "ros2.executor.dispatch"
STEPS = (1, 2, 3)


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def witness_row(values):
    require(isinstance(values, list) and len(values) == 7 and all(type(v) is int for v in values),
            "expected six clock readings and a callable count per dispatch")
    row = Row(*values)
    require(0 < row.entry_before <= row.entry_after <= row.exit_before <= row.exit_after,
            "handler clock readings are out of order")
    return row


def paired_spans(spans, pid):
    # Each outer reply precedes release of the next step. On a given thread the
    # worker receives the inner completion before that of its enclosing handler.
    pairs = []
    for kind, name, delivery in (("timer", "", "local"), ("service", OUTER_SERVICE, "rmw")):
        rows = [s for s in spans if (s.get("ros2.kind") == "timer" if kind == "timer" else s.get("ros2.entity") == name)]
        require(len(rows) == len(STEPS), f"expected three {kind} dispatches, received {len(rows)}")
        for s in rows:
            require((s["name"], s["ros2.boundary"], s["ros2.runtime"], s["ros2.kind"], s["ros2.entity"],
                     s["ros2.delivery"], s["span_kind"]) == (DISPATCH, DISPATCH, "rclcpp", kind, name, delivery, 1),
                    f"incorrect {kind} span identity or boundary")
            require(s["ros2.process.instance"].startswith(f"{pid}-") and s["ros2.entity.instance"]
                    and int(s["ros2.invocation"]) > 0, f"unidentified {kind} invocation")
            require(type(s["start"]) is int and type(s["end"]) is int and 0 < s["start"] < s["end"],
                    f"invalid {kind} OTLP interval")
            require(all(isinstance(s[key], str) and re.fullmatch(f"[0-9a-f]{{{width}}}", s[key])
                        and int(s[key], 16) for key, width in (("trace_id", 32), ("span_id", 16))),
                    "invalid OTLP identifiers")
        require(len({s["ros2.entity.instance"] for s in rows}) == 1, f"{kind} entity changed during the trial")
        pairs.append(sorted(rows, key=lambda s: int(s["ros2.invocation"])))
    inner, outer = pairs
    selected = inner + outer
    require(len({s["ros2.process.instance"] for s in selected}) == 1, "process instance changed during the trial")
    require(inner[0]["ros2.entity.instance"] != outer[0]["ros2.entity.instance"], "timer and service share an entity ID")
    require(len({(s["trace_id"], s["span_id"]) for s in selected}) == 6, "duplicated OTLP span")
    completed = [int(s["ros2.invocation"]) for pair in zip(inner, outer) for s in pair]
    require(completed == sorted(set(completed)), "completion IDs disagree with nested, serial dispatch order")
    return list(zip(inner, outer))


def compare(witness, spans, limits, *, ordinary):
    tolerance, budget = limits["max_error_ns"], limits["max_clock_uncertainty_ns"]
    require(0 < budget < tolerance, "invalid timing limits")
    failures, uncertainties, scored = [], [], []
    try:
        cal = witness["calibration"]
        require(all(type(cal[k]) is int and cal[k] >= 0 for k in CALIBRATION)
                and min(cal["steady_resolution_ns"], cal["system_resolution_ns"]) > 0, "invalid clock calibration")
        if max(cal[k] for k in CALIBRATION) > budget:
            uncertainties.append("clock calibration exceeds the frozen limit")
        pid, steps = witness["pid"], witness["steps"]
        require(type(pid) is int and pid > 0 and [r["step"] for r in steps] == list(STEPS), "invalid PID or step sequence")
        pairs = [] if ordinary else paired_spans(spans, pid)
        if ordinary:
            require(not spans, "ordinary stock launch produced callback spans")
        previous_end = 0
        for index, step in enumerate(steps):
            number = index + 1
            expected_throw = number == 2
            inner, outer = (witness_row(step[k]) for k in ("inner", "outer"))
            require(inner.calls == outer.calls == 1, f"step {number}: callable count differs from one")
            thread = step["outer_thread"]
            require(type(thread) is int and thread > 0 and thread == step["inner_thread"],
                    f"step {number}: distinct or unidentified threads")
            require((step["caught_type"], step["caught_message"], step["reply"]) ==
                    (("WheelFault", "nested wheel fault", "2:caught") if expected_throw else ("", "", f"{number}:ok")),
                    f"step {number}: caught exception or application reply disagrees")
            require(previous_end < outer.entry_before and outer.entry_after <= inner.entry_before
                    and inner.exit_after <= outer.exit_before, f"step {number}: witness intervals are not nested")
            previous_end = outer.exit_after
            # Conservative floors are below the fixture's explicit 3 ms and 4 ms delays.
            inner_min = inner.exit_before - inner.entry_after
            outer_only_min = (inner.entry_before - outer.entry_after) + (outer.exit_before - inner.exit_after)
            require(min(inner_min, outer_only_min) >= 2_000_000, f"step {number}: controlled handler work missing")
            row = {"step": number, "thread": thread, "caught": step["caught_type"],
                   "inner_min_ns": inner_min, "outer_only_min_ns": outer_only_min}
            scored.append(row)
            if ordinary:
                continue
            inner_span, outer_span = pairs[index]
            require(outer_span["start"] <= inner_span["start"] < inner_span["end"] <= outer_span["end"],
                    f"step {number}: OTLP intervals are not nested")
            for label, boundary, span in (("inner", inner, inner_span), ("outer", outer, outer_span)):
                throws = expected_throw and label == "inner"
                require((span["status"], span["ros2.outcome"]) == ((2, "error") if throws else (0, "unknown")),
                        f"step {number}: incorrect {label} completion status or outcome")
                measured = compare_interval(boundary, span, cal["steady_resolution_ns"], cal["system_resolution_ns"], budget)
                bounds = measured["absolute_error_bounds_ns"]
                row[label] = dict(measured, trace_id=span["trace_id"], span_id=span["span_id"])
                if "start" not in bounds:
                    uncertainties.append(f"step {number} {label}: Unix placement unavailable")
                for name, (low, high) in bounds.items():
                    if low > tolerance:
                        failures.append(f"step {number} {label}: {name} error exceeds tolerance")
                    elif high > tolerance:
                        uncertainties.append(f"step {number} {label}: {name} error straddles tolerance")
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        failures.append(str(error))
    return {"verdict": "fail" if failures else ("inconclusive" if uncertainties else "pass"),
            "ordinary_launch": ordinary, "limits": dict(limits), "steps": scored,
            "failures": failures, "uncertainties": uncertainties}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--limits", type=Path, default=LIMITS)
    args = parser.parse_args()
    trial = json.loads(args.report.read_bytes())
    result = compare(trial["witness"], trial["spans"], json.loads(args.limits.read_bytes()), ordinary=trial["ordinary_launch"])
    print(json.dumps(result, indent=2))
    raise SystemExit(int(result["verdict"] != "pass"))
