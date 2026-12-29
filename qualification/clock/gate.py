# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Read the harness's local OTLP receiver and retain a before/after readiness record."""

import json
from pathlib import Path
import time
from urllib.request import urlopen

GATE_SECONDS = 12
EXPORT_WAIT_SECONDS = 2.2


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def read_receiver(port):
    with urlopen(f"http://127.0.0.1:{port}/clock-evidence", timeout=2) as response:
        return json.load(response)


class Gate:
    def __init__(self, port, path):
        self.port = port
        self.path = Path(path)
        self.history = {"attempts": [], "baseline": None}
        write_json(self.path, self.history)

    def step(self, name, client, mode, rate, publish):
        """Exercise one identified client until its actual wire evidence and log are present."""
        deadline = time.monotonic() + GATE_SECONDS
        while time.monotonic() < deadline:
            before = read_receiver(self.port)
            row = {"service": name, "client": client, "before": before}
            self.history["attempts"].append(row)
            write_json(self.path, self.history)
            marker, events = publish(len(self.history["attempts"]), deadline)
            row.update(marker=marker, witnessed=events)
            write_json(self.path, self.history)
            until = min(deadline, time.monotonic()+EXPORT_WAIT_SECONDS)
            while time.monotonic() < until:
                after = read_receiver(self.port)
                row["after"] = after
                exact_pair = (len(events) == 2 and [e["phase"] for e in events] == ["request", "response"]
                              and len({(e["service"], e["gid"], e["sequence"]) for e in events}) == 1)
                if not exact_pair:
                    service_pass = False
                elif mode == "unix":
                    interval = [name, events[0]["stamp_ns"], events[1]["stamp_ns"]]
                    measured = after["histogram_counts"].get(name, 0) >= before["histogram_counts"].get(name, 0) + 1
                    sampled = (interval in after["spans"] if rate else
                               after["health"].get("sampled_out", 0) >= before["health"].get("sampled_out", 0) + 1)
                    service_pass = measured and sampled
                else:
                    # This scoped diagnostic is unlabeled. Submit exactly one client pair
                    # at a time with a fresh log marker, then inspect the cumulative delta.
                    service_pass = after["health"].get("service_clock", 0) == before["health"].get("service_clock", 0) + 2
                if service_pass and marker in after["logs"]:
                    row["ready"] = True
                    write_json(self.path, self.history)
                    return
                time.sleep(0.1)
            row["ready"] = False
            write_json(self.path, self.history)
        raise RuntimeError("no OTLP service and rosout readiness for " + name)

    def seal(self):
        """Require a quiet cumulative export cycle after all readiness calls have finished."""
        deadline = time.monotonic() + GATE_SECONDS
        first = read_receiver(self.port)
        initial = first["metrics_exports"]
        def scored_fields(snapshot):
            return [snapshot["spans"], snapshot["histogram_counts"], snapshot["health"].get("service_clock", 0),
                    snapshot["health"].get("sampled_out", 0), snapshot["logs"]]
        while time.monotonic() < deadline:
            now = read_receiver(self.port)
            if scored_fields(first) != scored_fields(now):
                first, initial = now, now["metrics_exports"]
            elif now["metrics_exports"] >= initial + 2:
                self.history["baseline"] = now
                write_json(self.path, self.history)
                return
            time.sleep(0.1)
        raise RuntimeError("pre-scoring OTLP counts did not settle")
