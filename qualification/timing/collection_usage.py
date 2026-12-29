# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Sample collection processes and count OTLP request bodies during the wheel benchmark."""
from collections import Counter
import os
from pathlib import Path
import sys
import threading
import time


def process_reading(pid):
    if sys.platform.startswith("linux"):
        root = Path("/proc", str(pid))
        # The comm field can contain spaces and ')' characters.
        fields = (root / "stat").read_text().rsplit(")", 1)[1].split()
        cpu_seconds = (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")
        rss_bytes = int(fields[21]) * os.sysconf("SC_PAGE_SIZE")
        return cpu_seconds, rss_bytes
    import psutil  # Test-only dependency on hosts without Linux procfs.
    try:
        process = psutil.Process(pid)
        cpu = process.cpu_times()
        return cpu.user + cpu.system, process.memory_info().rss
    except psutil.Error as exc:
        raise OSError("collection process data unavailable") from exc


def note_request(server, route, length):
    with server.changed:
        server.otlp_body_bytes[route] += length
        server.otlp_requests[route] += 1


def traffic_snapshot(receiver):
    with receiver.changed:
        return receiver.otlp_body_bytes.copy(), receiver.otlp_requests.copy()


class CollectionUsage:
    """Observe the named processes from command start through command completion."""
    def __init__(self, processes, receiver, interval_s=0.1):
        self.processes = dict(processes)
        self.receiver = receiver
        self.interval_s = interval_s
        self.samples = []
        self.unavailable = {}
        self.stop = threading.Event()

    def sample(self):
        row = {}
        for name, pid in self.processes.items():
            if name in self.unavailable:
                continue
            try:
                row[name] = process_reading(pid)
            except (ImportError, OSError, ValueError, IndexError) as exc:
                self.unavailable[name] = type(exc).__name__
        self.samples.append((time.monotonic_ns(), row))

    def sample_periodically(self):
        while not self.stop.wait(self.interval_s):
            self.sample()

    def __enter__(self):
        self.initial_traffic = traffic_snapshot(self.receiver)
        self.sample()
        self.worker = threading.Thread(target=self.sample_periodically, daemon=True)
        self.worker.start()
        return self

    def __exit__(self, *_):
        self.stop.set()
        self.worker.join()
        self.sample()
        self.final_traffic = traffic_snapshot(self.receiver)

    def report(self):
        begin, first = self.samples[0]
        end, last = self.samples[-1]
        readings = {}
        for name in self.processes:
            if name in self.unavailable:
                readings[name] = {"unavailable": self.unavailable[name]}
                continue
            delta = last[name][0] - first[name][0]
            readings[name] = {"cpu_seconds": delta, "cpu_percent_one_core": 100 * delta * 1e9 / (end - begin),
                              "sampled_peak_rss_bytes": max(row[name][1] for _, row in self.samples)}
        return {"window": "benchmark subprocess lifetime including startup and shutdown",
                "gateway_process": "loopback OTLP receiver and its benchmark orchestration thread",
                "begin_monotonic_ns": begin, "end_monotonic_ns": end, "samples": len(self.samples),
                "sample_interval_s": self.interval_s, "processes": readings,
                "otlp_request_body_bytes": dict(self.final_traffic[0] - self.initial_traffic[0]),
                "otlp_requests": dict(self.final_traffic[1] - self.initial_traffic[1])}


def enable_traffic_counts(receiver):
    receiver.otlp_body_bytes = Counter()
    receiver.otlp_requests = Counter()
