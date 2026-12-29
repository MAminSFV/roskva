# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Wait for the local Compose backends before publishing the short Nav2 run."""
from http.client import HTTPException
import os
import socket
import time
from urllib.request import urlopen

pending = {"http://loki:3100/ready", "http://mimir:9009/ready", "http://tempo:3200/ready",
           "http://grafana:3000/api/dashboards/uid/ros2-observation"}
deadline = time.monotonic() + 120
while True:
    for url in list(pending):
        try:
            with urlopen(url, timeout=3) as response:
                if response.status == 200:
                    pending.remove(url)
        except (OSError, HTTPException):
            pass
    if not pending:
        try:
            with socket.create_connection(("collector", 4318), timeout=3):
                break
        except OSError:
            pass
    if time.monotonic() > deadline:
        raise SystemExit("Stack unavailable · " + ", ".join(sorted(pending or {"collector:4318"})))
    time.sleep(2)

os.execlp("roskva", "roskva", "nav2", "--grafana", "http://grafana:3000")
