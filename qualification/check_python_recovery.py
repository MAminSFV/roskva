# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Check a sealed wheel's reader counts, replies, native callback identity and loss after agent restart."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
from zipfile import ZipFile

from lgtm.scoped_gate import wire


def score(report, source, archive):
    archive_hash = hashlib.sha256(archive.read_bytes()).hexdigest()
    assert archive_hash == report["archive_sha256"]
    with ZipFile(archive) as pkg:
        profiles = [p for p in pkg.namelist() if p.startswith("launch/profiles/") and p.endswith(".json")
                    and json.loads(pkg.read(p)) == report["profile"]]
        assert len(profiles) == 1
    metrics, spans = wire(source)
    identity = report["namespace"][1:]
    service = [s for s in spans if s["attributes"].get("ros2.kind") == "service"
               and s["name"] == "ros2.callback.invoke" and s["resource"].get("ros2.scope") == identity
               and s["attributes"]["ros2.entity"].split("#")[0] == report["namespace"] + "/add"]
    def find(references):
        keys = Counter(map(tuple, references))
        assert keys and all(count == 1 for count in keys.values()), "duplicate witness invocation"
        selected = [s for s in service if (s["attributes"]["ros2.process.instance"], s["attributes"]["ros2.invocation"]) in keys]
        observed = Counter((s["attributes"]["ros2.process.instance"], s["attributes"]["ros2.invocation"]) for s in selected)
        assert observed == keys, "wire invocations differ from witnessed invocations"
        sessions = {s["resource"]["service.instance.id"] for s in selected}
        assert len(sessions) == 1
        return sessions.pop(), selected

    previous, before = find(report["before"])
    replacement, after = find(report["after"])
    assert previous != replacement and all(s["start"] >= report["fresh_after_unix_ns"] for s in after)
    processes = {s["attributes"]["ros2.process.instance"] for s in before + after}
    assert len(processes) == 1 and processes.pop().startswith(str(report["workload_pid"]) + "-")
    counts = {}
    for name, resource, labels, _, value in metrics:
        if (name == "ros2.collection.events" and resource.get("ros2.scope") == identity
                and resource.get("service.instance.id") == replacement):
            reason = labels["reason"]
            counts[reason] = max(counts.get(reason, 0), value)
    assert report["reader_counts"] == [1, 2, 1]
    ticks = report["tick_witness"]
    assert [r["value"] for r in ticks] == list(range(101, 110))
    assert all(r["publish_ns"] < r["feedback_ns"] for r in ticks)
    assert all(report["agent_kill_ns"] < r["publish_ns"] < r["feedback_ns"] < report["agent_restart_ns"]
               for r in ticks if 103 <= r["value"] <= 108)
    assert report["agent_restart_ns"] < ticks[-1]["publish_ns"]
    assert set(range(101, 110)) <= set(report["wheel_feedback"])
    assert report["service_replies"][4:364] == list(range(1001, 1361))
    assert report["pending_call_reply"] == 197 and report["recovery_s"] <= report["deadline_s"] == 12
    known = counts.get("producer_queue_full", 0)
    gap = {key: counts[key] for key in ("producer_connection_gap", "producer_uncertain_delivery") if counts.get(key, 0)}
    assert known > 0 and gap, counts
    return {"verdict": "pass", "archive_sha256": archive_hash, "profile": profiles[0],
            "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(), "before_agent": previous,
            "replacement_agent": replacement, "reader_counts": report["reader_counts"],
            "offline_pressure_replies": 360, "offline_witnessed_ticks": 6, "known_queue_drops": known, "delivery_gap_indicators": gap,
            "recovery_s": report["recovery_s"]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("result", "wire", "archive", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    if not __debug__:
        parser.error("enable assertions")
    result = score(json.loads(args.result.read_bytes()), args.wire, args.archive)
    with args.out.open("x") as stream:
        stream.write(json.dumps(result, indent=2) + "\n")
