# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Rescore a packaged Python callback trial using its original ROS witnesses and OTLP bodies."""
import argparse
import base64
import hashlib
import json
from pathlib import Path
import sys
from zipfile import ZipFile

from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "launch/tests"))
from async_smoke import analyze, histogram
from startup_smoke import ADAPTER_FILES, timer_spans


def read(path):
    return json.loads(path.read_bytes())


def lines(path):
    return list(map(json.loads, path.read_bytes().splitlines()))


def packets(folder):
    return [(r["path"], base64.b64decode(r["protobuf_base64"], validate=True)) for r in lines(folder / "otlp.ndjson")]


def check_archive(folder, package):
    manifest = read(folder / "manifest.json")
    profile = manifest["profile"]
    matches = [name for name in package.namelist() if name.startswith("launch/profiles/") and
               name.endswith(".json") and json.loads(package.read(name)) == profile]
    assert len(matches) == 1, matches
    after = read(folder / "result.json")["hashes_after"]
    assert after == manifest.get("hashes_before", manifest.get("sha256"))
    for member in ("launch/roskva.py", "launch/rclpy_provider.py", "shared_io/roskva_wire.py",
                   "roskva-agent", matches[0],
                   *(name for name in ADAPTER_FILES if name in package.namelist())):
        expected, = [value for path, value in after.items() if path.endswith("/" + member)]
        assert hashlib.sha256(package.read(member)).hexdigest() == expected, member
    return matches[0]


def check_async(folder):
    summary = {}
    for mode in ("stock", "traced"):
        for executor in ("single", "multi"):
            name = mode + "-" + executor
            case = folder / name
            report = read(case / "result.json")
            wire = packets(case)
            spans, hist = timer_spans(wire), histogram(wire)
            checks, intervals = analyze(lines(case / "wheel.ndjson"), spans, hist, mode == "traced", report["scope"], executor)
            assert all(checks.values()) and report["returncode"] == 0 and report["checks"]["agent_exit"]
            summary[name] = {"outcomes": [s["ros2.outcome"] for s in sorted(spans, key=lambda s: int(s["ros2.invocation"]))],
                             "measurements": hist[-1]["count"] if hist else 0}
            if spans:
                summary[name]["max_error_ns"] = max(abs(row[k]) for row in intervals.values()
                    for k in ("start_error_ns", "end_error_ns", "absolute_duration_error_ns"))
    return summary


def check_startup(folder):
    summary = {}
    expected = {f"{mode}-{executor}" for mode in ("stock", "traced", "unconfirmed", "permissive-unconfirmed")
                for executor in ("single", "multi")} | {"refuse-single", "fallback-single"}
    verdicts = read(folder / "result.json")["cases"]
    assert set(verdicts) == expected and all(v == "pass" for v in verdicts.values())
    for name in sorted(expected):
        case = folder / name
        report = read(case / "result.json")
        mode = report["mode"]
        assert name == f"{mode}-{report['executor']}" and report["verdict"] == "pass"
        marks = lines(case / "wheel.ndjson") if (case / "wheel.ndjson").exists() else []
        assert [r["event"] for r in marks] == ([] if mode == "refuse" else ["startup", "callback", "raising", "caught"])
        assert report["returncode"] == (78 if mode == "refuse" else 43)
        if marks:
            assert marks[1]["argument_type"] == "TimerInfo" and marks[-1]["exception_type"] == "WheelFault"
            assert len({r["pid"] for r in marks}) == 1
        wire = packets(case)
        names = [entry.body.string_value for path, data in wire if path == "/v1/logs"
                 for r in ExportLogsServiceRequest.FromString(data).resource_logs
                 for scope in r.scope_logs for entry in scope.log_records]
        unconfirmed = mode in ("unconfirmed", "permissive-unconfirmed")
        assert names == ([] if unconfirmed else [report["scope"] + "-before", report["scope"] + "-after"])
        assert ("--strict" in report["command"]) == (mode not in ("stock", "fallback", "permissive-unconfirmed"))
        spans = timer_spans(wire)
        measurements = histogram(wire)
        if mode == "traced":
            span, = spans
            assert span["ros2.kind"] == "timer" and span["status"] == 2 and span["ros2.outcome"] == "error"
            assert span["start"] <= marks[1]["unix_ns"] <= marks[2]["unix_ns"] <= span["end"]
            assert span["resource"]["ros2.scope"] == report["scope"]
            assert span["ros2.process.instance"].split("-", 1)[0] == str(marks[0]["pid"])
            assert measurements[-1]["scope"] == report["scope"] and measurements[-1]["count"] == 1
        else:
            assert not spans and not measurements
        summary[name] = {"starts": sum(r["event"] == "startup" for r in marks), "marks_on_wire": len(names),
                         "error_spans": len(spans), "exit": report["returncode"]}
    assert len(summary) == 10
    return summary


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for arg in ("startup", "archive", "out"):
        p.add_argument("--" + arg, type=Path, required=True)
    p.add_argument("--async-trial", type=Path, help="also verify completion and cancellation across executors")
    args = p.parse_args()
    if not __debug__:
        p.error("enable assertions")
    with ZipFile(args.archive) as package:
        profile = check_archive(args.startup, package)
        if args.async_trial:
            assert check_archive(args.async_trial, package) == profile
    result = {"archive_sha256": hashlib.sha256(args.archive.read_bytes()).hexdigest(), "profile": profile,
              "startup": check_startup(args.startup)}
    if args.async_trial:
        result["async"] = check_async(args.async_trial)
    with args.out.open("x") as stream:
        stream.write(json.dumps(result, indent=2) + "\n")
