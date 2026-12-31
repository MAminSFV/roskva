# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Exercise the public CLI in an extracted runtime, away from the checkout."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
try:
    from deployment import runtime
finally:
    sys.path.pop(0)


# Only the platform-specific binary is replaced. Keep the public argv, stdin,
# environment and process boundary intact without contacting a collector.
AGENT = """#!/usr/bin/env python3
import json, os, signal, sys, time
from pathlib import Path

if sys.argv[1:] == ['--version']:
    print('fixture-1')
elif sys.argv[1:] == ['replay']:
    assert os.environ['ROSKVA_SCOPE'] == 'roskva-check'
    assert os.environ['OTEL_EXPORTER_OTLP_HEADERS'] == 'fixture-header'
    Path('events').write_text(json.dumps([json.loads(row)['type'] for row in sys.stdin]))
elif sys.argv[1:] == ['serve']:
    def stopped(*_):
        Path('stopped').touch()
        sys.exit(0)
    signal.signal(signal.SIGTERM, stopped)
    Path('serving').touch()
    time.sleep(10)
else:
    sys.exit(1)  # stay in readiness checks until interrupted
"""


@unittest.skipUnless(os.name == "posix", "runtime uses POSIX executables and signals")
class InstalledCLI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(scratch.cleanup)
        root = Path(scratch.name).resolve()
        agent = root / "fixture"
        agent.write_text(AGENT)
        (root / runtime.profile_library()).write_bytes(b"fixture profile")
        archive = root / "runtime.zip"
        with tempfile.TemporaryDirectory() as folder:
            staged = Path(folder) / "payload"
            manifest = runtime.stage(staged, agent, {})
            runtime.archive(staged, archive, manifest, 0)
        cls.kit = root / "installed kit"
        with ZipFile(archive) as package:
            for member in package.infolist():
                path = Path(package.extract(member, cls.kit))
                path.chmod(member.external_attr >> 16 & 0o777)
        # Debian also exposes the installed script through a relative symlink.
        cls.cli = root / "bin/roskva"
        cls.cli.parent.mkdir()
        cls.cli.symlink_to("../installed kit/roskva")
        cls.env = {
            "PATH": os.pathsep.join([str(Path(sys.executable).parent), os.defpath]),
            "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1",
            "ROSKVA_SESSION_ID": "inherited-session",
            "OTEL_EXPORTER_OTLP_HEADERS": "fixture-header",
        }

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.cwd = Path(scratch.name)

    def invoke(self, *args, code=0):
        result = subprocess.run([self.cli, *args], cwd=self.cwd, env=self.env,
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        self.assertNotIn("fixture-header", result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        return result.stdout

    def test_version_doctor_and_offline_guide(self):
        self.assertEqual(self.invoke("--version"), "fixture-1\n")
        report = self.invoke("doctor", code=1)
        self.assertIn(f"Agent fixture-1 · {self.kit / 'roskva-agent'}", report)
        self.assertIn("ROS unavailable", report)
        self.assertEqual(self.invoke("guide"), (self.kit / "GETTING_STARTED.md").read_text())

    def test_help_for_both_run_modes_and_observation(self):
        self.assertIn("--topic", self.invoke("observe", "--help"))
        self.assertIn("--timer-deadline-ms", self.invoke("run", "--help"))
        self.assertIn("--companion", self.invoke("run", "--help", "--", "ros2", "launch"))

    def test_argument_errors(self):
        for args in (("docs", "--port", "-1"), ("preview", "--seconds", "0"),
                     ("nav2", "--domain", "231"), ("run", "--timer-deadline-ms", "0", "example.py")):
            with self.subTest(args=args):
                self.invoke(*args, code=2)

    def test_strict_refusal_and_single_permissive_start(self):
        (self.cwd / "example.py").write_text("""
import json, os, sys
with open('starts', 'a') as out:
    print(json.dumps([sys.argv[1:], os.getenv('OTEL_EXPORTER_OTLP_HEADERS'),
                      os.getenv('ROSKVA_SESSION_ID')]), file=out)
sys.exit(17)
""")
        self.invoke("run", "--strict", "example.py", code=78)
        self.invoke("run", "--strict", "--", "ros2", "launch", "pkg", "example.py", code=78)
        self.assertFalse((self.cwd / "starts").exists())
        self.invoke("run", "example.py", "name:=two words", code=17)
        self.assertEqual(json.loads((self.cwd / "starts").read_text()), [["name:=two words"], None, None])

    def test_export_signals(self):
        self.invoke("test-export")
        self.assertEqual(json.loads((self.cwd / "events").read_text()), ["graph", "log", "callback"])
        self.invoke("test-export", "--metrics-only")
        self.assertEqual(json.loads((self.cwd / "events").read_text()), ["graph"])

    def test_sigterm_during_startup_reaps_agent(self):
        with subprocess.Popen([self.cli, "observe"], cwd=self.cwd, env=self.env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as cli:
            try:
                until = time.monotonic() + 4
                while not (self.cwd / "serving").exists():
                    if cli.poll() is not None or time.monotonic() >= until:
                        self.fail("agent did not reach startup")
                    time.sleep(0.02)
                cli.terminate()
                out, err = cli.communicate(timeout=9)
                self.assertEqual(cli.returncode, 130, out + err)
                self.assertTrue((self.cwd / "stopped").exists())
            finally:
                if cli.poll() is None:
                    cli.kill()
