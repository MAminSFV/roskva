# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Checkout and installed paths, local endpoints and child environment policy."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AGENT = ROOT / "roskva-agent"
if not AGENT.is_file():
    AGENT = ROOT / "target/release/roskva-agent"
LAUNCH = ROOT / "launch/roskva.py"
NAV = ROOT / "examples/nav2"
DASHBOARD = "http://127.0.0.1:3000/d/ros2-observation"
LOCAL_COLLECTOR = "http://127.0.0.1:4318"


def producer_env(env):
    # Do not send gateway credentials to ROS nodes or the observer.
    return {k: v for k, v in env.items()
            if not k.startswith("OTEL_EXPORTER_") and k != "ROSKVA_SESSION_ID"}


def preview_env(source):
    env = producer_env(source)
    env.pop("ROSKVA_TOKEN", None)
    return env


def local_env(source):
    # A local trial must never inherit a remote signal route, proxy or collector credentials.
    env = producer_env(source)
    for name in list(env):
        if name.lower() in {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}:
            env.pop(name)
    env.update(OTEL_EXPORTER_OTLP_ENDPOINT=LOCAL_COLLECTOR, NO_PROXY="127.0.0.1,localhost")
    return env
