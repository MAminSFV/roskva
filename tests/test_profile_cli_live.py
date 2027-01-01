# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Installed CLI through Rust profile and agent to OTLP. Only ROS is simulated."""
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import unittest

from deployment.inventory import AGENT, copy_sources, profile_library, runtime_sources
from qualification.outage.records import decode
from qualification.profile_live import Evidence
from qualification.recovery_smoke import Receiver, ThreadingHTTPServer, wait_for

ROOT = Path(__file__).resolve().parents[1]

ROS = """
from contextlib import nullcontext
from types import SimpleNamespace as Obj
import signal
import sys

for name in ("rclpy.clock", "rclpy.executors", "rclpy.impl.implementation_singleton", "rclpy.node",
             "rclpy.qos", "rclpy.utilities", "rcl_interfaces.msg", "rosidl_runtime_py.utilities"):
    sys.modules[name] = sys.modules[__name__]
rclpy_implementation = Obj(RCLError=RuntimeError)
ExternalShutdownException = EOFError
ClockType = Obj(STEADY_TIME=1)
Clock = QoSProfile = Log = Obj
ReliabilityPolicy = Obj(BEST_EFFORT=1, RELIABLE=2)
DurabilityPolicy = Obj(VOLATILE=1)
def get_rmw_implementation_identifier(): return "fixture"
def remove_ros_args(args): return args
def init(args): return nullcontext()
def get_message(name): return name
def get_service(name): raise AssertionError("unexpected service")

class Node:
    def __init__(self, name, **kwargs):
        self.name, self.readers = name, {}
        self.context = Obj(get_domain_id=lambda: 42)
    def get_name(self): return self.name
    def get_namespace(self): return "/"
    def get_node_names_and_namespaces(self):
        return [(self.name, "/"), ("sensor", "/robot"), ("sensor", "/robot10"), ("hidden", "/robot")]
    def get_topic_names_and_types(self): return [("/robot/scan", []), ("/robot10/scan", [])]
    def get_publishers_info_by_topic(self, name):
        return [Obj(node_name="sensor", node_namespace=name.rpartition("/")[0], topic_type="std_msgs/msg/String")]
    def get_subscriptions_info_by_topic(self, name): return []
    def resolve_topic_name(self, name): return name
    def create_timer(self, interval, callback, **kwargs): self.tick = callback
    def create_subscription(self, interface, name, callback, qos, **kwargs):
        assert name not in self.readers
        self.readers[name] = callback
        return Obj(get_publisher_count=lambda: 1)
    def destroy_node(self): pass

def spin(node):
    assert set(node.readers) == {"/robot/scan", "/rosout"}
    node.readers["/robot/scan"](b"private-payload")
    for name, level, body in [("nav", 30, "allowed-warning"), ("nav", 20, "private-info"),
                              ("nav.noisy", 50, "private-excluded"), ("other", 40, "private-outside"),
                              ("nav", 40, "allowed-error")]:
        node.readers["/rosout"](Log(name=name, level=level, msg=body, stamp=Obj(sec=1, nanosec=0),
                                    file="sample.py", function="spin", line=1))
    node.tick()
    signal.pause()
"""


class LiveProfileCLI(unittest.TestCase):
    def test_staged_profile_collection(self):
        with tempfile.TemporaryDirectory() as tmp, ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as receiver:
            base = Path(tmp).resolve()
            kit = base / "installed runtime"
            copy_sources(kit, runtime_sources(ROOT), runtime=True)
            debug = Path(os.environ.get("CARGO_TARGET_DIR", ROOT / "target")).resolve() / "debug"
            (kit / AGENT).symlink_to(debug / AGENT)
            (kit / profile_library()).symlink_to(debug / "deps" / profile_library())
            (base / "rclpy").mkdir()
            (base / "rclpy/__init__.py").write_text(ROS)
            profile = base / "robot profile.yaml"
            profile.write_text("""version: 1
namespaces: {include: [/robot]}
nodes: {include: ["/robot/**", /robot/late], exclude: [/robot/hidden]}
topics: {include: ["/**/scan"]}
logs:
  enabled: true
  min_severity: WARN
  loggers: {include: ["nav.**"], exclude: ["nav.noisy"]}
""")
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
            env = dict(PATH=os.defpath, PYTHONPATH=str(base), PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1",
                       ROSKVA_SCOPE="lab", ROSKVA_PORT=str(port), NO_PROXY="127.0.0.1",
                       OTEL_EXPORTER_OTLP_ENDPOINT=f"http://127.0.0.1:{receiver.server_port}")
            receiver.changed = threading.Condition()
            receiver.signals = []
            threading.Thread(target=receiver.serve_forever, daemon=True).start()
            cmd = [sys.executable, kit / "roskva", "observe", "--config", profile.name, "--interval", "2"]
            with subprocess.Popen(cmd, cwd=base, env=env, start_new_session=True,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as proc:
                try:
                    wait_for(receiver, "/v1/metrics", "profile_log_filtered")
                    wait_for(receiver, "/v1/logs", "allowed-error")
                finally:
                    if proc.poll() is None:
                        proc.send_signal(signal.SIGINT)
                    try:
                        console, _ = proc.communicate(timeout=18)
                    except subprocess.TimeoutExpired:
                        os.killpg(proc.pid, signal.SIGKILL)
                        raise
                    finally:
                        receiver.shutdown()
                evidence = Evidence("lab", "/robot/scan", "nav", ["private-", "/robot10", "/robot/hidden", "nav.noisy"], True)
                evidence.check_private(console)
                self.assertEqual(proc.returncode, 130, console)
                evidence.drain(receiver)
                evidence.finish()
                points = {(row["name"], row["labels"].get("ros2.node")): row["value"]
                          for path, data in receiver.signals for row in decode(path, data)["metrics"]}
                self.assertEqual(points["ros2.graph.nodes", None], 3)
                self.assertEqual(points["ros2.node.presence", "/robot/sensor"], 2)
                self.assertEqual(points["ros2.node.presence", "/robot/late"], 1)
                self.assertNotIn(("ros2.node.last_seen", "/robot/late"), points)
                self.assertEqual(points["ros2.node.last_seen", "/robot/sensor"],
                                 points["ros2.observer.last_poll", None])
                self.assertEqual(points["ros2.observer.poll_interval", None], 2)
                self.assertGreater(points["ros2.topic.last_receipt", None], 0)
