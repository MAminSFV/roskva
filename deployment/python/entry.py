# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Run the same launcher as the Debian and ZIP installations."""
import os
from pathlib import Path
import sys


def main():
    launcher = Path(__file__).with_name("roskva")
    os.execv(sys.executable, [sys.executable, str(launcher), *sys.argv[1:]])
