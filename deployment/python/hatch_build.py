# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Stage the native operator package without exporting top-level ROS module names."""
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


class OperatorWheel(BuildHookInterface):
    def initialize(self, version, build_data):
        if self.target_name != "wheel" or version != "standard":
            raise ValueError("Only binary wheels are supported. Use python -m build --wheel.")
        sys.path.insert(0, self.root)
        try:
            from deployment import runtime, versions
        finally:
            sys.path.pop(0)

        arch = runtime.architecture()
        if platform.system() != "Linux" or platform.machine() not in ("x86_64", "aarch64"):
            raise ValueError("Build on native Linux AMD64 or ARM64")
        if self.metadata.version != versions.python_version(runtime.version()):
            raise ValueError("Python and Cargo versions differ")
        if supplied := os.environ.get("ROSKVA_AGENT_BINARY"):
            binary = Path(supplied).resolve()
        else:
            subprocess.run(["cargo", "build", "--locked", "--release"], cwd=self.root, check=True)
            binary = Path(os.environ.get("CARGO_TARGET_DIR", "target")).resolve() / "release" / runtime.AGENT
        runtime.validate_binary(binary, "linux", arch)
        self.temp = tempfile.TemporaryDirectory()
        payload = Path(self.temp.name) / "roskva"
        runtime.stage(payload, binary, runtime.metadata("linux", arch))
        (payload / "__init__.py").write_bytes(Path(__file__).with_name("entry.py").read_bytes())
        build_data["force_include"][str(payload)] = payload.name
        build_data["pure_python"] = False
        build_data["tag"] = f"py3-none-linux_{platform.machine()}"

    def finalize(self, version, build_data, artifact_path):
        self.temp.cleanup()
