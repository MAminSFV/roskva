# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Compare stock and packaged rclpy across real future completion, cancellation and overlap."""
import argparse
import base64
import json
import os
from pathlib import Path
import platform
import secrets
import signal
import socket
import subprocess
import sys
import threading

from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
from startup_smoke import adapter_files, digest, timer_spans, write_json

TOLERANCE_NS = 250_000
MIN_PAUSE_NS = 30_000_000
KINDS = (1, 2, 3)
BASE_EVENTS = ["entry", "await", "suspended"]
EVENTS = {
    1: [*BASE_EVENTS, "set_result", "resumed", "return", "exit", "terminal"],
    2: [*BASE_EVENTS, "cancel_future", "resumed", "return", "exit", "terminal"],
    3: [*BASE_EVENTS, "cancel_task", "unwind", "exit", "task_cancel_received", "terminal"],
}
LABELS = {"ros2.boundary": "ros2.callback.invoke", "ros2.runtime": "rclpy", "ros2.kind": "subscription"}


def histogram(signals):
    points = []
    for route, body in signals:
        if route != "/v1/metrics":
            continue
        for rm in ExportMetricsServiceRequest.FromString(body).resource_metrics:
            resource = {a.key: a.value.string_value for a in rm.resource.attributes}
            for scope in rm.scope_metrics:
                for metric in scope.metrics:
                    if metric.name == "ros2.callback.duration":
                        for p in metric.histogram.data_points:
                            points.append({"scope": resource.get("ros2.scope"), "count": p.count,
                                           "labels": {a.key: a.value.string_value for a in p.attributes},
                                           "temporality": metric.histogram.aggregation_temporality})
    return points


def analyze(rows, spans, hist, traced, scope, executor):
    checks, intervals = {}, {}
    ready, = (row for row in rows if row["event"] == "ready")
    checks["executor"] = ready["executor"] == {"single": "SingleThreadedExecutor", "multi": "MultiThreadedExecutor"}[executor]
    by_invocation = sorted(spans, key=lambda s: int(s["ros2.invocation"]))
    checks["counts"] = len(spans) == (3 if traced else 0)
    checks["histogram"] = (bool(hist) and hist[-1]["count"] == 3
                           and all(0 <= p["count"] <= 3 and p["scope"] == scope
                                   and p["temporality"] == 2 and p["labels"] == LABELS for p in hist)
                           ) if traced else not hist
    if traced:
        entities = {s.get("ros2.entity", "") for s in spans}
        processes = {s.get("ros2.process.instance", "") for s in spans}
        checks["stable_entity_and_pid"] = (
            len(entities) == len(processes) == 1
            and next(iter(entities)).startswith("/wheel/async_tick#")
            and next(iter(entities)).rsplit("#", 1)[-1].isdigit()
            and next(iter(processes)).startswith(f"{ready['pid']}-"))
        checks["distinct_invocations"] = [s["ros2.invocation"] for s in by_invocation] == ["1", "2", "3"]
        checks["distinct_span_ids"] = len({s["span_id"] for s in spans}) == 3
    entries, exits, suspensions, completions = [], [], [], []
    for step in KINDS:
        group = [r for r in rows if r["step"] == step]
        events = {r["event"]: r for r in group}
        checks[f"sequence_{step}"] = [r["event"] for r in group] == EVENTS[step]
        entry, pause, suspended, end = (events[key] for key in ("entry", "await", "suspended", "exit"))
        finish = events["unwind" if step == 3 else "resumed"]
        release = events[{1: "set_result", 2: "cancel_future", 3: "cancel_task"}[step]]
        terminal = events["terminal"]
        checks[f"function_{step}"] = (
            entry["argument"] == "UInt8" and pause["checksum"] == sum(range(2048)) * step
            and not suspended["task_executing"] and terminal["task_exception"] == "None"
            and terminal["task_result"] is None and terminal["task_cancelled"] == (step == 3)
            and terminal["task_done"] == (step != 3) and terminal["future_done"] == (step != 2)
            and terminal["future_cancelled"] == (step == 2)
            and terminal["future_result"] == {1: "wheel tick complete", 2: None, 3: "late wheel tick"}[step])
        if step == 3:
            state = events["task_cancel_received"]
            checks["handler_cancel_unwinds_callable"] = (finish["exception"] == "GeneratorExit"
                                                         and state["cancelled"] and not state["awaited_future_done"]
                                                         and not state["awaited_future_cancelled"])
        else:
            checks[f"return_{step}"] = (finish["value"] == terminal["future_result"]
                                       and finish["awaited_future_cancelled"] == (step == 2)
                                       and events["return"]["checksum"] == pause["checksum"])
        total = end["steady_hi"] - entry["steady_lo"]
        gated = release["steady_lo"] - suspended["steady_hi"]
        phase = {"witness_elapsed_ns": total, "await_to_resume_or_unwind_ns": finish["steady_lo"] - pause["steady_hi"],
                 "confirmed_suspended_ns": gated, "pre_await_elapsed_ns": pause["steady_hi"] - entry["steady_lo"],
                 "post_resume_or_unwind_elapsed_ns": end["steady_hi"] - finish["steady_lo"],
                 "pre_await_thread_cpu_ns": pause["thread_cpu"] - entry["thread_cpu"],
                 "post_resume_or_unwind_thread_cpu_ns": end["thread_cpu"] - finish["thread_cpu"]}
        checks[f"pause_{step}"] = gated >= MIN_PAUSE_NS
        checks[f"runnable_segments_{step}"] = (entry["thread"] == pause["thread"] and finish["thread"] == end["thread"]
                                               and phase["pre_await_thread_cpu_ns"] > 0
                                               and phase["post_resume_or_unwind_thread_cpu_ns"] >= 0)
        if traced and len(by_invocation) == 3:
            s = by_invocation[step - 1]
            duration = s["end"] - s["start"]
            phase.update(otlp_elapsed_ns=duration, absolute_duration_error_ns=abs(duration - total),
                         start_error_ns=s["start"] - entry["unix"], end_error_ns=s["end"] - end["unix"])
            checks[f"span_{step}"] = (s["name"] == "ros2.callback.invoke" and s["status"] == 0
                                       and all(s.get(k) == v for k, v in LABELS.items())
                                       and s.get("ros2.outcome") == ("cancelled" if step == 3 else "ok")
                                       and s["resource"].get("ros2.scope") == scope and s["resource"].get("service.instance.id") == scope)
            checks[f"placement_and_duration_{step}"] = (
                phase["absolute_duration_error_ns"] <= TOLERANCE_NS and abs(phase["start_error_ns"]) <= TOLERANCE_NS
                and abs(phase["end_error_ns"]) <= TOLERANCE_NS and s["start"] <= suspended["unix"] < release["unix"] <= s["end"])
        intervals[step] = phase
        entries.append(entry["steady_hi"])
        exits.append(end["steady_lo"])
        suspensions.append(suspended["steady_hi"])
        completions.append(release["steady_lo"])
    checks["nested_lifetimes"] = entries == sorted(entries) and exits[1] < exits[2] < exits[0]
    checks["concurrent_suspension"] = min(completions) - max(suspensions) >= MIN_PAUSE_NS
    return checks, intervals


def run_case(product, fixture, out, mode, executor, domain, scope, receiver, start_agent):
    out.mkdir()
    wheel = out / "wheel.ndjson"
    traced = mode == "traced"
    cmd = [sys.executable]
    if traced:
        cmd.extend([str(product / "launch/roskva.py"), "run", "--strict"])
    cmd.extend([str(fixture), executor, str(wheel)])
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ROSKVA_", "OTEL_"))}
    env.update(ROS_DOMAIN_ID=str(domain), ROS_AUTOMATIC_DISCOVERY_RANGE="LOCALHOST", ROSKVA_SCOPE=scope,
               ROSKVA_INSTANCE=scope, ROSKVA_SAMPLE_RATE="1", ROSKVA_TOKEN=secrets.token_hex(32),
               ROSKVA_PORT=str(port), OTEL_EXPORTER_OTLP_ENDPOINT=f"http://127.0.0.1:{receiver.server_port}",
               NO_PROXY="127.0.0.1")
    with receiver.changed:
        start = len(receiver.signals)
    result = {"command": cmd, "scope": scope, "domain": domain, "mode": mode, "executor": executor}
    checks, errors, agent = {}, [], None
    try:
        agent = start_agent(product / "roskva-agent", env)
        proc = subprocess.run(cmd, cwd=product, env=env, capture_output=True, text=True, timeout=20)
        result.update(returncode=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)
        checks["workload_exit"] = proc.returncode == 0
        checks["activation"] = ("rclpy callable capture active" in proc.stderr) == traced
        if traced and proc.returncode == 0:
            with receiver.changed:
                checks["export_before_deadline"] = receiver.changed.wait_for(
                    lambda: len(timer_spans(receiver.signals[start:])) >= 3
                    and any(p["count"] >= 3 for p in histogram(receiver.signals[start:])), timeout=8)
    except Exception as exc:
        errors.append(repr(exc))
    finally:
        if agent is not None:
            agent.send_signal(signal.SIGINT)
            try:
                checks["agent_exit"] = agent.wait(timeout=8) == 0
            except subprocess.TimeoutExpired:
                agent.kill()
                agent.wait()
                checks["agent_exit"] = False
        with receiver.changed:
            signals = list(receiver.signals[start:])
        with (out / "otlp.ndjson").open("x") as stream:
            for path, body in signals:
                stream.write(json.dumps({"path": path, "protobuf_base64": base64.b64encode(body).decode()}) + "\n")
    try:
        spans, hist = timer_spans(signals), histogram(signals)
        result.update(spans=spans, histogram_points=hist)
        rows = [json.loads(line) for line in wheel.read_text().splitlines()]
        score, intervals = analyze(rows, spans, hist, traced, scope, executor)
        checks.update(score)
        result["intervals"] = intervals
    except Exception as exc:
        errors.append(repr(exc))
    result.update(checks=checks, errors=errors, verdict="pass" if not errors and all(checks.values()) else "fail")
    write_json(out / "result.json", result)
    return result["verdict"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--product-root", type=Path, required=True)
    parser.add_argument("--reference-archive", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--domain", type=int, default=98)
    args = parser.parse_args()
    product = args.product_root.resolve(strict=True)
    fixture = Path(__file__).resolve().with_name("async_wheel.py")
    sys.path.insert(0, str(product / "verification"))
    from recovery_smoke import Receiver, ThreadingHTTPServer, start_agent
    import rclpy.task
    import rclpy.executors

    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    files = [Path(__file__).resolve(), fixture, fixture.with_name("startup_smoke.py"), product / "roskva-agent",
             product / "launch/roskva.py", product / "launch/rclpy_provider.py", product / "shared_io/roskva_wire.py",
             *adapter_files(product), product / "verification/recovery_smoke.py", args.reference_archive.resolve(strict=True),
             Path(rclpy.task.__file__), Path(rclpy.executors.__file__), *sorted((product / "launch/profiles").glob("*.json"))]
    before = {str(f): digest(f) for f in files}
    profile = json.loads(subprocess.check_output([sys.executable, str(product / "launch/roskva.py"), "profile"]))
    cases = [(mode, executor) for executor in ("single", "multi") for mode in ("stock", "traced")]
    run_id = secrets.token_hex(4)
    write_json(out / "manifest.json", {"command": [sys.executable, *sys.argv], "hashes_before": before, "profile": profile,
               "platform": platform.platform(), "architecture": platform.machine(), "cases": cases, "run_id": run_id,
               "absolute_endpoint_and_duration_tolerance_ns": TOLERANCE_NS, "minimum_proven_suspend_ns": MIN_PAUSE_NS,
               "trial_timeout_s": 20, "export_timeout_s": 8, "sample_rate": 1})
    verdicts = {}
    with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as receiver:
        receiver.changed, receiver.signals = threading.Condition(), []
        thread = threading.Thread(target=receiver.serve_forever, daemon=True)
        thread.start()
        try:
            for i, (mode, executor) in enumerate(cases):
                name = f"{mode}-{executor}"
                verdicts[name] = run_case(product, fixture, out / name, mode, executor, args.domain + i,
                                          f"async-{run_id}-{name}", receiver, start_agent)
        finally:
            receiver.shutdown()
            thread.join()
    after = {str(f): digest(f) for f in files}
    write_json(out / "result.json", {"cases": verdicts, "hashes_after": after, "unchanged": before == after})
    print(json.dumps(verdicts))
    return int("fail" in verdicts.values() or before != after)


if __name__ == "__main__":
    raise SystemExit(main())
