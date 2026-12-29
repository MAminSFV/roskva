# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Compare a retained local operator snapshot and independently timestamped calls with the raw trial."""
import argparse
import base64
from collections import defaultdict
import hashlib
import json
from pathlib import Path
from urllib.parse import urlsplit

SIGNALS = ("logs", "metrics", "traces")
ROUTE = "/operator_wheel/add"


def audit(root):
    def load(name):
        return json.loads((root / name).read_bytes())
    def rows(name):
        return list(map(json.loads, (root / name).read_text().splitlines()))

    meta, run, raw = load("manifest.json"), load("result.json"), load("status.json")
    snapshots = {k: v.get("document", {}) for k, v in raw.items()}
    wheel, packets, local, windows = (rows(name + ".ndjson") for name in ("wheel", "otlp", "local", "phases"))
    phases = {r["phase"]: r for r in windows}
    checks = {}
    processes = {r["name"]: r["pid"] for r in wheel if r["event"] == "process_start"}
    cases = {r["id"]: r for r in wheel if r["event"] == "request"}
    replies = {r["id"]: r for r in wheel if r["event"] == "reply"}
    public = []
    for row in local:
        if row["line"].startswith("{"):
            try:
                report = json.loads(row["line"])
            except ValueError:
                continue
            public.append((row["source"], report))
    provider = [row for source, row in public if source == "wheel" and row.get("event") == "provider_ready"]
    config = [row for source, row in public if source == "observer" and row.get("event") == "observer_config"]
    checks["one_process_per_role"] = processes == run["pids"] and sum(r["event"] == "process_start" for r in wheel) == 3
    checks["all_five_independent_service_replies"] = sorted(cases) == sorted(replies) == [1, 2, 3, 4, 5] and all(
        cases[i]["a"] + cases[i]["b"] == replies[i]["sum"] and cases[i]["unix_ns"] <= replies[i]["unix_ns"]
        for i in cases)
    checks["outage_incompatible_full_sequence"] = [r["index"] for r in wheel if r["event"] == "incompatible_witness"] == list(range(12))
    identity = set()
    boundary_placement = {}
    for phase, index in (("warmup", 1), ("restored_full", 5)):
        spans = [s for packet in packets if packet["phase"] == phase and packet["http_status"] == 200 for s in packet["spans"]]
        client = [s for s in spans if s["name"] == ROUTE]
        server = [s for s in spans if s["attrs"].get("ros2.kind") == "service" and s["attrs"].get("ros2.entity", "").startswith(ROUTE + "#")]
        found = len(client) == len(server) == 1 and index in cases and index in replies
        if found:
            c, s = client[0], server[0]
            before, after = cases[index]["unix_ns"], replies[index]["unix_ns"]
            found = all(before <= span["start"] <= span["end"] <= after for span in (c, s))
            # REQUEST_SENT is itself a client-side introspection event. A fast
            # server can already be running when that event is timestamped.
            boundary_placement[phase] = {"driver_send_unix_ns": before, "driver_reply_unix_ns": after,
                "client_event_interval_unix_ns": [c["start"], c["end"]],
                "server_callable_interval_unix_ns": [s["start"], s["end"]],
                "client_event_interval_contains_callable": c["start"] <= s["start"] <= s["end"] <= c["end"]}
            identity.add(s["attrs"]["ros2.process.instance"])
        checks[phase + "_client_and_callable_inside_request_reply"] = found
    checks["stable_provider_incarnation"] = len(identity) == 1 and next(iter(identity)).startswith(str(processes.get("wheel")) + "-")
    checks["installer_profile_bound_to_exercised_wheel"] = (len(provider) == 1 and provider[0].get("process") in identity
        and set(provider[0].get("kinds", [])) == {"timer", "subscription", "service"}
        and provider[0].get("boundary") == "ros2.callback.invoke" and provider[0].get("runtime") == "rclpy"
        and provider[0].get("profile", {}).get("rclpy") == meta["rclpy"]
        and provider[0].get("profile", {}).get("rmw") == meta["rmw"])
    checks["observer_identifies_real_rmw_and_reliability"] = (
        len(config) == 1 and config[0].get("rmw") == meta["rmw"] and config[0].get("topic_qos") == "reliable"
        and config[0].get("domain_id") == meta["domain"])
    outage_attempts = [p for p in packets if p["phase"] == "outage"]
    checks["independent_rejection_and_recovery"] = (
        {p["path"] for p in outage_attempts} == {"/v1/" + signal for signal in SIGNALS}
        and all(p["http_status"] == 503 for p in outage_attempts)
        and all(p["http_status"] == 200 for p in packets if p["phase"].startswith("restored_")))
    checks["outage_duration"] = "restored_partial" in phases and (
        phases["restored_partial"]["monotonic_ns"] - phases["outage"]["monotonic_ns"] >= meta["minimum_outage_s"] * 10**9)
    checks["intended_local_status_phases"] = set(snapshots) == {"before", "during", "after"} and all(
        raw[k]["phase"] == phase and raw[k]["returncode"] == 0 and snapshots[k].get("schema") == 1
        for k, phase in (("before", "full_idle"), ("during", "outage"), ("after", "restored_full")))
    checks["effective_identity_and_sampling"] = bool(snapshots) and all(
        snap.get("sample_rate") == meta["sample_rate"] and snap.get("resource", {}).get("ros2.scope") == meta["scope"]
        and snap.get("resource", {}).get("robot.id") == "wheel" and snap.get("authenticated_producers") == 2
        for snap in snapshots.values())
    def origins_valid(snap):
        origins = snap.get("export_origins", {})
        return (set(origins) == set(SIGNALS) and len(set(origins.values())) == 1
                and all(urlsplit(url).scheme == "http" and urlsplit(url).hostname == "127.0.0.1"
                        and urlsplit(url).port and urlsplit(url).path == urlsplit(url).query == urlsplit(url).fragment == ""
                        and urlsplit(url).username is None and urlsplit(url).password is None for url in origins.values()))
    checks["local_export_origins_sanitized"] = bool(snapshots) and all(origins_valid(snap) for snap in snapshots.values())

    if (root / "routing.json").is_file():
        configured = load("routing.json")
        checks["exact_configured_routes_and_query_redaction"] = all(
            r.get("expected_query") for r in packets) and all(
            snap.get("export_origins") == {k: configured["origin"] for k in SIGNALS} for snap in snapshots.values())
    callback_counts = {}
    loss_counts = {}
    for point, n, srv in (("before", 1, 1), ("during", 1, 4), ("after", 2, 5)):
        snap = snapshots.get(point, {})
        report = snap.get("callbacks", [])
        correct = len(report) == 1 and report[0].get("process") in identity
        src = report[0] if correct else {}
        count = src.get("counts", {})
        checks[point + "_independently_counted_callbacks"] = (correct and src.get("boundary") == "ros2.callback.invoke"
            and src.get("runtime") == "rclpy" and count.get("service") == srv and count.get("subscription") == n
            and count.get("timer", 0) > 0 and 0 <= src.get("last_record_age_ms", 3000) < 2500
            and snap.get("callback_status_omitted_records") == 0)
        callback_counts[point] = count
        export = snap.get("export", {})
        checks[point + "_per_signal_state"] = set(export) == set(SIGNALS) and all(
            export[k].get("last_result") == ("retry_exhausted" if point == "during" else "accepted")
            and (export[k].get("unconfirmed_items", -1) > 0 if point != "before" else export[k].get("unconfirmed_items") == 0)
            for k in SIGNALS)
        loss_counts[point] = {k: export.get(k, {}).get("unconfirmed_items", -1) for k in SIGNALS}
    checks["cumulative_visible_outage_loss"] = all(loss_counts["after"][k] >= loss_counts["during"][k] > 0 for k in SIGNALS)
    checks["fresh_timer_progress_across_failure"] = (0 < callback_counts["before"].get("timer", 0)
        < callback_counts["during"].get("timer", 0) < callback_counts["after"].get("timer", 0))
    # An OTLP body is immutable over the exporter's attempts. Count a lost
    # item once for a terminal 3x503 batch, never once per HTTP attempt. A
    # partially retried batch which then receives 200 belongs to acceptance.
    batches = defaultdict(list)
    for packet in packets:
        raw_body = base64.b64decode(packet.get("protobuf_base64", ""), validate=True)
        batches[(packet["path"].rsplit("/", 1)[-1], hashlib.sha256(raw_body).hexdigest())].append(packet)
    terminal = {signal: 0 for signal in SIGNALS}
    complete_attempts = True
    for (signal, _), attempts in batches.items():
        replies_seen = [packet["http_status"] for packet in attempts]
        if replies_seen == [503, 503, 503]:
            terminal[signal] += len(attempts[0][signal if signal != "traces" else "spans"])
        elif replies_seen not in ([200], [503, 200], [503, 503, 200]):
            complete_attempts = False
    checks["bounded_attempts_and_finite_terminal_loss"] = complete_attempts and all(terminal.values())
    checks["exact_final_local_unconfirmed_items"] = loss_counts["after"] == terminal
    health = max((m["value"] for p in packets if p["http_status"] == 200 and p["phase"].startswith("restored_")
                  for m in p["metrics"] if m["name"] == "ros2.collection.events" and m["labels"] == {"reason": "export_failed"}),
                 default=0)
    checks["exact_recovered_health_count"] = health == sum(terminal.values()) > 0
    checks["no_reported_disclosures"] = not run["redaction_findings"] and all(p["authorized"] and not p["redactions"] for p in packets)
    checks["all_original_controls"] = not run["errors"] and all(run["checks"].values())
    return {"checks": checks, "status_callback_counts": callback_counts, "unconfirmed_items_by_signal": loss_counts,
            "terminally_rejected_request_items": terminal, "final_upstream_failed_item_count": health,
            "outage_attempts_by_signal": {k: sum(p["path"] == "/v1/" + k for p in outage_attempts) for k in SIGNALS},
            "provider_incarnations": sorted(identity), "boundary_placement": boundary_placement, "local_lines": len(local), "verdict": "pass" if all(checks.values()) else "fail"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trial", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    result = audit(args.trial)
    result["audit_sha256"] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    with args.out.open("x") as stream:
        stream.write(json.dumps(result, indent=2) + "\n")
    print(result["verdict"])
    raise SystemExit(int(result["verdict"] != "pass"))
