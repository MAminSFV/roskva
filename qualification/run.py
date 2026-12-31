# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""List qualification targets, or run one explicitly with the active Python interpreter."""
import argparse
import os
from pathlib import Path
import sys


# Listing must work before ROS, a protobuf decoder or a target platform is available.
TARGETS = {
    "clock": ("clock/qualify.py", "ROS service timing and clock provenance"),
    "dashboard": ("lgtm/profile_dashboard.py", "Profile queries through provisioned Grafana"),
    "export": ("export_smoke.py", "OTLP TLS, authentication and rejection"),
    "lgtm": ("lgtm/scoped_gate.py", "Grafana backend and ROS scopes"),
    "lifecycle": ("ros_lifecycle.py", "Live ROS wheel and agent restart"),
    "live": ("profile_live.py", "Live topic selection and ROS log filtering"),
    "load": ("profile_load.py", "Matched ROS workload, OTLP volume, RSS and wildcard churn"),
    "macos": ("macos/dyld_control.py", "macOS loader selection and rollback"),
    "middleware": ("middleware/check_installed.py", "Score installed Cyclone DDS witnesses"),
    "outage": ("outage/scenario.py", "Live ROS wheel across a gateway outage"),
    "platform": ("platform_smoke.py", "Prepared Windows or Intel macOS runner"),
    "profiles": ("profile_preview.py", "Discovery-only observation profiles on two robots"),
    "promql": ("lgtm/dashboard_promql.py", "Dashboard expressions against offline Prometheus fixtures"),
    "recovery": ("recovery_smoke.py", "Agent restart with a live Python sender"),
    "rehearsal": ("rehearsal/run.py", "Native operator packages through ROS, Grafana and Nav2"),
    "scopes": ("security/scopes.py", "Two isolated ROS domains"),
    "security": ("security/access.py", "SROS2 topic access"),
    "service": ("service_contract.py", "Service correlation and sampling"),
    "timing": ("timing/target_campaign.py", "Linux target campaign with a local gateway"),
    "userland": ("userland/matrix.py", "Ubuntu and Debian userland matrix"),
    "zenoh": ("docker/zenoh_driver.py", "Zenoh driver controls"),
}


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Available targets\n" + "\n".join(
            f"  {name:<12} {description}" for name, (_, description) in TARGETS.items()))
    parser.add_argument("--list", action="help", help="list targets and exit")
    parser.add_argument("target", metavar="TARGET", nargs="?", choices=TARGETS,
                        help="run TARGET --help for its inputs and options")
    parser.add_argument("args", nargs=argparse.REMAINDER, help="arguments passed to the target")
    args = parser.parse_args()
    if args.target is None:
        parser.print_help()
        return
    script = Path(__file__).resolve().parent / TARGETS[args.target][0]
    os.execv(sys.executable, [sys.executable, "-B", str(script), *args.args])


if __name__ == "__main__":
    main()
