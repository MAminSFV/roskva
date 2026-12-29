# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Exercise the managed launch CLI with disposable executables and real subprocesses."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless(os.name == "posix", "managed ROS launch uses POSIX process groups")
class LaunchIsolation(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        shutil.copy(ROOT / "roskva", self.root)
        shutil.copytree(ROOT / "roskva_cli", self.root / "roskva_cli",
                        ignore=shutil.ignore_patterns("__pycache__"))
        profiles = self.root / "launch/profiles"
        profiles.mkdir(parents=True)
        (profiles / "test.json").write_text('{"rclpy":"test"}')
        (self.root / "launch/roskva.py").write_text(
            """print('{"rclpy":"test"}') if __name__ == '__main__' else None
def deadline_ns(value): return int(value) * 1000000
""")
        (self.root / "adapters").symlink_to(ROOT / "adapters", target_is_directory=True)
        (self.root / "observer").mkdir()
        (self.root / "observer/__init__.py").touch()
        (self.root / "observer/core.py").symlink_to(ROOT / "observer/core.py")
        (self.root / "observer/__main__.py").write_text("import time; time.sleep(10)")
        (self.root / "rclpy").mkdir()
        (self.root / "rclpy/__init__.py").touch()
        (self.root / "rclpy/utilities.py").write_text("def get_rmw_implementation_identifier(): return 'test'")
        (self.root / "rcl_interfaces").mkdir()
        (self.root / "rcl_interfaces/__init__.py").touch()
        (self.root / "rcl_interfaces/msg.py").write_text("Log = object")
        self.executable("ros2", """
import json, os, sys
if sys.argv[1:] == ['launch', '--help']:
    print('--launch-prefix PREFIX')
    sys.exit()
assert 'ROSKVA_SESSION_ID' not in os.environ
with open('starts', 'a') as out:
    print(json.dumps([sys.argv[1:], os.getenv('OTEL_EXPORTER_OTLP_HEADERS'),
                      os.getenv('ROSKVA_TOKEN')]), file=out)
if '--launch-prefix' in sys.argv:
    import time
    from pathlib import Path
    until = time.monotonic() + 5
    while not Path('recovered').exists() and time.monotonic() < until:
        time.sleep(0.02)
sys.exit(17)
""")

    def executable(self, name, body):
        path = self.root / name
        path.write_text("#!/usr/bin/env python3\n" + body)
        path.chmod(0o755)

    def launch(self, *flags):
        env = dict(PATH=f"{self.root}:{os.environ['PATH']}", ROS_DISTRO="lyrical",
                   OTEL_EXPORTER_OTLP_HEADERS="private", ROSKVA_SESSION_ID="a" * 32)
        command = [sys.executable, "roskva", "run", *flags, "--", "ros2", "launch",
                   "robot", "name:=two words"]
        return subprocess.run(command, cwd=self.root, env=env, timeout=12,
                              capture_output=True, text=True)

    def test_agent_start_failure_runs_original_once(self):
        self.executable("roskva-agent", """
import sys
sys.exit(0 if sys.argv[1] == '--version' else 1)
""")
        strict = self.launch("--strict")
        self.assertNotEqual(strict.returncode, 0)
        self.assertIn("agent failed", strict.stderr)
        self.assertFalse((self.root / "starts").exists())
        result = self.launch()
        self.assertEqual(result.returncode, 17, result.stderr + result.stdout)
        self.assertIn("without telemetry", result.stderr)
        self.assertEqual(json.loads((self.root / "starts").read_text()),
                         [["launch", "robot", "name:=two words"], None, None])

    def test_missing_agent_is_optional_only_for_default_launch(self):
        strict = self.launch("--strict")
        self.assertEqual(strict.returncode, 78, strict.stderr)
        self.assertFalse((self.root / "starts").exists())
        result = self.launch()
        self.assertEqual(result.returncode, 17, result.stderr + result.stdout)
        self.assertEqual(json.loads((self.root / "starts").read_text()),
                         [["launch", "robot", "name:=two words"], None, None])

    def test_unrelated_agent_cannot_prove_readiness_before_our_process_exits(self):
        self.executable("roskva-agent", """
import json, sys, time
if sys.argv[1] == 'serve':
    time.sleep(15)
if sys.argv[1] == 'status':
    print(json.dumps({'resource': {'ros2.scope': 'local'}, 'session_id': 'a' * 32}))
""")
        strict = self.launch("--strict")
        self.assertNotEqual(strict.returncode, 0)
        self.assertIn("session or scope mismatch", strict.stderr)
        self.assertFalse((self.root / "starts").exists())
        result = self.launch()
        self.assertEqual(result.returncode, 17, result.stderr)
        self.assertIn("without telemetry", result.stderr)
        self.assertEqual(json.loads((self.root / "starts").read_text()),
                         [["launch", "robot", "name:=two words"], None, None])

    def test_lost_telemetry_restarts_only_failed_child_on_the_original_credentials(self):
        agent = """
import json, os, sys, time
from pathlib import Path
if sys.argv[1] == 'serve':
    session = os.environ['ROSKVA_SESSION_ID']
    restarting = Path('agents').exists()
    with open('agents', 'a') as out:
        print(json.dumps([session, os.environ['ROSKVA_TOKEN'], os.getenv('OTEL_EXPORTER_OTLP_HEADERS')]), file=out)
    Path('tmp').write_text(session)
    Path('tmp').replace('ready')
    if not restarting and Path('fail_agent').exists():
        while not Path('starts').exists():
            time.sleep(0.01)
        Path('ready').unlink()
        sys.exit(9)
    time.sleep(15)
elif sys.argv[1] == 'status':
    assert 'ROSKVA_SESSION_ID' not in os.environ
    if not Path('ready').exists():
        sys.exit(1)
    print(json.dumps({'session_id': Path('ready').read_text(), 'resource': {'ros2.scope': 'local'}}))
    if len(Path('agents').read_text().splitlines()) == 2:
        Path('recovered').touch()
"""
        observer = """
import os, time
from pathlib import Path
assert 'ROSKVA_SESSION_ID' not in os.environ
assert 'OTEL_EXPORTER_OTLP_HEADERS' not in os.environ
restarting = Path('observers').exists()
with open('observers', 'a') as out:
    print(os.environ['ROSKVA_TOKEN'], file=out)
if not restarting and Path('fail_observer').exists():
    while not Path('starts').exists():
        time.sleep(0.01)
    raise SystemExit(9)
if restarting:
    Path('recovered').touch()
time.sleep(15)
"""
        self.executable("roskva-agent", agent)
        (self.root / "observer/__main__.py").write_text(observer)
        for failed in ("agent", "observer"):
            with self.subTest(failed=failed):
                (self.root / ("fail_" + failed)).touch()
                result = self.launch()
                self.assertEqual(result.returncode, 17, result.stderr)
                self.assertIn("telemetry stopped, ROS launch continues", result.stderr)
                self.assertIn("restarted " + failed, result.stderr)
                starts = self.root / "starts"
                args, headers, token = json.loads(starts.read_text())
                self.assertIn("--launch-prefix", args)
                self.assertIsNone(headers)
                self.assertTrue(token)
                agents = [json.loads(line) for line in (self.root / "agents").read_text().splitlines()]
                self.assertEqual(len(agents), 2 if failed == "agent" else 1)
                self.assertEqual(len({row[0] for row in agents}), len(agents))
                for session, credential, exporter_header in agents:
                    self.assertRegex(session, "^[a-f0-9]{32}$")
                    self.assertNotEqual(session, "a" * 32)
                    self.assertEqual((credential, exporter_header), (token, "private"))
                self.assertEqual((self.root / "observers").read_text().splitlines(),
                                 [token] * (2 if failed == "observer" else 1))
                for filename in ("starts", "agents", "observers", "ready", "recovered", "fail_" + failed):
                    (self.root / filename).unlink()
