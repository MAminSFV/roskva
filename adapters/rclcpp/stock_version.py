# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Reject unsupported rclcpp versions before fetching or building any native source."""
import sys
import xml.etree.ElementTree as ET

from prepare import HERE, REVISIONS


if __name__ == "__main__":
    version = ET.parse(sys.argv[1]).findtext("version")
    if version not in REVISIONS:
        raise SystemExit(f"Unsupported native source profile: installed rclcpp {version}")
    for patch in ("lyrical-dispatch.patch", f"loan-{version}.patch"):
        if not (HERE / patch).is_file():
            raise SystemExit(f"Missing rclcpp patch: {patch}")
    print(version)
