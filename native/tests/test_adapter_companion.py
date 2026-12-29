# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Launch an extracted companion with no checkout or installed core on sys.path."""
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from zipfile import ZipFile

import test_package
from launch_profile import digest, host_profile


class StandaloneCompanion(unittest.TestCase):
    def test_relocated_launcher_and_stock_fallback_after_provider_change(self):
        # Reuse the packager's synthetic executor matrix. A Python process stands in
        # for the stock container and reports only the presence of capture credentials.
        matrix = test_package.PackageTest()
        matrix.setUp()
        self.addCleanup(matrix.doCleanups)
        name = {"linux": "librclcpp.so", "darwin": "librclcpp.dylib", "win32": "rclcpp.dll"}[sys.platform]
        stock = matrix.root / "stock" / name
        stock.parent.mkdir()
        stock.write_bytes(b"stock runtime")
        provider = matrix.library.with_name(name)
        provider.write_bytes(matrix.library.read_bytes())
        for report in matrix.reports:
            data = json.loads(report.read_bytes())
            data["runtime_profile"].update(host=host_profile(), container=digest(Path(sys.executable)),
                                           stock=digest(stock))
            report.write_text(json.dumps(data))
        test_package.package(matrix.output, provider, matrix.reports)
        bundle = matrix.root / "relocated companion"
        with ZipFile(matrix.output) as archive:
            archive.extractall(bundle)
        cwd = matrix.root / "unrelated"
        cwd.mkdir()
        env = {key: val for key, val in os.environ.items()
               if not key.startswith(("PYTHON", "ROSKVA_"))}
        env.update(RMW_IMPLEMENTATION="test_rmw", ROSKVA_TOKEN="adapter-test-token",
                   ROSKVA_NATIVE_REPORT="unused", PYTHONNOUSERSITE="1")
        witness = """
import json, os, sys
print(json.dumps([sys.argv[1:], "ROSKVA_TOKEN" in os.environ, "ROSKVA_NATIVE_REPORT" in os.environ]))
sys.exit(17)
"""

        def launch(*flags):
            return subprocess.run([sys.executable, "-B", bundle / "launch_profile.py", "run",
                                   "--container", sys.executable, "--stock-runtime", stock,
                                   *flags, "--", "-c", witness, "name:=two words"],
                                  env=env, cwd=cwd, timeout=5, text=True, capture_output=True)

        selected = launch("--strict")
        self.assertEqual(selected.returncode, 17, selected.stderr)
        self.assertEqual(json.loads(selected.stdout), [["name:=two words"], True, True])
        (bundle / "lib" / name).write_bytes(b"changed after extraction")
        refused = launch("--strict")
        self.assertEqual(refused.returncode, 78, refused.stderr)
        self.assertEqual(refused.stdout, "")
        fallback = launch()
        self.assertEqual(fallback.returncode, 17, fallback.stderr)
        self.assertEqual(json.loads(fallback.stdout), [["name:=two words"], False, False])
        self.assertEqual(stock.read_bytes(), b"stock runtime")
