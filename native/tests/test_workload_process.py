# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Exercise ordinary mapped-library inspection on a child owned by this runner."""
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from workload_process import mapped_files


@unittest.skipIf(os.name == "nt" and importlib.util.find_spec("psutil") is None,
                 "Windows native qualification requires psutil")
class ModuleWitnessTest(unittest.TestCase):
    def test_loaded_extension(self):
        import _sqlite3
        child = subprocess.Popen([getattr(sys, "_base_executable", sys.executable), "-c",
            "import _sqlite3, sys; print('ready', flush=True); sys.stdin.read(1)"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        try:
            self.assertEqual(child.stdout.readline().strip(), b"ready")
            self.assertTrue(any(p.exists() and p.samefile(_sqlite3.__file__) for p in mapped_files(child.pid)))
        finally:
            child.stdin.close()
            child.wait(timeout=5)
            child.stdout.close()
