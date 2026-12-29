# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Rescore clock and robot-scope trials from its retained OTLP protobufs."""
import argparse
import base64
from bisect import bisect_left
import math
import hashlib
import json
from pathlib import Path
import sys
from zipfile import ZipFile

from security import scopes

sys.path.insert(0, str(Path(__file__).resolve().parent / "clock"))
import qualify


def read(folder, name):
    return json.loads((folder / name).read_bytes())


def packets(folder):
    rows = map(json.loads, (folder / "otlp.ndjson").read_text().splitlines())
    return [(row["path"], base64.b64decode(row["protobuf_base64"], validate=True)) for row in rows]


def check_inputs(manifest, package):
    # Replay original captures in place. Never mix identities across package generations.
    layouts = ({"roskva-agent", "shared_io/roskva_wire.py"},
               {"ros2-otel-agent", "shared_io/ros2_otel_wire.py"})
    names = package.namelist()
    selected = set(names) & set.union(*layouts)
    if selected not in layouts or len(set(names)) != len(names):
        raise ValueError("ambiguous or incomplete agent and wire module layout")
    adapters = {name: hashlib.sha256(package.read(name)).hexdigest() for name in package.namelist()
                if name.startswith("adapters/") and name.endswith(".py")}
    if manifest.get("adapter_sha256", {}) != adapters:
        raise ValueError("measured adapters differ from package")
    for name in selected | {"observer/__main__.py", "observer/core.py"}:
        expected = hashlib.sha256(package.read(name)).hexdigest()
        if manifest["artifacts_sha256"].get(Path(name).name) != expected:
            raise ValueError(f"measured artifact differs from package: {name}")


def check_clock_resources(signals, namespace):
    resources = {"/v1/logs": (scopes.ExportLogsServiceRequest, "resource_logs"),
                 "/v1/metrics": (scopes.ExportMetricsServiceRequest, "resource_metrics"),
                 "/v1/traces": (scopes.ExportTraceServiceRequest, "resource_spans")}
    instances = set()
    for route, payload in signals:
        message, field = resources[route]
        for resource in getattr(message.FromString(payload), field):
            labels = scopes.labels(resource.resource.attributes)
            assert labels.get("ros2.scope") == namespace.removeprefix("/"), "unexpected clock scope"
            assert labels.get("service.instance.id"), "missing clock agent identity"
            instances.add(labels["service.instance.id"])
    assert len(instances) == 1, "clock packets came from different agents"


def score_clock(clock):
    result = {}
    for mode, rate in (("simulated", 1), ("unknown", 1), ("unix", 1), ("unix", 0)):
        case = f"{mode}-{rate}"
        folder = clock / case
        run = read(folder, "result.json")
        assert (run["mode"], run["sample_rate"]) == (mode, rate)
        baseline = read(folder, "readiness.json")["baseline"]
        signals = packets(folder)
        check_clock_resources(signals, run["namespace"])
        output = qualify.delta(baseline, qualify.decode(signals, run["namespace"]))
        witness = read(folder, "witness.json")
        assert all(reply == 42 for reply in witness["workload_replies"])
        qualify.assert_contract(witness, output, mode, run["namespace"], rate,
                                run["start_unix_ns"], run["end_unix_ns"], (folder / "observer.log").read_text())
        result[case] = {"replies": len(witness["workload_replies"]), "spans": len(output["spans"]),
                        "measurements": sum(output["histogram_counts"].values())}
        if mode == "unix":
            owners = {}
            for event in witness["client_events"]:
                if event["phase"] == "request":
                    owners.setdefault(event["sequence"], set()).add(event["gid"])
            result[case]["sequences_shared_by_clients"] = sorted(seq for seq, gids in owners.items() if len(gids) > 1)
    return result


def check_robot_histograms(signals, intervals):
    """Rebuild each final cumulative service histogram from its own ROS timestamps."""
    finals = dict.fromkeys(intervals, 0)
    for route, payload in signals:
        if route != "/v1/metrics":
            continue
        request = scopes.ExportMetricsServiceRequest.FromString(payload)
        for resource in request.resource_metrics:
            tag = scopes.labels(resource.resource.attributes)["robot.id"]
            for scope in resource.scope_metrics:
                for metric in scope.metrics:
                    if metric.name != "ros2.service.round_trip.duration":
                        continue
                    assert metric.unit == "s" and metric.WhichOneof("data") == "histogram"
                    assert metric.histogram.aggregation_temporality == 2, "expected cumulative service durations"
                    for point in metric.histogram.data_points:
                        durations = intervals[tag]
                        assert point.count <= len(durations), f"extra {tag} service observations"
                        if point.count != len(durations):
                            continue
                        bounds = list(point.explicit_bounds)
                        assert bounds and all(math.isfinite(b) for b in bounds)
                        assert all(a < b for a, b in zip(bounds, bounds[1:]))
                        expected = [0] * (len(bounds) + 1)
                        for seconds in durations:
                            expected[bisect_left(bounds, seconds)] += 1
                        assert list(point.bucket_counts) == expected, f"{tag} service buckets disagree with its ROS witness"
                        assert point.HasField("sum") and math.isclose(point.sum, math.fsum(durations),
                            rel_tol=1e-12, abs_tol=1e-15), f"{tag} service sum disagrees with its ROS witness"
                        finals[tag] += 1
    assert all(finals.values()), "missing final service histogram for one or more robots"
    return finals


def score_robots(robots, scope_manifest):
    result = {}
    signals = packets(robots)
    output = scopes.summarize(signals)
    intervals = {}
    source = b"".join(body for _, body in signals)
    baseline = read(robots, "before-counts.json")
    assert read(robots, "end-window.json")["complete"]
    assert scope_manifest["rounds"] == scopes.ROUNDS and scope_manifest["max_series_per_scope"] == scopes.MAX_SERIES_PER_ROBOT
    for tag in scopes.TAGS:
        witness = read(robots, tag + "-witness.json")
        assert witness["tag"] == tag
        assert witness["ticks"] == list(range(scopes.ROUNDS * (1 if tag == "alpha" else 2)))
        assert witness["replies"] == [42] * (2 if tag == "alpha" else 3)
        observed = output[tag]
        scopes.check(observed, witness, source, scopes.ROUNDS, scopes.MAX_SERIES_PER_ROBOT, baseline[tag])
        warmup = read(robots, tag + "-warmup.json")
        warm_spans = scopes.expected_spans(warmup["events"])
        assert sorted(warm_spans) == sorted(baseline[tag]["spans"])
        expected = warm_spans + scopes.expected_spans(witness["events"])
        assert all(end >= start for _, start, end in expected)
        intervals[tag] = [(end - start) / 1e9 for _, start, end in expected]
        result[tag] = {"ticks": len(witness["ticks"]), "calls": len(witness["replies"]),
                       "distinct_series": observed["distinct_series"]}
    for tag, finals in check_robot_histograms(signals, intervals).items():
        result[tag]["verified_final_histograms"] = finals
        result[tag]["service_sum_seconds_including_warmup"] = math.fsum(intervals[tag])
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--clock", type=Path)
    parser.add_argument("--robots", type=Path)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if not __debug__:
        parser.error("the qualification contracts require assertions enabled")
    if not (args.clock or args.robots):
        parser.error("supply a clock or robot-scope trial directory")
    archive_hash = hashlib.sha256(args.archive.read_bytes()).hexdigest()
    receipt = {"archive_sha256": archive_hash, "trials": {}}
    with ZipFile(args.archive) as package:
        for kind, folder in (("clock", args.clock), ("robots", args.robots)):
            if folder is None:
                continue
            manifest = read(folder, "manifest.json")
            check_inputs(manifest, package)
            if kind == "clock":
                assert manifest["archive_comparison"]["sha256"] == archive_hash
                result = score_clock(folder)
            else:
                result = score_robots(folder, manifest)
            receipt["trials"][kind] = {"rmw": manifest["rmw"], "results": result}
    with args.out.open("x") as stream:
        json.dump(receipt, stream, indent=2)
        stream.write("\n")
