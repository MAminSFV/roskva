# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Query native recovery health and both sides of a real agent restart through Grafana."""
import argparse
import hashlib
import json
from pathlib import Path
from zipfile import ZipFile

from scoped_gate import Queries, digest, packet_rows, post, save, wire


def qualify(args):
    run = json.loads(args.receipt.read_bytes())
    with ZipFile(args.companion) as package:
        profile = json.loads(package.read("profile.json"))["runtime"]
        assert profile["rmw"] == run["rmw"]
        assert profile["provider"] == run["provider_sha256"] == hashlib.sha256(package.read("lib/librclcpp.so")).hexdigest()
    with ZipFile(args.core) as package:
        assert hashlib.sha256(package.read("roskva-agent")).hexdigest() == run["agent_sha256"]
    metrics, spans = wire(args.wire)
    old, new = run["first_agent_instance"], run["new_agent_instance"]
    assert new != old and run["before"]["process"] == run["fresh_post_restart"]["process"]
    checks = Queries(args.out)
    sent = []
    for route, body in packet_rows(args.wire):
        sent.append({"route": route, "status": post(route, body), "body_sha256": hashlib.sha256(body).hexdigest()})
    save(args.out / "replay.json", sent)
    for reason, value in (("native_capture_loss", run["known_capture_losses"]),
                          ("producer_connection_gap", run["reported_connection_gaps"])):
        points = [(time_ns, count) for name, res, dims, time_ns, count in metrics
                  if name == "ros2.collection.events" and res["service.instance.id"] == new and dims == {"reason": reason}]
        time_ns, count = max(points)
        assert count == value and value > 0
        checks.point(reason, "ros2_collection_events", {"instance": new, "reason": reason}, time_ns, value)
    for label, session, witness in (("before", old, run["before"]), ("after", new, run["fresh_post_restart"])):
        matches = [s for s in spans if s["resource"]["service.instance.id"] == session
                   and s["attributes"].get("ros2.invocation") == witness["invocation"]
                   and s["attributes"].get("ros2.process.instance") == witness["process"]
                   and s["name"] == "ros2.executor.dispatch" and s["attributes"].get("ros2.entity") == "/wheel/ticks"]
        span, = matches
        assert span["start"] == witness["start_unix_ns"]
        selector = '{resource.service.instance.id = ' + json.dumps(session) + ' && span.ros2.invocation = ' + json.dumps(witness["invocation"]) + ' && name = "ros2.executor.dispatch"}'
        checks.traces(label, selector, {span["trace_id"]: span}, replayed=True)
    save(args.out / "receipt.json", {"verdict": "pass", "rmw": run["rmw"], "archive_sha256": digest(args.companion),
         "core_sha256": digest(args.core), "wire_sha256": digest(args.wire), "witness_sha256": digest(args.receipt),
         "known_lost_records": run["known_capture_losses"], "connection_gaps": run["reported_connection_gaps"]})


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for arg in ("wire", "receipt", "companion", "core", "out"):
        p.add_argument("--" + arg, type=Path, required=True)
    if not __debug__:
        p.error("enable assertions to run the gate")
    qualify(p.parse_args())
