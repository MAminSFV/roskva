# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Synthetic OTLP inputs for the CLI and the Grafana routing check."""


def fixture(start, token):
    return [
        {"type": "graph", "nodes": 2, "publishers": 1, "subscriptions": 1},
        {"type": "log", "body": token, "logger": "wheel", "severity": 30, "clock": "unix",
         "stamp_ns": start, "file": "wheel.py", "function": "tick", "line": 8},
        {"type": "callback", "boundary": "dispatch", "kind": "subscription", "runtime": "rclcpp",
         "process": "wheel-smoke", "entity": "/toy/ticks", "invocation": token, "outcome": "ok",
         "start_unix_ns": start, "duration_ns": 2_000_000},
    ]
