# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Exercise the external gateway sampler with a real local Collector and the 100 Hz ROS wheel."""
import argparse
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import subprocess
import sys
import time
from urllib.request import urlopen

from gateway_usage import digest, save


def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def scraper(address, process, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"collector exited {process.returncode}")
        try:
            with urlopen(f"http://127.0.0.1:{address}/metrics", timeout=1) as response:
                return response.read().decode()
        except OSError:
            time.sleep(0.1)
    raise TimeoutError("collector metrics endpoint unavailable")


def spans(scrape, name):
    lines = re.findall(rf"^otelcol_{name}_spans(?:_total)?(?:\{{[^\n]*\}})?\s+([0-9.eE+-]+)\s*$", scrape, flags=re.M)
    return sum(int(float(v)) for v in lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--product-root", type=Path, required=True)
    parser.add_argument("--reference-archive", type=Path, required=True)
    parser.add_argument("--collector", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--interface", default="lo")
    parser.add_argument("--domain", type=int, default=98)
    args = parser.parse_args()
    product, gateway, out = args.product_root.resolve(), args.collector.resolve(), args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    sampler = Path(__file__).resolve().with_name("gateway_usage.py")
    bench = product / "verification/timing/bench.py"
    limits = bench.with_name("example-limits.json")
    agent_exe = product / "roskva-agent"
    launcher = product / "launch/roskva.py"
    sys.path.insert(0, str(product / "verification"))
    from recovery_smoke import start_agent

    ingest, prom, agent_port = port(), port(), port()
    if len({ingest, prom, agent_port}) != 3:
        raise RuntimeError("loopback test port collision")
    cfg = out / "collector.yaml"
    cfg.write_text(f"""receivers:
  otlp:
    protocols:
      http:
        endpoint: 127.0.0.1:{ingest}
exporters:
  debug:
    verbosity: basic
service:
  telemetry:
    metrics:
      readers:
        - pull:
            exporter:
              prometheus:
                host: 127.0.0.1
                port: {prom}
  pipelines:
    traces: {{receivers: [otlp], exporters: [debug]}}
    metrics: {{receivers: [otlp], exporters: [debug]}}
    logs: {{receivers: [otlp], exporters: [debug]}}
""", encoding="utf-8")
    files = [Path(__file__).resolve(), sampler, gateway, bench, limits, bench.with_name("wheel.py"),
             agent_exe, launcher, product / "launch/rclpy_provider.py", cfg, args.reference_archive.resolve(strict=True)]
    files.extend(sorted((product / "adapters").rglob("*.py")))
    before = {str(file): digest(file) for file in files}
    save(out / "manifest.json", {"command": [sys.executable, *sys.argv], "cwd": os.getcwd(), "sha256_before": before,
         "collector_version": subprocess.check_output([str(gateway), "--version"], text=True).strip(),
         "cases": ["off", "callback"], "export_timeout_s": 8, "sample_interval_ms": 100,
         "interface": args.interface, "endpoints": {"ingest": ingest, "collector_metrics": prom, "agent": agent_port}})
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ROSKVA_", "OTEL_"))}
    env.update(ROS_DOMAIN_ID=str(args.domain), ROS_AUTOMATIC_DISCOVERY_RANGE="LOCALHOST",
               ROSKVA_PORT=str(agent_port), ROSKVA_TOKEN=secrets.token_hex(32), ROSKVA_SAMPLE_RATE="1",
               ROSKVA_SCOPE="gateway-resource-control", NO_PROXY="127.0.0.1",
               OTEL_EXPORTER_OTLP_ENDPOINT=f"http://127.0.0.1:{ingest}")
    reports, errors, agent = {}, [], None
    with (out / "collector.log").open("w") as log:
        collector = subprocess.Popen([str(gateway), "--config", str(cfg)], stdout=log, stderr=log)
        try:
            scraper(prom, collector)
            agent = start_agent(agent_exe, env)
            for mode in ("off", "callback"):
                wheel = out / f"{mode}-wheel"
                usage = out / f"{mode}-usage"
                pre = scraper(prom, collector)
                (out / f"{mode}-before.prom").write_text(pre)
                cmd = [sys.executable, str(sampler), "--gateway-pid", str(collector.pid), "--interface", args.interface,
                       "--wheel-witness", str(wheel / "witness.json"), "--wheel-limits", str(limits),
                       "--out", str(usage), "--", sys.executable, str(bench), "--limits", str(limits),
                       "--out", str(wheel), "--mode", mode]
                if mode == "callback":
                    cmd.extend(["--baseline", str(out / "off-wheel/result.json"), "--launcher-argv",
                                json.dumps([sys.executable, str(launcher), "run", "--strict"])])
                rc = subprocess.run(cmd, cwd=product, env=env, timeout=60).returncode
                measured = json.loads((usage / "result.json").read_bytes())
                independent = json.loads((wheel / "witness.json").read_bytes())
                expected = len(independent["rows"]) + len(independent["outside_window_rows"]) if mode == "callback" else 0
                deadline = time.monotonic() + 8
                while True:
                    post = scraper(prom, collector)
                    totals = {k: spans(post, k) - spans(pre, k) for k in ("receiver_accepted", "exporter_sent")}
                    if all(v >= expected for v in totals.values()) or time.monotonic() >= deadline:
                        break
                    time.sleep(0.1)
                (out / f"{mode}-after.prom").write_text(post)
                timings = json.loads((wheel / "result.json").read_bytes())
                reports[mode] = {"expected_spans": expected, "collector_span_deltas": totals,
                                 "measured": measured["measurement_status"], "budget_status": measured["budget_status"],
                                 "child_exit": rc, "workload_verdict": timings["workload_verdict"]}
                if any(v != expected for v in totals.values()) or measured["measurement_status"] != "measured":
                    errors.append(f"{mode} gateway receipt incomplete")
        except Exception as exc:
            errors.append(repr(exc))
        finally:
            for child in (agent, collector):
                if child is not None and child.poll() is None:
                    child.send_signal(signal.SIGINT)
                    try:
                        child.wait(timeout=6)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait()
                        errors.append("child required forced shutdown")
    after = {str(file): digest(file) for file in files}
    if before != after:
        errors.append("input hashes changed")
    save(out / "control.json", {"cases": reports, "errors": errors, "sha256_after": after,
                               "scope": "gateway sampler control; workload verdicts separate; no resource budgets supplied"})
    print(json.dumps(reports))
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
