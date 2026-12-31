# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Public adapter boundaries in the installed runtime, with stand-in ROS modules."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest

from deployment.inventory import copy_sources, runtime_sources


ROOT = Path(__file__).resolve().parents[1]


class InstalledAdapters(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name).resolve()
        self.kit = root / "installed runtime"
        copy_sources(self.kit, runtime_sources(ROOT), runtime=True)
        self.app = root / "application"
        self.app.mkdir()
        self.ros = root / "ros"
        (self.ros / "launch").mkdir(parents=True)
        (self.ros / "launch/__init__.py").write_text("origin = 'ros'\n")
        self.env = {"PATH": os.defpath, "PYTHONPATH": str(self.ros), "ROS_DISTRO": "lyrical",
                    "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1"}

    def invoke(self, *args):
        result = subprocess.run([sys.executable, *args], cwd=self.app, env=self.env,
                                timeout=8, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_profile_preview_uses_installed_rust_engine_before_and_after_discovery(self):
        target = Path(os.environ.get("CARGO_TARGET_DIR", ROOT / "target")).resolve()
        (self.kit / "roskva-agent").symlink_to(target / "debug/roskva-agent")
        cli = self.kit / "roskva"
        sample = self.app / "navigation.yaml"
        sample.write_bytes((ROOT / "docs/proposals/navigation.yaml").read_bytes())
        # Any attempt to initialize the exporter or read its configuration should fail.
        self.env.update(ROSKVA_SAMPLE_RATE="invalid", OTEL_EXPORTER_OTLP_ENDPOINT="invalid")
        self.assertIn("Valid observation profile", self.invoke(cli, "config", "validate", sample.name))
        pkg = self.ros / "rclpy"
        pkg.mkdir()
        (pkg / "__init__.py").write_text("""
from contextlib import nullcontext
def init(args):
    print("ROS initialized")
    return nullcontext()
""")
        (pkg / "utilities.py").write_text("def get_rmw_implementation_identifier(): return 'fixture'\n")
        (pkg / "node.py").write_text("""
from types import SimpleNamespace
class Node:
    def __init__(self, name, enable_rosout, start_parameter_services):
        assert not enable_rosout and not start_parameter_services
        self.name = name
        self.context = SimpleNamespace(get_domain_id=lambda: 42)
    def get_name(self): return self.name
    def get_namespace(self): return "/"
    def get_node_names_and_namespaces(self):
        return [(self.name, "/"), ("lidar", "/robot1"), ("planner", "/robot1/nav"),
                ("planner", "/robot1/nav"), ("planner", "/robot10/nav")]
    def get_topic_names_and_types(self):
        return [("/robot1/scan", []), ("/robot1/nav/plan", []), ("/robot10/scan", [])]
    def get_publishers_info_by_topic(self, topic):
        ns, _, name = topic.rpartition("/")
        return [SimpleNamespace(node_name="source", node_namespace=ns,
                                topic_type="pkg/msg/" + name.title())]
    def get_subscriptions_info_by_topic(self, topic): return []
    def destroy_node(self): pass
""")
        inventory = self.invoke(cli, "preview", "--list", "--seconds", "1")
        self.assertIn("/robot10/nav/planner", inventory)
        self.assertIn("/robot10/scan", inventory)
        self.assertNotIn("roskva_preview_", inventory)
        out = self.invoke(cli, "preview", "--config", sample.name, "--seconds", "1")
        self.assertIn("Nodes 4 · Publishers 3", out)
        self.assertIn("/robot1/nav/planner · 2 visible", out)
        self.assertIn("/robot1/scan · pkg/msg/Scan", out)
        self.assertIn("/robot1/nav/cmd_vel · waiting for publisher", out)
        self.assertIn("WARN and above", out)
        self.assertNotIn("/robot10", out)
        sample.write_text("version: 1\nnodes: {incldue: [/a]}")
        failed = subprocess.run([sys.executable, cli, "preview", "--config", sample.name],
                                cwd=self.app, env=self.env, timeout=8, capture_output=True, text=True)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("incldue", failed.stderr)
        self.assertNotIn("ROS initialized", failed.stdout)

    def test_launch_deadlines_with_the_wheel_entry_point_already_imported(self):
        # The wheel exports roskva.main, while launch/roskva.py is an executable.
        (self.ros / "roskva.py").write_text("def main(): pass\n")
        self.env["PYTHONPATH"] = os.pathsep.join(map(str, (self.kit, self.ros, self.kit / "launch", self.kit / "native")))
        self.invoke("-c", """
import roskva, launch_prefix
from pathlib import Path
from unittest.mock import patch
from roskva_cli import launch

with patch.object(launch, 'doctor', return_value=1):
    assert launch.run_launch(['--timer-deadline-ms', '2'], ['robot']) == 78
with patch('launch_profile.installed_path'), patch('launch_profile.select_launch', return_value=([], {})) as select:
    launch_prefix.native_target(Path('bundle'), timer_deadline_ms='2')
    assert select.call_args.kwargs['deadline_ns'] == 2_000_000
""")

    def test_observer_remapped_service_and_receipt_in_installed_package(self):
        self.env["PYTHONPATH"] = os.pathsep.join(map(str, (self.kit, self.ros)))
        self.assertIn("--unix-service", self.invoke("-m", "observer", "--help"))
        data = self.invoke("-c", """
import json, launch, time
from types import SimpleNamespace as Obj
from observer.__main__ import Observer, parse_options, resolve_selections
from observer.secure_readers import before_participant

assert before_participant([]) is None
options = parse_options(["--service", "/step", "--unix-service", "/step"])
node = Obj(resolve_service_name=lambda name: "/robot" + name,
           resolve_topic_name=lambda name: name.replace("/robot/", "/bound/"))
selected, requests = resolve_selections(node, options)
messages = []
receiver = Obj(sender=Obj(emit=messages.append), options=selected, profile=None)
start = time.time_ns()
Observer.log(receiver, Obj(msg="receipt", name="wheel", level=20, file="", function="", line=0,
                           stamp=Obj(sec=-1, nanosec=7)))
print(json.dumps([launch.origin, selected.service_clocks, requests["service", "/bound/step"],
                  start, messages[0], time.time_ns()]))
""")
        origin, clocks, request, start, log, end = json.loads(data)
        self.assertEqual(origin, "ros")
        self.assertEqual(clocks, {"/bound/step": "unix"})
        self.assertEqual(request, "/robot/step/_service_event")
        self.assertEqual(log["stamp_ns"], -999999993)
        self.assertLessEqual(start, log["observed_unix_ns"])
        self.assertLessEqual(log["observed_unix_ns"], end)

    @unittest.skipUnless(os.name == "posix", "launch prefix expects a python3 executable")
    def test_matching_profile_runs_application_module_without_changing_imports(self):
        # A supported executor shape makes the strict success path reachable without ROS.
        pkg = self.ros / "rclpy"
        (pkg / "impl").mkdir(parents=True)
        (pkg / "__init__.py").touch()
        (pkg / "impl/implementation_singleton.py").write_text(
            "import sys\nrclpy_implementation = sys.modules[__name__]\n")
        (pkg / "utilities.py").write_text("def get_rmw_implementation_identifier(): return 'fixture'\n")
        (pkg / "executors.py").write_text("""
async def await_or_execute(callback):
    return callback()

class Executor:
    def _take_subscription(self, sub):
        async def _execute():
            return await await_or_execute(sub.callback)
        return _execute

    def _take_service(self, srv):
        async def _execute():
            return await await_or_execute(srv.callback)
        return _execute

    def _take_timer(self, tmr):
        async def _execute():
            return await await_or_execute(tmr.callback)
        return _execute
""")
        metadata = self.ros / "rclpy-0.dist-info"
        metadata.mkdir()
        (metadata / "METADATA").write_text("Name: rclpy\nVersion: 0\n")
        launch = self.kit / "launch"
        profile = self.invoke(launch / "roskva.py", "profile")
        (launch / "profiles/local-test.json").write_text(profile)
        (self.app / "wheel_app.py").write_text("""
import asyncio, json, launch, sys
from rclpy.executors import Executor

class Wheel:
    topic_name = "/ticks"
    def callback(self):
        return 42

result = asyncio.run(Executor()._take_subscription(Wheel())())
print(json.dumps([sys.executable, sys.argv[1:], launch.origin, result, sys.path]))
""")
        python = self.app / "python3"
        python.symlink_to(sys.executable)
        arguments = ["--ros-args", "-r", "ticks:=two words"]
        ordinary = subprocess.check_output([python, "-m", "wheel_app", *arguments],
                                           cwd=self.app, env=self.env, timeout=5, text=True)
        with socket.create_server(("127.0.0.1", 0)) as server:
            server.settimeout(5)
            self.env.update(ROSKVA_PORT=str(server.getsockname()[1]), ROSKVA_TOKEN="adapter-test-token")
            command = [sys.executable, launch / "launch_prefix.py", "--strict", "--",
                       python, "-m", "wheel_app", *arguments]
            with subprocess.Popen(command, cwd=self.app, env=self.env, text=True,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
                try:
                    with server.accept()[0] as peer, peer.makefile("rb") as reader:
                        peer.settimeout(5)
                        self.assertEqual(reader.readline(), b"adapter-test-token\n")
                        peer.sendall(b"OK\n")
                        rows = [json.loads(line) for line in reader]
                    stdout, stderr = child.communicate(timeout=5)
                    self.assertEqual(child.returncode, 0, stderr)
                finally:
                    if child.poll() is None:
                        child.kill()
        self.assertEqual(json.loads(stdout), json.loads(ordinary))
        _, argv, origin, result, paths = json.loads(stdout)
        self.assertEqual((argv, origin, result), (arguments, "ros", 42))
        self.assertEqual(Path(paths[0]), self.app)
        self.assertFalse(any(Path(p).is_relative_to(self.kit) for p in paths))
        callbacks = [row for row in rows if row["type"] == "callback"]
        self.assertEqual([(c["boundary"], c["entity"]) for c in callbacks], [("invoke", "/ticks#1")])
