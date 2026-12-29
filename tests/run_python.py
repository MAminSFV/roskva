# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Run each Python test directory in isolation, without importing archived experiments."""
from pathlib import Path
import os
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
SOURCE_DIRS = ("observer", "launch", "native", "deployment", "tests",
               "qualification", "protocol", "roskva_cli", "adapters")


def suites():
    for source in SOURCE_DIRS:
        for folder, dirs, files in os.walk(ROOT / source):
            dirs[:] = sorted(d for d in dirs if d not in {"evidence", "fixtures", "__pycache__"})
            if any(name.startswith("test_") and name.endswith(".py") for name in files):
                yield Path(folder).relative_to(ROOT)


if __name__ == "__main__":
    command = [sys.executable, "-B"]
    if sys.argv[1:] == ["--coverage"]:
        command += ["-m", "coverage", "run", "--parallel-mode", "--source=adapters,roskva_cli"]
    elif sys.argv[1:]:
        raise SystemExit("usage: run_python.py [--coverage]")
    for folder in suites():
        print(f"Testing {folder}", flush=True)
        subprocess.run([*command, "-m", "unittest", "discover", "-v", "-s", folder],
                       cwd=ROOT, check=True)
