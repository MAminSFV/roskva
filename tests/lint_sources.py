# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Check the same source selection that an offline qualification kit receives."""
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from deployment.inventory import qualification_sources

for path in sorted(set(qualification_sources(ROOT).values())):
    if path.suffix == ".py" or path.name == "roskva":
        compile(path.read_bytes(), str(path), "exec")
    elif path.suffix == ".sh":
        subprocess.run(["bash", "-n", path], check=True)
