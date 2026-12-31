# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Replay a small agent fixture and verify each signal through Grafana's data sources."""

import argparse
from datetime import datetime, timezone
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import uuid4


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from shared_io.export_probe import fixture

SCOPE = "lgtm-smoke"


def read_json(grafana, path, params=None):
    query = "?" + urlencode(params) if params else ""
    with urlopen(Request(grafana + path + query, headers={"Accept": "application/json"}), timeout=5) as response:
        return json.load(response)


def dashboard_contract(dashboard):
    """Compare the loaded queries with this install, ignoring Grafana-owned revision numbers."""
    controls = [v["name"] for v in dashboard["templating"]["list"]]
    targets = {
        (panel["id"], target["refId"]): (
            panel["type"], panel["datasource"]["uid"], target.get("expr", target.get("query")),
        )
        for panel in dashboard["panels"] for target in panel["targets"]
    }
    return dashboard["uid"], controls, targets


def write_evidence(output, agent, scope, observations):
    if output:
        result = {"utc": datetime.now(timezone.utc).isoformat(), "scope": scope,
                  "platform": platform.platform(), "agent_sha256": hashlib.sha256(agent.read_bytes()).hexdigest(),
                  "observations": observations}
        output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")


def check_sources(grafana, start, token, observations):
    grafana_proxy = "/api/datasources/proxy/uid/"
    now = time.time_ns()
    selector = 'ros2_graph_nodes{ros2_scope="lgtm-smoke"}'
    # Vector matching also verifies the underlying gauge was ingested during this run.
    promql = f"({selector} == 2) and (timestamp({selector}) >= {start // 1_000_000_000})"
    metrics = read_json(grafana, grafana_proxy + "mimir/api/v1/query", {"query": promql})
    if not metrics["data"]["result"]:
        return "waiting for the current graph gauge in Mimir"
    observations["graph"] = {"query": promql, "samples": [row["value"] for row in metrics["data"]["result"]]}
    logql = '{service_name="roskva-agent",ros2_scope="lgtm-smoke"} |= ' + json.dumps(token)
    logs = read_json(grafana, grafana_proxy + "loki/loki/api/v1/query_range",
                     {"query": logql, "start": start - 1_000_000, "end": now})
    matching = [row[:2] for stream in logs["data"]["result"] for row in stream["values"] if row[1] == token]
    if not matching:
        return "waiting for the matching warning in Loki"
    observations["warning"] = {"query": logql, "samples": matching}
    traceql = ('{resource.ros2.scope = "lgtm-smoke" && name = "ros2.executor.dispatch"'
               ' && span.ros2.invocation = "' + token + '"}')
    traces = read_json(grafana, grafana_proxy + "tempo/api/search", {"q": traceql,
                       "start": start // 1_000_000_000 - 1, "end": now // 1_000_000_000 + 1})
    if not traces.get("traces"):
        return "waiting for the matching dispatch span in Tempo"
    observations["dispatch"] = {"query": traceql, "trace_ids": [row["traceID"] for row in traces["traces"]]}
    return None


def main():
    root = Path(__file__).resolve().parent.parent
    exe = "roskva-agent.exe" if os.name == "nt" else "roskva-agent"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", type=Path, default=root / "target" / "debug" / exe)
    parser.add_argument("--grafana", default="http://127.0.0.1:3000")
    parser.add_argument("--gateway", default="http://127.0.0.1:4318")
    parser.add_argument("--timeout", type=int, default=120, help="backend readiness/query timeout in seconds")
    parser.add_argument("--out", type=Path, help="write the observed query results and executable hash")
    args = parser.parse_args()
    if not args.agent.is_file() or args.timeout < 1:
        parser.error("build the Rust agent or supply --agent and a positive timeout")
    grafana = args.grafana.rstrip("/")
    definition = Path(__file__).resolve().parent / "grafana/dashboards/ros2.json"
    expected = dashboard_contract(json.loads(definition.read_bytes()))
    deadline = time.monotonic() + args.timeout
    while True:
        try:
            dashboard = read_json(grafana, "/api/dashboards/uid/ros2-observation")
            if dashboard_contract(dashboard["dashboard"]) == expected:
                break
        except (OSError, HTTPException, KeyError, ValueError):
            pass
        if time.monotonic() >= deadline:
            sys.exit("Grafana did not serve the provisioned dashboard before the deadline")
        time.sleep(1)
    token = "roskva-smoke-" + uuid4().hex
    start = time.time_ns()
    # Isolate the demo from other OTLP routing, credentials and sampling policies.
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OTEL_", "ROSKVA_"))}
    env.update(OTEL_EXPORTER_OTLP_ENDPOINT=args.gateway, ROSKVA_SCOPE=SCOPE, ROSKVA_ROBOT="wheel",
               ROSKVA_INSTANCE="wheel-smoke")
    lines = "".join(json.dumps(event) + "\n" for event in fixture(start, token))
    subprocess.run([str(args.agent.resolve()), "replay"], input=lines, text=True, env=env,
                   check=True, timeout=args.timeout)
    deadline = time.monotonic() + args.timeout
    observations = {}
    while True:
        try:
            pending = check_sources(grafana, start, token, observations)
        except (OSError, HTTPException, KeyError, ValueError) as error:
            pending = f"backend query error: {error}"
        if pending is None:
            write_evidence(args.out, args.agent, SCOPE, observations)
            print("Verified graph gauge, warning and dispatch span through Grafana. Run:", token)
            return
        if time.monotonic() >= deadline:
            sys.exit(pending)
        time.sleep(2)


if __name__ == "__main__":
    main()
