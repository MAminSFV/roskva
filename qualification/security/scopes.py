# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Run two independently instrumented ROS domains with duplicate local identities."""

import argparse
import base64
from contextlib import ExitStack
from datetime import datetime, timezone
import hashlib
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
import time

from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

ROOT = Path(__file__).resolve().parents[2]

TAGS = ("alpha", "beta")
ROUNDS = 16
MAX_SERIES_PER_ROBOT = 28


def labels(attributes):
    return {a.key: getattr(a.value, a.value.WhichOneof("value")) for a in attributes}


def summarize(signals):
    results = {tag: {"series": set(), "peak_packet_series": 0, "resources": {}, "logs": [], "spans": [], "ready_logs": 0,
                     "node_counts": [], "tick_count": 0, "service_count": 0} for tag in TAGS}
    requests = {"/v1/metrics": (ExportMetricsServiceRequest, "resource_metrics", "scope_metrics"),
                "/v1/logs": (ExportLogsServiceRequest, "resource_logs", "scope_logs"),
                "/v1/traces": (ExportTraceServiceRequest, "resource_spans", "scope_spans")}
    for route, data in signals:
        cls, resources, scopes = requests[route]
        for resource in getattr(cls.FromString(data), resources):
            attrs = labels(resource.resource.attributes)
            tag = attrs["robot.id"]
            if tag not in TAGS or attrs["ros2.scope"] != "domain-"+tag or attrs["service.instance.id"] != "agent-"+tag:
                raise AssertionError("mixed or missing resource identity " + str(attrs))
            result = results[tag]
            result["resources"][route] = attrs
            packet_series = set()
            for scope in getattr(resource, scopes):
                if route == "/v1/logs":
                    for row in scope.log_records:
                        if row.body.string_value.startswith("wheel scope marker"):
                            result["logs"].append(row.body.string_value)
                        elif row.body.string_value.startswith('wheel readiness '):
                            if row.body.string_value != 'wheel readiness ' + tag:
                                raise AssertionError('readiness log appeared under a different robot')
                            result['ready_logs'] += 1
                elif route == "/v1/traces":
                    for span in scope.spans:
                        result["spans"].append([span.name, span.start_time_unix_nano, span.end_time_unix_nano])
                else:
                    for metric in scope.metrics:
                        for point in getattr(metric, metric.WhichOneof("data")).data_points:
                            dimensions = labels(point.attributes)
                            key = json.dumps([metric.name, dimensions], sort_keys=True, separators=(",", ":"))
                            packet_series.add(key)
                            if metric.name == "ros2.graph.nodes":
                                result["node_counts"].append(point.as_int)
                            if metric.name == "ros2.topic.observed.messages":
                                if dimensions != {"ros2.topic": "/robot/ticks"}:
                                    raise AssertionError("unexpected selected stream or topic dimensions")
                                result["tick_count"] = max(result["tick_count"], point.as_int)
                            if metric.name == "ros2.service.round_trip.duration":
                                if dimensions != {"ros2.service": "/robot/add"}:
                                    raise AssertionError("unexpected service dimensions")
                                result["service_count"] = max(result["service_count"], point.count)
            result["peak_packet_series"] = max(result["peak_packet_series"], len(packet_series))
            result["series"].update(packet_series)
    for result in results.values():
        result["series"] = [json.loads(key) for key in sorted(result["series"])]
        result["distinct_series"] = len(result["series"])
    return results


def stop(child):
    if child.poll() is None:
        child.kill()
        child.wait(timeout=5)


def expected_spans(events):
    pairs = {}
    for event in events:
        pair = pairs.setdefault((event['gid'], event['sequence']), {})
        assert event['phase'] not in pair
        pair[event['phase']] = event['stamp_ns']
    return [['/robot/add', pair['request'], pair['response']] for pair in pairs.values()]


def save_packets(out, signals):
    with (out / 'otlp.ndjson').open('w') as stream:
        for route, body in signals:
            stream.write(json.dumps({'path': route, 'protobuf_base64': base64.b64encode(body).decode()}) + '\n')


def readiness(receiver, out, workers):
    def wait_for(phase, predicate):
        until = time.monotonic() + 20
        try:
            while time.monotonic() < until and all(p.poll() is None for p in workers):
                with receiver.changed:
                    signals = list(receiver.signals)
                rows = summarize(signals)
                if predicate(rows):
                    return rows
                time.sleep(0.05)
            raise RuntimeError('robot data-plane readiness failed before scoring: ' + phase)
        except Exception as exc:
            with receiver.changed:
                signals = list(receiver.signals)
            save_packets(out, signals)
            partial = {'phase': phase, 'deadline_s': 20, 'exception': str(exc), 'otlp_requests': len(signals),
                       'worker_returncodes': [p.poll() for p in workers]}
            try:
                partial['observations'] = summarize(signals)
            except Exception as decode_error:
                partial['decode_error'] = str(decode_error)
            (out / 'readiness-failure.json').write_text(json.dumps(partial, indent=2) + '\n')
            raise

    wait_for('attributed ROS logs', lambda rows: all(row['ready_logs'] for row in rows.values()))
    (out / 'probe.ready').touch()
    def all_probe_records(rows):
        for tag, row in rows.items():
            path = out / (tag + '-warmup.json')
            if not path.exists():
                return False
            warmup = json.loads(path.read_bytes())
            if (row['tick_count'] != 1 or row['service_count'] != 1 or row['logs']
                    or row['spans'] != expected_spans(warmup['events'])):
                return False
        return True
    rows = wait_for('one tick and independently timestamped service pair per scope', all_probe_records)
    baseline = {tag: {key: row[key] for key in ('ready_logs', 'tick_count', 'service_count', 'spans')}
                for tag, row in rows.items()}
    (out / 'before-counts.json').write_text(json.dumps(baseline, indent=2) + '\n')
    (out / 'score.ready').touch()
    return baseline


def check(output, witness, source, rounds, bound, baseline):
    assert witness["wheel"] == "/robot/wheel" and witness["witness"] == "/robot/witness"
    assert len(witness["graph"]) == rounds and len({row["topic"] for row in witness["graph"]}) == rounds
    transient_ids = {gid for row in witness["graph"] for owner, gid in row["selected_writers"] if owner != "wheel"}
    assert len(transient_ids) == rounds
    assert len(output["resources"]) == 3
    assert output["logs"] == [witness["log_marker"]]
    assert witness["payload_canary"].encode() not in source
    assert all(row["topic"].encode() not in source and row["unselected_readers"] == 0 for row in witness["graph"])
    assert 0 < output["peak_packet_series"] <= output["distinct_series"] <= bound
    assert output["tick_count"] - baseline['tick_count'] == len(witness["ticks"])
    assert witness["active_nodes_during_churn"] in output["node_counts"], output["node_counts"]
    expected = expected_spans(witness['events'])
    assert output["service_count"] - baseline['service_count'] == len(witness["replies"]) == len(expected)
    assert sorted(output["spans"]) == sorted(baseline['spans'] + expected)


def drain_window(receiver, out, workers, baseline):
    deadline = time.monotonic() + 45
    while not all((out / (tag + '-witness.json')).exists() for tag in TAGS):
        if time.monotonic() > deadline or any(p.poll() is not None for p in workers):
            raise RuntimeError('independent witnesses did not finish the scored workload')
        time.sleep(0.05)
    witnesses = {tag: json.loads((out / (tag + '-witness.json')).read_bytes()) for tag in TAGS}
    started = time.monotonic_ns()
    deadline = time.monotonic() + 8
    while True:
        with receiver.changed:
            signals = list(receiver.signals)
        rows = summarize(signals)
        complete = all(
            row['tick_count'] == baseline[tag]['tick_count'] + len(witnesses[tag]['ticks'])
            and row['service_count'] == baseline[tag]['service_count'] + len(witnesses[tag]['replies'])
            and row['logs'] == [witnesses[tag]['log_marker']]
            and sorted(row['spans']) == sorted(baseline[tag]['spans'] + expected_spans(witnesses[tag]['events']))
            for tag, row in rows.items())
        if complete or time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    drain = {'complete': complete, 'deadline_s': 8, 'elapsed_ns': time.monotonic_ns() - started,
             'cumulative': {tag: {key: row[key] for key in ('tick_count', 'service_count', 'logs', 'spans')}
                            for tag, row in rows.items()}}
    (out / 'end-window.json').write_text(json.dumps(drain, indent=2) + '\n')
    (out / 'drain.finished').touch()
    return complete


def exercise(executable, out, first_domain, product_root):
    sys.path.insert(0, str(product_root / 'verification'))
    from recovery_smoke import Receiver, ThreadingHTTPServer, start_agent
    from rclpy.utilities import get_rmw_implementation_identifier
    import importlib.metadata
    out.mkdir(parents=True, exist_ok=False)
    files = [executable, Path(__file__), Path(__file__).with_name("robots.py"), product_root/"observer/__main__.py",
             product_root/"observer/core.py", product_root/"shared_io/roskva_wire.py"]
    manifest = {"time_utc": datetime.now(timezone.utc).isoformat(), "platform": platform.platform(),
                "ros_distro": os.getenv("ROS_DISTRO"), "rmw": get_rmw_implementation_identifier(),
                "python": platform.python_version(), "rclpy": importlib.metadata.version("rclpy"),
                "rounds": ROUNDS, "max_series_per_scope": MAX_SERIES_PER_ROBOT, "first_domain": first_domain,
                "product_root": str(product_root), "measured_after_data_plane_readiness": True,
                "artifacts_sha256": {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in files}}
    # Preserve relative paths because the compatibility modules share basenames.
    manifest["adapter_sha256"] = {
        p.relative_to(product_root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted((product_root / "adapters").rglob("*.py"))
    }
    (out/"manifest.json").write_text(json.dumps(manifest, indent=2)+"\n")
    with ExitStack() as stack:
        receiver = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Receiver))
        receiver.signals, receiver.changed = [], threading.Condition()
        threading.Thread(target=receiver.serve_forever, daemon=True).start()
        stack.callback(receiver.shutdown)
        agents, observers, workloads = [], [], []
        for index, tag in enumerate(TAGS):
            env = {k: v for k, v in os.environ.items() if not k.startswith(("ROSKVA_", "OTEL_"))}
            with socket.socket() as probe:
                probe.bind(("127.0.0.1",0))
                port = probe.getsockname()[1]
            env.update(ROS_DOMAIN_ID=str(first_domain+index), ROS_AUTOMATIC_DISCOVERY_RANGE="LOCALHOST",
                       ROSKVA_PORT=str(port), ROSKVA_TOKEN=secrets.token_hex(32), ROSKVA_SCOPE="domain-"+tag,
                       ROSKVA_ROBOT=tag, ROSKVA_INSTANCE="agent-"+tag, NO_PROXY="127.0.0.1",
                       OTEL_EXPORTER_OTLP_ENDPOINT=f"http://127.0.0.1:{receiver.server_port}")
            agent = start_agent(executable, env)
            stack.callback(stop, agent)
            agents.append(agent)
            diag = stack.enter_context((out/(tag+"-observer.log")).open("w"))
            observer = subprocess.Popen([sys.executable, "-m", "observer", "--interval", "0.1",
                    "--topic", "/robot/ticks=std_msgs/msg/String", "--service", "/robot/add=example_interfaces/srv/AddTwoInts",
                    "--unix-service", "/robot/add"], cwd=product_root, env=env, stdout=diag, stderr=diag)
            stack.callback(stop, observer)
            observers.append(observer)
            for key in list(env):
                if key.startswith(("ROSKVA_", "OTEL_")):
                    del env[key]
            worker = subprocess.Popen([sys.executable, str(Path(__file__).with_name("robots.py")), "--tag",tag,
                "--rounds",str(ROUNDS), "--out",str(out/(tag+"-witness.json"))], cwd=product_root, env=env)
            stack.callback(stop, worker)
            workloads.append(worker)
        baseline = readiness(receiver, out, workloads)
        drain_complete = drain_window(receiver, out, workloads, baseline)
        for worker in workloads:
            if worker.wait(timeout=80) != 0:
                raise RuntimeError("independent ROS witness failed")
        for child in [*observers, *agents]:
            child.send_signal(signal.SIGINT)
            if child.wait(timeout=12) != 0:
                raise RuntimeError("collection child exited abnormally")
        signals = list(receiver.signals)
    data = b"".join(body for _, body in signals)
    results = summarize(signals)
    for tag, values in results.items():
        values['scored_deltas'] = {key: values[key] - baseline[tag][key] for key in ('tick_count', 'service_count')}
    save_packets(out, signals)
    (out/"results.json").write_text(json.dumps(results,indent=2)+"\n")
    for tag, values in results.items():
        check(values,json.loads((out/(tag+"-witness.json")).read_bytes()),data,ROUNDS,MAX_SERIES_PER_ROBOT,baseline[tag])
    if not drain_complete:
        raise RuntimeError('scored OTLP records did not reach the receiver by the drain deadline')
    print("Verified both ROS scopes and service/log identities, private payload exclusion and bounded series union.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--first-domain", type=int, default=153)
    parser.add_argument('--product-root', type=Path, default=ROOT,
                        help='directory containing the extracted observer and verification support')
    options=parser.parse_args()
    if not 0 <= options.first_domain <= 228 or not __debug__:
        parser.error("reserve two valid ROS domains and run Python with assertions enabled")
    exercise(options.agent.resolve(strict=True), options.out.resolve(), options.first_domain, options.product_root.resolve(strict=True))
