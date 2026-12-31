# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Witness the installed, unprofiled Nav2 pilot on the isolated rehearsal stack."""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from deployment.check import dashboard_contract, read_json
from qualification.lgtm.profile_dashboard import NS, UID, Queries, log_lines, require

GRAFANA = "http://grafana:3000"
COLLECTOR = "http://collector:4318"
RMW = "rmw_fastrtps_cpp"
LOGGER = "roskva_nav2_client"


def pilot_output(output, domain):
    """Keep the stock client's path and clock witnesses authoritative."""
    def one(pattern):
        rows = re.findall("^" + pattern + "$", output, re.MULTILINE)
        require(len(rows) == 1, f"missing or duplicate pilot result for {pattern}")
        return rows[0]

    one(rf"ROS lyrical · {RMW} · domain {domain} · Python .+")
    scope = one(r"Observation scope (nav2-[a-f0-9]{8})")
    one(re.escape(f"Nav2 pilot passed · {GRAFANA}/d/{UID}?var-scope={scope}"))
    plans = int(one(r"observed plans (\d+)"))
    require(plans == 3, "expected three observed paths")
    spans, error = map(int, one(r"Verified (\d+) timer spans, maximum boundary difference (\d+) ns"))
    checks = int(one(r"deadline checks (\d+)"))
    missed = int(one(r"late completions (\d+)"))
    require(spans == checks == int(one(r"start delay samples (\d+)"))
            == int(one(r"release-to-finish samples (\d+)")), "timer witnesses disagree")
    require(16 <= spans and 1 <= missed <= checks and error <= 250_000, "pilot timing checks failed")
    taken = int(one(r"late callback 16 \(injected\) take=(\d+) entry=\d+ finish=\d+ span_finish=\d+ ns"))
    require(taken > 20_000_000, "the injected callback did not miss the original deadline")
    return dict(scope=scope, plans=plans, timer_spans=spans, deadline_checks=checks,
                late_completions=missed, injected_late=True, max_boundary_error_ns=error)


def check_panels(queries, pilot, start, end):
    """Inspect the dashboard's actual selectors and timer expressions for this scope."""
    scope = pilot["scope"]
    rows = queries.query(7, dict(scope=scope, logger=LOGGER, severity="INFO"), dict(start=start, end=end))
    logs = 0
    for stamp, logger, severity, message in log_lines(rows, scope):
        require(start <= stamp <= end and (logger, severity) == (LOGGER, "INFO"),
                "log comes from outside the requested pilot selection")
        if re.fullmatch(r"Nav2 pilot path verified with [1-9]\d* poses", message):
            logs += 1
    require(logs > 0, "no forwarded Nav2 INFO verification message")
    params = dict(time=end / NS)
    require(not queries.query(18, dict(scope=scope), params), "unprofiled pilot has profile telemetry")
    checks = pilot["deadline_checks"]
    expected = {13: checks, 14: pilot["late_completions"] / checks}
    instance = None
    for panel, value in expected.items():
        rows = queries.query(panel, dict(scope=scope), params)
        require(len(rows) == 1, f"expected one timer series in panel {panel}")
        labels = rows[0]["metric"]
        require(labels["ros2_scope"] == scope and labels["ros2_kind"] == "timer"
                and labels["ros2_runtime"] == "rclpy" and labels["ros2_boundary"] == "ros2.callback.invoke",
                "unexpected Nav2 timer identity")
        instance = instance or labels["instance"]
        require(instance and labels["instance"] == instance, "timer panels mix agent instances")
        require(math.isclose(float(rows[0]["value"][1]), value, rel_tol=1e-14),
                f"panel {panel} disagrees with the pilot")
    return dict(info_logs=logs, timer_panels=list(expected), instance=instance)


def run_pilot(cli, domain):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OTEL_", "ROSKVA_"))}
    env.update(ROS_DOMAIN_ID=str(domain), ROS_AUTOMATIC_DISCOVERY_RANGE="LOCALHOST",
               RMW_IMPLEMENTATION=RMW, OTEL_EXPORTER_OTLP_ENDPOINT=COLLECTOR,
               NO_PROXY="127.0.0.1,grafana,collector", no_proxy="127.0.0.1,grafana,collector")
    command = [cli, "nav2", "--domain", str(domain), "--grafana", GRAFANA]
    with subprocess.Popen(command, env=env, start_new_session=True, text=True,
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE) as proc:
        try:
            output, _ = proc.communicate(timeout=240)
        except BaseException:
            # The installed CLI owns an agent, observer and lifecycle processes.
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            raise
        print(output, end="", flush=True)
        if proc.returncode:
            raise subprocess.CalledProcessError(proc.returncode, command)
    return pilot_output(output, domain)


def witness(cli, domain, report):
    require(os.getenv("ROS_DISTRO") == "lyrical", "activate Lyrical in the disposable Nav2 container")
    agent = cli.with_name("roskva-agent")
    report.update(agent_sha256=hashlib.sha256(agent.read_bytes()).hexdigest(),
                  domain=domain, middleware=RMW, ros_distro=os.environ["ROS_DISTRO"])
    installed = json.loads((cli.parent / "dashboard/grafana/dashboards/ros2.json").read_bytes())
    dashboard = read_json(GRAFANA, "/api/dashboards/uid/" + UID)["dashboard"]
    require(dashboard["uid"] == UID and dashboard_contract(dashboard) == dashboard_contract(installed),
            "Grafana differs from the installed dashboard")
    report.update(dashboard_uid=UID, queries=[], start_ns=time.time_ns())
    report.update(run_pilot(cli, domain))
    report["end_ns"] = time.time_ns()
    queries = Queries(SimpleNamespace(grafana=GRAFANA), dashboard, None, report["queries"])
    report.update(check_panels(queries, report, report["start_ns"], report["end_ns"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--roskva", type=Path, required=True)
    parser.add_argument("--domain", type=int, default=91)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if not 0 <= args.domain <= 230:
        parser.error("choose a disposable test domain in 0–230")
    report = {"passed": False}
    with args.out.open("x") as receipt:
        try:
            witness(args.roskva.resolve(strict=True), args.domain, report)
            report["passed"] = True
        except Exception as error:
            report["error"] = repr(error)
            raise
        finally:
            json.dump(report, receipt, indent=2)
            receipt.write("\n")


if __name__ == "__main__":
    main()
