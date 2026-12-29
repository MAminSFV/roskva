# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Probe the configured collector using synthetic signals."""
import json
import os
import secrets
import subprocess
import sys
import time

from .environment import AGENT


def test_export(metrics_only):
    from shared_io.export_probe import fixture

    env = {k: v for k, v in os.environ.items() if not k.startswith("ROSKVA_")}
    env["ROSKVA_SCOPE"] = "roskva-check"
    marker = "roskva-check-" + secrets.token_hex(8)
    events = fixture(time.time_ns(), marker)
    signals = "metrics" if metrics_only else "metrics, a log and a trace"
    print(f"Sending synthetic {signals} · scope roskva-check", flush=True)
    data = "".join(json.dumps(row) + "\n" for row in (events[:1] if metrics_only else events))
    result = subprocess.run([AGENT, "replay"], input=data, text=True, env=env, timeout=30)
    if result.returncode:
        print("Export check failed. Check the OTLP/HTTP endpoint, credentials, CA and enabled signals. "
              "For a metrics-only collector use roskva test-export --metrics-only.", file=sys.stderr)
        return 1
    print("Collector acknowledged the test. Look for scope roskva-check in your backend.")
    if not metrics_only:
        print(f"Log and trace marker · {marker}")
    return 0
