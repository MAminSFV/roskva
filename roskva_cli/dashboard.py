# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Run Compose and verify the local Grafana stack."""
import os
import shutil
import subprocess
import sys

from .environment import AGENT, DASHBOARD, ROOT, local_env, producer_env


def dashboard(action):
    folder = ROOT / "dashboard"
    if not folder.is_dir():
        folder = ROOT / "deployment"
    pins = folder / "pins.json"
    if action != "check":
        if shutil.which("docker") and subprocess.run(
                ["docker", "compose", "version"], capture_output=True).returncode == 0:
            compose = ["docker", "compose"]
        elif shutil.which("docker-compose"):
            compose = ["docker-compose"]
        else:
            raise RuntimeError("install Docker with Compose v2, or use your own collector")
        command = [*compose, "-p", "roskva-pilot", "-f", folder / "compose.yaml", "-f", pins]
        args = ["up", "-d"] if action == "up" else [action]
        result = subprocess.run([*command, *args], cwd=folder,
                                env={**producer_env(os.environ), "COMPOSE_DISABLE_ENV_FILE": "1"})
        if result.returncode or action != "up":
            return result.returncode
    print("Checking synthetic metrics, logs and traces through local Grafana…", flush=True)
    result = subprocess.run([sys.executable, folder / "check.py", "--agent", AGENT], env=local_env(os.environ))
    if result.returncode:
        print("Check local ports 3000 and 4318. Retry with roskva dashboard check.",
              file=sys.stderr)
        return 1
    print(DASHBOARD + "?var-scope=lgtm-smoke")
    print("Next, run roskva observe --local --no-logs for your ROS graph.")
    return 0
