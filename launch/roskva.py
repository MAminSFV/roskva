# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Profile and run an existing Python ROS 2 entry point with scoped callback capture."""
from pathlib import Path
import sys

# The application must see its own import path, including ROS's launch package.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
try:
    from adapters.rclpy.launcher import deadline_ns, identify, main
finally:
    sys.path.pop(0)


if __name__ == "__main__":
    raise SystemExit(main(wrapper=__file__))
