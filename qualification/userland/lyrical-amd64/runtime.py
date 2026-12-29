# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Record userland and loaded runtime identity inside the target container."""
import hashlib
import json
import os
from pathlib import Path
import platform
import sys

import rclpy
from rclpy.impl.implementation_singleton import rclpy_implementation
from rclpy.utilities import get_rmw_implementation_identifier


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


prefix = Path(os.environ["CONDA_PREFIX"]).resolve()
os_release = platform.freedesktop_os_release()
assert (os_release["ID"], os_release["VERSION_ID"]) == (os.environ["TARGET_OS"], os.environ["TARGET_VERSION"])
assert platform.machine() == "x86_64"
assert get_rmw_implementation_identifier() == "rmw_fastrtps_cpp"
assert os.environ["ROS_DISTRO"] == "lyrical"
assert Path(sys.executable).resolve().is_relative_to(prefix)
assert Path(rclpy_implementation.__file__).resolve().is_relative_to(prefix)
with rclpy.init():
    node = rclpy.create_node("userland_runtime_witness")
    try:
        paths = {Path(fields[5]) for line in Path("/proc/self/maps").read_text().splitlines()
                 if len(fields := line.split(None, 5)) == 6 and fields[5].startswith("/")}
        runtime = {str(p): digest(p) for p in paths if p.is_file() and
                   (p.name == "libc.so.6" or p.name.startswith(("librmw_fastrtps_cpp", "_rclpy_pybind11")))}
    finally:
        node.destroy_node()
assert any(Path(p).name == "libc.so.6" and not Path(p).is_relative_to(prefix) for p in runtime)
assert any(Path(p).name.startswith("librmw_fastrtps_cpp") and Path(p).is_relative_to(prefix) for p in runtime)
packages = {}
for path in sorted((prefix / "conda-meta").glob("*.json")):
    record = json.loads(path.read_bytes())
    packages[record["name"]] = {key: record[key] for key in ("version", "build", "sha256")}
assert len(packages) == 208
print(json.dumps({"os": os_release, "kernel": platform.release(), "cpu": platform.machine(),
                  "glibc": os.confstr("CS_GNU_LIBC_VERSION"), "mapped_objects": runtime,
                  "packages": packages}, indent=2))
