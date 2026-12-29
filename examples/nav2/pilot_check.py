# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Run the installed Nav2 planner and check the resulting signals via Grafana."""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from urllib.parse import urlencode
from urllib.request import urlopen

HERE = Path(__file__).resolve().parent


def query(base, route, **params):
    with urlopen(base + "/api/datasources/proxy/uid/" + route + "?" + urlencode(params),
                 timeout=4) as response:
        return json.load(response)


DEADLINE_NS = 20_000_000
TOLERANCE_NS = 250_000


def check_timers(samples, traces):
    # One serial timer. Other callback kinds may consume intervening invocation IDs.
    timers = {}
    for trace in traces:
        span, = trace["spanSet"]["spans"]
        attrs = {a["key"]: a["value"] for a in span["attributes"]}
        number = int(attrs["ros2.invocation"]["stringValue"])
        if number in timers:
            raise RuntimeError("duplicate timer invocation")
        timers[number] = (int(attrs["ros2.timer.start_delay_ns"]["intValue"]),
                          int(attrs["ros2.timer.release_to_finish_ns"]["intValue"]),
                          int(span["durationNanos"]),
                          int(attrs["ros2.timer.deadline_ns"]["intValue"]),
                          attrs["ros2.timer.deadline_missed"]["boolValue"])
    if len(timers) != len(samples) or len(samples) < 16:
        raise RuntimeError("timer span count differs from client")
    errors = []
    for i, (number, sample) in enumerate(zip(sorted(timers), samples), 1):
        taken, entered, finished = sample
        delay, finish, duration, deadline, missed = timers[number]
        error = max(abs(delay - entered), abs(finish - finished))
        # Provider entry and exit must enclose the application's in-body readings.
        enclosed = 0 <= taken <= delay <= entered <= finished <= finish
        agreed = (deadline == DEADLINE_NS and missed is (finished > DEADLINE_NS)
                  and missed is (finish > DEADLINE_NS))
        if (not enclosed or not agreed or error > TOLERANCE_NS
                or finish != delay + duration or (i == 16 and taken <= DEADLINE_NS)):
            raise RuntimeError(f"timer callback {i} mismatch, client ns {sample}, span {timers[number]}")
        errors.append(error)
        if missed:
            print(f"late callback {i} ({'injected' if i == 16 else 'additional'}) "
                  f"take={taken} entry={entered} finish={finished} span_finish={finish} ns", flush=True)
    print(f"Verified {len(samples)} timer spans, maximum boundary difference {max(errors)} ns", flush=True)


def verify(base, scope, since, samples):
    selector = 'ros2_scope="' + scope + '"'
    size = len(samples)
    pending = {
        'observed plans': ('ros2_topic_observed_messages', ',ros2_topic="/plan"', 3),
        'start delay samples': ('ros2_timer_start_delay_count', '', size),
        'release-to-finish samples': ('ros2_timer_release_to_finish_count', '', size),
        'deadline checks': ('ros2_timer_deadline_checks', '', size),
        'late completions': ('ros2_timer_deadline_misses', '',
                             sum(finished > DEADLINE_NS for _, _, finished in samples)),
    }
    until = time.monotonic() + 60
    logs = traces = False
    while time.monotonic() < until:
        try:
            for label, (metric, extra, expected) in list(pending.items()):
                expr = metric + '{' + selector + extra + '}'
                data = query(base, "mimir/api/v1/query", query=expr)["data"]["result"]
                if len(data) > 1 or (data and float(data[0]["value"][1]) > expected):
                    raise RuntimeError(f"unexpected {label} for pilot scope, expected {expected}")
                if data and float(data[0]["value"][1]) == expected:
                    print(label, expected, flush=True)
                    del pending[label]
            if not logs:
                logs = bool(query(base, "loki/loki/api/v1/query_range",
                                  query='{' + selector + '} |= "Nav2 pilot path verified"',
                                  start=since, end=time.time_ns())["data"]["result"])
            if not traces:
                rows = query(base, "tempo/api/search", limit=size + 1,
                             q='{resource.ros2.scope = "' + scope + '" && span.ros2.kind = "timer"}'
                               ' | select(span.ros2.invocation, span.ros2.timer.start_delay_ns,'
                               ' span.ros2.timer.release_to_finish_ns, span.ros2.timer.deadline_ns,'
                               ' span.ros2.timer.deadline_missed)',
                             start=since // 10**9, end=int(time.time()) + 1).get("traces", [])
                if len(rows) >= size:
                    try:
                        check_timers(samples, rows)
                    except (KeyError, ValueError, TypeError) as exc:
                        raise RuntimeError(f"invalid Tempo timer data ({exc})") from exc
                    traces = True
            if not pending and logs and traces:
                public = os.getenv("ROSKVA_GRAFANA_PUBLIC_URL", base).rstrip("/")
                print(f"Nav2 pilot passed · {public}/d/ros2-observation?var-scope={scope}")
                return
        except (OSError, ValueError, KeyError):
            pass  # Allow for backend startup and indexing delays.
        time.sleep(1)
    missing = list(pending) + ([] if logs else ["log"]) + ([] if traces else ["all timer spans"])
    raise RuntimeError("Grafana did not return " + ", ".join(missing))


def run(start, launch, scope, grafana):
    from ament_index_python.packages import get_package_prefix

    def executable(package, name):
        return Path(get_package_prefix(package)) / "lib" / package / name

    since = time.time_ns()
    start([executable("tf2_ros", "static_transform_publisher"),
           "--frame-id", "map", "--child-frame-id", "base_link", "--x", "1", "--y", "1"])
    start([executable("nav2_planner", "planner_server"), "--ros-args",
           "--params-file", HERE / "planner.yaml"])
    start([executable("nav2_lifecycle_manager", "lifecycle_manager"), "--ros-args",
           "-p", "autostart:=true", "-p", "node_names:=[planner_server]"])
    with tempfile.TemporaryDirectory() as directory:
        witness = Path(directory) / "timers.json"
        client = start([sys.executable, launch, "run", "--strict", "--timer-deadline-ms", "20",
                        HERE / "client.py", "--witness", witness])
        if client.wait(timeout=115):
            raise RuntimeError("Nav2 client failed")
        verify(grafana.rstrip("/"), scope, since, json.loads(witness.read_bytes()))
