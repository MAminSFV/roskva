# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Measure a running gateway and network interfaces around a native 100 Hz wheel command."""
import argparse
import bisect
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import socket
import subprocess
import sys
import threading
import time

COUNTERS = ("rx_bytes", "rx_packets", "tx_bytes", "tx_packets")


def digest(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def save(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


class LinuxCounters:
    def __init__(self, pid):
        self.root = Path("/proc", str(pid))
        self.exe = self.root / "exe"
        self.hz = os.sysconf("SC_CLK_TCK")
        self.page = os.sysconf("SC_PAGE_SIZE")
        self.boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        self.netns = os.readlink("/proc/self/ns/net")

    def process(self):
        def stat():
            return (self.root / "stat").read_bytes().rsplit(b")", 1)[1].split()

        fields = stat()
        if fields[0] in (b"Z", b"X"):
            raise ValueError("gateway exited")
        exe = self.exe.stat()
        identity = {"boot_id": self.boot, "start_ticks": int(fields[19]), "exe": os.readlink(self.exe),
                    "exe_device": exe.st_dev, "exe_inode": exe.st_ino}
        if fields[19] != stat()[19]:
            raise ValueError("gateway PID reused during sample")
        return {"identity": identity, "cpu_user": int(fields[11]), "cpu_system": int(fields[12]),
                "cpu_units_per_second": self.hz, "rss_bytes": int(fields[21]) * self.page}

    def interfaces(self, names):
        table = {}
        for line in Path("/proc/self/net/dev").read_text().splitlines()[2:]:
            device, data = line.rsplit(":", 1)
            table[device.strip()] = [int(v) for v in data.split()]
        result = {}
        for name in names:
            root = Path("/sys/class/net", name)
            interface = {"namespace": self.netns, "index": socket.if_nametoindex(name),
                         "iflink": int((root / "iflink").read_text()), "inode": root.stat().st_ino}
            data = table[name]
            result[name] = {"identity": interface, **dict(zip(COUNTERS, (data[0], data[1], data[8], data[9])))}
        return result


class PsutilCounters:
    def __init__(self, pid):
        import psutil
        self.psutil = psutil
        self.pid = pid
        self.exe = Path(psutil.Process(pid).exe())

    def process(self):
        process = self.psutil.Process(self.pid)
        with process.oneshot():
            cpu, rss = process.cpu_times(), process.memory_info().rss
            identity = {"start_s": process.create_time(), "exe": process.exe()}
        if not process.is_running():
            raise ValueError("gateway exited or PID changed")
        return {"identity": identity, "cpu_user": cpu.user, "cpu_system": cpu.system,
                "cpu_units_per_second": 1, "rss_bytes": rss}

    def interfaces(self, names):
        data = self.psutil.net_io_counters(pernic=True, nowrap=False)
        result = {}
        for name in names:
            row = data[name]
            result[name] = {"identity": {"index": socket.if_nametoindex(name)},
                            **dict(zip(COUNTERS, (row.bytes_recv, row.packets_recv, row.bytes_sent, row.packets_sent)))}
        return result


def take(reader, names):
    row = {"begin_ns": time.monotonic_ns(), "errors": []}
    for key, read in (("process", reader.process), ("interfaces", lambda: reader.interfaces(names))):
        try:
            row[key] = read()
        except Exception as exc:
            row["errors"].append(f"{key}: {type(exc).__name__}: {exc}")
    row["end_ns"] = time.monotonic_ns()
    return row


def summarize(rows, names):
    issues = []
    for row in rows:
        issues.extend(row["errors"])
    if issues or len(rows) < 2:
        return None, sorted(set(issues)) or ["need two complete readings"]
    proc = [r["process"] for r in rows]
    for before, after in zip(proc, proc[1:]):
        if before["identity"] != after["identity"] or before["cpu_units_per_second"] != after["cpu_units_per_second"]:
            issues.append("gateway process identity changed")
        if any(after[key] < before[key] for key in ("cpu_user", "cpu_system")):
            issues.append("gateway CPU counter reset")
    first, last = rows[0], rows[-1]
    # Timestamps bracket each counter read. Use the midpoint to estimate
    # average CPU; raw brackets retain the sampling uncertainty.
    elapsed = ((last["begin_ns"] - first["begin_ns"]) + (last["end_ns"] - first["end_ns"])) / 2e9
    if elapsed <= 0:
        issues.append("invalid observation duration")
    traffic = {}
    for name in names:
        points = [r["interfaces"][name] for r in rows]
        for older, newer in zip(points, points[1:]):
            if newer["identity"] != older["identity"]:
                issues.append(f"{name} interface identity changed")
            if any(newer[key] < older[key] for key in COUNTERS):
                issues.append(f"{name} interface counter reset")
        traffic[name] = {key: points[-1][key] - points[0][key] for key in COUNTERS}
    if issues:
        return None, sorted(set(issues))
    cpu = sum(proc[-1][k] - proc[0][k] for k in ("cpu_user", "cpu_system")) / proc[0]["cpu_units_per_second"]
    return {"elapsed_seconds": elapsed, "gateway_cpu_seconds": cpu, "gateway_cpu_percent_one_core": 100 * cpu / elapsed,
            "gateway_sampled_peak_rss_bytes": max(row["rss_bytes"] for row in proc), "interfaces": traffic}, []


def bracket(rows, witness, limits):
    first, period, uncertainty = (witness[k] for k in ("first_release_ns", "period_ns", "anchor_error_ns"))
    if period != 10_000_000 or not 0 <= uncertainty < period // 2 or limits["periods"] < 2:
        raise ValueError("invalid 100 Hz witness grid")
    start = first - uncertainty
    end = first + period * limits["periods"] + uncertainty
    left = bisect.bisect_right([r["end_ns"] for r in rows], start) - 1
    right = bisect.bisect_left([r["begin_ns"] for r in rows], end)
    if left < 0 or right >= len(rows):
        raise ValueError("sampler did not bracket the complete ROS steady-clock release grid")
    return {"first_sample_index": left, "last_sample_index": right,
            "grid_start_ns": start, "grid_end_ns": end, "expected_releases": limits["periods"],
            "recorded_rows": len(witness["rows"]), "before_grid_ns": start - rows[left]["begin_ns"],
            "after_grid_ns": rows[right]["end_ns"] - end}


def budget_failures(measurement, limits):
    return [key for key in ("gateway_cpu_percent_one_core", "gateway_sampled_peak_rss_bytes")
            if measurement[key] > limits[key]] + [f"{name}.{key}" for name, ceilings in limits["interfaces"].items()
            for key, maximum in ceilings.items() if measurement["interfaces"][name][key] > maximum]


def check_limits(limits, names):
    fields = {"gateway_cpu_percent_one_core", "gateway_sampled_peak_rss_bytes", "interfaces"}
    if set(limits) != fields or set(limits["interfaces"]) != set(names):
        raise ValueError("gateway budget must declare CPU, RSS, and each sampled interface")
    values = [limits[k] for k in fields - {"interfaces"}]
    for ceiling in limits["interfaces"].values():
        if set(ceiling) != set(COUNTERS):
            raise ValueError("declare four RX/TX byte and packet budgets for each interface")
        values.extend(ceiling.values())
    if any(type(v) not in (int, float) or not math.isfinite(v) or v < 0 for v in values):
        raise ValueError("gateway budgets must be finite, nonnegative numbers")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gateway-pid", type=int, required=True, help="externally supplied, already running Collector PID")
    parser.add_argument("--interface", action="append", required=True, help="interface in the sampler's network namespace")
    parser.add_argument("--wheel-witness", type=Path, required=True, help="fresh witness written by the wrapped bench or wheel")
    parser.add_argument("--wheel-limits", type=Path, required=True)
    parser.add_argument("--gateway-limits", type=Path, help="optional predeclared CPU/RSS and per-interface totals JSON")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--sample-ms", type=int, default=100)
    parser.add_argument("command", nargs=argparse.REMAINDER, help="-- EXECUTABLE [ARG ...]")
    args = parser.parse_args()
    if args.command[:1] != ["--"] or len(args.command) < 2:
        parser.error("provide -- followed by the wheel/bench command (no shell)")
    names = args.interface
    if (args.gateway_pid < 1 or not 1 <= args.sample_ms <= 1000 or len(set(names)) != len(names)
            or any(not n or "/" in n or "\0" in n or n in (".", "..") for n in names)):
        parser.error("invalid PID, sampling interval or duplicate/invalid interface")
    witness = args.wheel_witness.resolve()
    if witness.exists():
        parser.error("the wheel witness path already exists")
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    raw_limits = args.wheel_limits.read_bytes()
    wheel_limits = json.loads(raw_limits)
    (out / "wheel-limits.json").write_bytes(raw_limits)
    limits = None
    if args.gateway_limits:
        raw = args.gateway_limits.read_bytes()
        limits = json.loads(raw)
        check_limits(limits, names)
        (out / "gateway-limits.json").write_bytes(raw)
    save(out / "manifest.json", {"platform": platform.platform(), "architecture": platform.machine(),
         "gateway_pid": args.gateway_pid, "interfaces": names, "sample_interval_ms": args.sample_ms,
         "wheel_witness": str(witness), "wheel_limits_sha256": hashlib.sha256(raw_limits).hexdigest(),
         "gateway_limits_sha256": digest(out / "gateway-limits.json") if limits else None,
         "sampler_sha256": digest(Path(__file__)), "control_command": [sys.executable, *sys.argv], "cwd": os.getcwd(),
         "command": args.command[1:], "window": "counter readings enclosing first expected release to last deadline"})
    rows, issues = [], []
    report = {"child_exit": None, "budget_status": "unscored"}
    stop = threading.Event()

    try:
        reader = LinuxCounters(args.gateway_pid) if sys.platform.startswith("linux") else PsutilCounters(args.gateway_pid)
        report["gateway_executable_sha256_before"] = digest(reader.exe)
        rows.append(take(reader, names))
        if rows[0]["errors"]:
            raise ValueError("; ".join(rows[0]["errors"]))
        def sample():
            while not stop.wait(args.sample_ms / 1000):
                rows.append(take(reader, names))
        worker = threading.Thread(target=sample, daemon=True)
        worker.start()
        try:
            proc = subprocess.run(args.command[1:])
            report["child_exit"] = proc.returncode
        finally:
            stop.set()
            worker.join()
            rows.append(take(reader, names))
        report["gateway_executable_sha256_after"] = digest(reader.exe)
        if report["gateway_executable_sha256_before"] != report["gateway_executable_sha256_after"]:
            issues.append("gateway executable hash changed")
        report["command_window"], invalid = summarize(rows, names)
        issues.extend(invalid)
        report["witness_sha256"] = digest(witness)
        window = bracket(rows, json.loads(witness.read_bytes()), wheel_limits)
        report["release_window"] = window
        measured, invalid = summarize(rows[window["first_sample_index"]:window["last_sample_index"] + 1], names)
        issues.extend(invalid)
        report["release_window_measurement"] = measured
        if limits is not None and not issues:
            exceeded = budget_failures(measured, limits)
            report.update(exceeded=exceeded, budget_status="exceeded" if exceeded else "within_declared_limits")
    except Exception as exc:
        issues.append(f"{type(exc).__name__}: {exc}")
    finally:
        with (out / "samples.ndjson").open("w") as stream:
            for row in rows:
                stream.write(json.dumps(row) + "\n")
        report.update(measurement_status="incomplete" if issues else "measured", issues=sorted(set(issues)), samples=len(rows))
        save(out / "result.json", report)
    return int(bool(issues) or report["child_exit"] != 0 or report["budget_status"] == "exceeded")


if __name__ == "__main__":
    raise SystemExit(main())
