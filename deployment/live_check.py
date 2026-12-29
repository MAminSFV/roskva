# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Verify a real ROS graph, tick warning, and service call in LGTM through Grafana."""

import argparse
from http.client import HTTPException
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from uuid import uuid4

from check import read_json, write_evidence


def query(grafana, scope, namespace, start, observations):
    proxy = "/api/datasources/proxy/uid/"
    selector = '{ros2_scope=' + json.dumps(scope) + '}'
    for name, expected in [("ros2_graph_nodes", 2), ("ros2_topic_observed_messages", 1)]:
        promql = name + selector + " >= " + str(expected)
        metrics = read_json(grafana, proxy + "mimir/api/v1/query", {"query": promql})
        if not metrics["data"]["result"]:
            return "waiting for " + name
        observations[name] = {"query": promql, "samples": [row["value"] for row in metrics["data"]["result"]]}
    logql = '{service_name="roskva-agent",ros2_scope=' + json.dumps(scope) + '} |= "wheel smoke tick received"'
    logs = read_json(grafana, proxy + "loki/loki/api/v1/query_range",
                     {"query": logql, "start": start, "end": time.time_ns()})
    matching = [row[:2] for stream in logs["data"]["result"] for row in stream["values"]
                if row[1] == "wheel smoke tick received"]
    if not matching:
        return "waiting for the live wheel warning"
    observations["warning"] = {"query": logql, "samples": matching}
    traceql = ('{resource.ros2.scope = ' + json.dumps(scope) + ' && span.ros2.service = '
               + json.dumps(namespace + "/add") + ' && kind = client}')
    traces = read_json(grafana, proxy + "tempo/api/search", {"q": traceql, "start": start // 10**9 - 1,
                       "end": time.time_ns() // 10**9 + 1})
    if not traces.get("traces"):
        return "waiting for the live AddTwoInts client span"
    observations["client_span"] = {"query": traceql, "trace_ids": [row["traceID"] for row in traces["traces"]]}
    return None


def main():
    root = Path(__file__).resolve().parent.parent
    exe = "roskva-agent.exe" if os.name == "nt" else "roskva-agent"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", type=Path, default=root / "target/debug" / exe)
    parser.add_argument("--grafana", default="http://127.0.0.1:3000")
    parser.add_argument("--gateway", default="http://127.0.0.1:4318")
    parser.add_argument("--timeout", type=int, default=120)
    parser.add_argument("--out", type=Path, help="write the observed query results and executable hash")
    args = parser.parse_args()
    if not args.agent.is_file() or args.timeout <= 0:
        parser.error("provide the built Rust agent and a positive timeout")
    suffix = uuid4().hex[:12]
    scope = "live-" + suffix
    namespace = "/wheel_" + suffix
    # The agent requires a specific port. A competing bind is surfaced as an agent failure.
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ROSKVA_", "OTEL_"))}
    env.update(ROSKVA_TOKEN=uuid4().hex, ROSKVA_PORT=str(port), ROSKVA_SCOPE=scope,
               ROSKVA_INSTANCE="wheel-" + suffix, OTEL_EXPORTER_OTLP_ENDPOINT=args.gateway)
    start = time.time_ns()
    agent = subprocess.Popen([str(args.agent.resolve()), "serve"], env=env)
    try:
        subprocess.run([sys.executable, "-m", "observer.ros_smoke", "--namespace", namespace, "--forward"],
                       env=env, cwd=root, check=True, timeout=50)
        deadline = time.monotonic() + args.timeout
        observations = {}
        while agent.poll() is None:
            try:
                pending = query(args.grafana.rstrip("/"), scope, namespace, start, observations)
            except (OSError, HTTPException, KeyError, ValueError) as exc:
                pending = f"Grafana backend query error: {exc}"
            if pending is None:
                write_evidence(args.out, args.agent, scope, observations)
                print(f"Verified live ROS graph, topic, warning and client span in LGTM (scope {scope}).")
                return
            if time.monotonic() >= deadline:
                sys.exit(pending)
            time.sleep(2)
        sys.exit(f"live ROS agent exited early with status {agent.returncode}")
    finally:
        agent.terminate()
        try:
            agent.wait(timeout=5)
        except subprocess.TimeoutExpired:
            agent.kill()
            agent.wait()


if __name__ == "__main__":
    main()
