# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Exercise the production decoder via the agent CLI and inspect the exported OTLP."""
import asyncio
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "launch" / "tests"))
import test_provider as executors  # Lyrical-shaped executor fixture, no ROS installation
from observer.core import TopicStream, graph_snapshot, log_record, service_record
from shared_io.roskva_wire import Sender
from qualification.outage.records import decode, value
from qualification.recovery_smoke import Receiver, start_agent, wait_for

VALID = (HERE / "v1.ndjson").read_bytes()
INVALID = (HERE / "v1-invalid.ndjson").read_bytes().splitlines(keepends=True)
AGENT = Path(os.environ.get("CARGO_TARGET_DIR", ROOT / "target")) / "debug" / (
    "roskva-agent.exe" if os.name == "nt" else "roskva-agent")


def profile_poll(stamp, **fields):
    """Separate from v1.ndjson, which must still replay on a pre-profile reference binary."""
    poll = dict(type="profile_poll", observed_unix_ns=stamp, interval_ns=1_250_000_000,
                graph_available=True, deferred_nodes=0, logs_enabled=True, log_min_severity=30,
                nodes=[dict(name="/lab/driver", state="visible", instances=2, last_seen_unix_ns=stamp),
                       dict(name="/lab/laser", state="waiting", instances=0),
                       dict(name="/lab/map", state="pending", instances=0, last_seen_unix_ns=stamp - 1_250_000_000),
                       dict(name="/lab/planner", state="missing", instances=0, last_seen_unix_ns=stamp - 2_500_000_000)])
    poll.update(fields)
    return poll


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        self.receiver = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
        self.receiver.changed = threading.Condition()
        self.receiver.signals = []
        self.addCleanup(self.receiver.server_close)
        thread = threading.Thread(target=self.receiver.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.receiver.shutdown)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("OTEL_", "ROSKVA_"))}
        self.env.update(OTEL_EXPORTER_OTLP_ENDPOINT=f"http://127.0.0.1:{self.receiver.server_port}",
                        NO_PROXY="127.0.0.1")

    def live(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.address = probe.getsockname()
        self.env.update(ROSKVA_TOKEN=secrets.token_hex(16), ROSKVA_PORT=str(self.address[1]))
        agent = start_agent(AGENT, self.env)  # also requires EOF on a wrong token
        self.addCleanup(agent.wait, timeout=5)
        self.addCleanup(agent.kill)

    def replay(self, data, *, valid=True):
        result = subprocess.run([AGENT, "replay"], input=data, env=self.env,
                                timeout=10, capture_output=True)
        self.assertEqual(result.returncode, 0 if valid else 1, result.stderr)
        if not valid:
            self.assertIn(b"roskva-agent:", result.stderr)
            self.assertNotIn(b"OTLP export issue", result.stderr)

    def records(self, signal):
        with self.receiver.changed:
            return [item for path, body in self.receiver.signals for item in decode(path, body)[signal]]

    def wait_for_invalid_count(self, expected):
        # A metrics tick can split two bad frames across successive cumulative batches.
        with self.receiver.changed:
            self.assertTrue(self.receiver.changed.wait_for(
                lambda: value(self.records("metrics"), "ros2.collection.events",
                              reason="invalid_input") == expected, timeout=5))

    def status(self):
        result = subprocess.run([AGENT, "status"], env=self.env, check=True, timeout=6, capture_output=True)
        report = json.loads(result.stdout)
        self.assertEqual(report["profile_protocol"], 1)
        return report["observation"]

    def profile_metrics(self, expected):
        # Inspect a single OTLP snapshot. Taking maxima across batches would
        # hide stale-to-visible transitions and removed instance counts.
        def batch():
            for path, body in reversed(self.receiver.signals):
                if path == "/v1/metrics":
                    points = {}
                    for row in decode(path, body)["metrics"]:
                        name, labels = row["name"], row["labels"]
                        if name.startswith("ros2.node."):
                            self.assertEqual(set(labels), {"ros2.node"})
                        elif name.startswith("ros2.observer."):
                            self.assertEqual(labels, {})
                        elif name == "ros2.topic.last_receipt":
                            self.assertEqual(labels, {"ros2.topic": "/lab/scan"})
                        points[name, labels.get("ros2.node")] = row["value"]
                    if points.get(("ros2.node.presence", "/lab/planner")) == expected:
                        return points
                    break
        with self.receiver.changed:
            points = self.receiver.changed.wait_for(batch, timeout=5)
        self.assertIsNotNone(points, f"no planner state {expected}")
        return points

    def test_canonical_replay(self):
        self.replay(VALID)
        self.assertEqual(self.records("logs"), ["wheel Δ"])
        metrics = self.records("metrics")
        self.assertEqual(value(metrics, "ros2.graph.nodes"), 2)
        self.assertEqual(value(metrics, "ros2.topic.observed.messages"), 1)
        self.assertEqual(value(metrics, "ros2.collection.events", reason="producer_queue_full"), 2)
        self.assertEqual(value(metrics, "ros2.collection.events", reason="timer_schedule_unavailable"), 1)
        spans = self.records("spans")
        self.assertEqual(len(spans), 4)
        service = next(s for s in spans if s["name"] == "/wheel/step")
        self.assertEqual(service["end"] - service["start"], 30)
        callbacks = {s["attrs"]["ros2.invocation"]: s["attrs"] for s in spans if s is not service}
        self.assertIs(callbacks["001"]["ros2.timer.deadline_missed"], False)
        self.assertIs(callbacks["002"]["ros2.timer.deadline_missed"], True)
        self.assertEqual(callbacks["002"]["ros2.entity.instance"], "02")
        self.assertNotIn("ros2.timer.deadline_missed", callbacks["003"])

    def test_nullable_and_omitted_fields(self):
        events = [json.loads(line) for line in VALID.splitlines()]
        topic = next(e for e in events if e["type"] == "topic")
        log = next(e for e in events if e["type"] == "log")
        timer = next(e for e in events if e["type"] == "callback")
        events = [dict(topic, gap_ns=None, visible=None, matched=None),
                  dict(log, observed_unix_ns=None),
                  dict(timer, timer=None, start_unix_ns=None, entity_instance=None, delivery=None),
                  dict(timer, timer={"start_delay_ns": 50}),
                  dict(timer, timer={"start_delay_ns": 50, "deadline_ns": None})]
        self.replay(b"".join(Sender._line(e) for e in events))
        self.assertEqual(self.records("logs"), ["wheel Δ"])
        spans = self.records("spans")
        self.assertEqual(len(spans), 2)
        for span in spans:
            self.assertIn("ros2.timer.start_delay_ns", span["attrs"])
            self.assertNotIn("ros2.timer.deadline_missed", span["attrs"])

    def test_profile_poll_replay_and_receipt_time(self):
        stamp = time.time_ns()
        topic = dict(type="topic", topic="/lab/scan", coverage="full")
        events = [profile_poll(stamp, interval_ns=20_000_000_000, deferred_nodes=1),
                  dict(topic, count=1, receipt_unix_ns=stamp),
                  dict(topic, count=0, visible=1, matched=1, receipt_unix_ns=None)]
        self.replay(b"".join(Sender._line(e) for e in events))
        points = self.profile_metrics(4)
        for key, expected in [("fresh", 1), ("graph_available", 1), ("poll_interval", 20),
                              ("logs_enabled", 1), ("log_min_severity", 30), ("deferred_nodes", 1)]:
            self.assertEqual(points["ros2.observer." + key, None], expected)
        for key in ("ros2.observer.last_poll", "ros2.topic.last_receipt"):
            self.assertAlmostEqual(points[key, None], stamp / 1e9, delta=1e-6)
        for name, state, count in [("driver", 2, 2), ("laser", 1, 0), ("map", 3, 0), ("planner", 4, 0)]:
            self.assertEqual(points["ros2.node.presence", "/lab/" + name], state)
            self.assertEqual(points["ros2.node.instances", "/lab/" + name], count)
        self.assertNotIn(("ros2.node.last_seen", "/lab/laser"), points)
        self.assertAlmostEqual(points["ros2.node.last_seen", "/lab/planner"], stamp / 1e9 - 2.5, delta=1e-6)

    def test_largest_node_selection_fits_one_frame(self):
        stamp = time.time_ns()
        nodes = [dict(name=f"/n{i:03}" + "x" * 251, state="visible", instances=1,
                      last_seen_unix_ns=stamp) for i in range(64)]
        frame = Sender._line(profile_poll(stamp, nodes=nodes, interval_ns=20_000_000_000))
        self.assertLessEqual(len(frame), 32769)
        self.replay(frame)
        self.assertEqual({r["labels"]["ros2.node"] for r in self.records("metrics")
                          if r["name"] == "ros2.node.presence"}, {node["name"] for node in nodes})
        for invalid in [nodes + [dict(nodes[0], name="/other")], [dict(nodes[0], name=nodes[0]["name"] + "x")]]:
            self.replay(Sender._line(profile_poll(stamp, nodes=invalid)), valid=False)

    def test_old_and_future_dated_polls_arrive_stale(self):
        for offset in (-60_000_000_000, 60_000_000_000):
            stamp = time.time_ns() + offset
            self.replay(Sender._line(profile_poll(stamp, interval_ns=100_000_000)))
            points = self.profile_metrics(5)
            self.assertEqual(points["ros2.observer.fresh", None], 0)
            self.assertAlmostEqual(points["ros2.observer.last_poll", None], stamp / 1e9, delta=1e-6)
            self.assertNotIn(("ros2.node.instances", "/lab/planner"), points)

    def test_invalid_poll_times_and_inconsistent_rows_fail_replay(self):
        stamp = time.time_ns()
        poll = profile_poll(stamp)
        visible, waiting, pending, missing = poll["nodes"]
        for row in [dict(visible, last_seen_unix_ns=stamp - 1), dict(visible, instances=0),
                    dict(waiting, last_seen_unix_ns=stamp), dict(pending, last_seen_unix_ns=stamp + 1),
                    dict(missing, last_seen_unix_ns=None), dict(missing, name="relative")]:
            with self.subTest(node=row):
                self.replay(Sender._line(dict(poll, nodes=[row])), valid=False)
        for fields in [dict(observed_unix_ns=0), dict(observed_unix_ns=2**63),
                       dict(interval_ns=20_000_000_001), dict(deferred_nodes=4097),
                       dict(graph_available=False, deferred_nodes=1)]:
            with self.subTest(fields=fields):
                self.replay(Sender._line(dict(poll, nodes=[], **fields)), valid=False)

    def test_deferred_names_and_visible_instances_share_the_graph_limit(self):
        # Two visible entries, one waiting literal and two absent names.
        poll = profile_poll(time.time_ns(), deferred_nodes=4094)
        self.replay(Sender._line(poll))
        self.replay(Sender._line(dict(poll, deferred_nodes=4095)), valid=False)

    def test_status_and_otlp_distinguish_missing_stale_unknown_and_recovery(self):
        self.live()
        self.assertIsNone(self.status())
        with socket.create_connection(self.address, timeout=3) as peer:
            peer.sendall(self.env["ROSKVA_TOKEN"].encode() + b"\n")
            self.assertEqual(peer.makefile("rb").readline(), b"OK\n")
            poll = profile_poll(time.time_ns())
            peer.sendall(Sender._line(poll))
            report = self.status()
            self.assertTrue(report["fresh"])
            self.assertEqual(report["observed_unix_ns"], poll["observed_unix_ns"])
            self.assertEqual({r["name"]: r["state"] for r in report["nodes"]},
                             {r["name"]: r["state"] for r in poll["nodes"]})
            points = self.profile_metrics(4)
            self.assertEqual(points["ros2.observer.fresh", None], 1)
            self.assertEqual(points["ros2.observer.poll_interval", None], 1.25)
            # Traffic on the same connection must never refresh a profile poll.
            deadline = time.monotonic() + 8
            while report["fresh"]:
                self.assertLess(time.monotonic(), deadline, "profile did not become stale")
                self.assertLess(report["age_ns"], 3 * poll["interval_ns"])
                peer.sendall(Sender._line(dict(type="graph", nodes=8, publishers=0, subscriptions=0)))
                report = self.status()
            self.assertGreaterEqual(report["age_ns"], 3 * poll["interval_ns"])
            self.assertFalse(report["graph_available"])
            self.assertEqual(len(report["nodes"]), len(poll["nodes"]))
            for row in report["nodes"]:
                self.assertEqual(row["state"], "stale")
                self.assertIsNone(row["instances"])
            stale = self.profile_metrics(5)
            self.assertEqual(stale["ros2.graph.nodes", None], 8)
            self.assertEqual(stale["ros2.observer.fresh", None], 0)
            self.assertEqual(stale["ros2.observer.graph_available", None], 0)
            self.assertEqual(stale["ros2.observer.last_poll", None], points["ros2.observer.last_poll", None])
            self.assertFalse(any(key == "ros2.node.instances" for key, _ in stale))

            prior = poll["nodes"][-1]["last_seen_unix_ns"]
            unknown = dict(name="/lab/planner", state="unknown", last_seen_unix_ns=prior)
            peer.sendall(Sender._line(profile_poll(time.time_ns(), graph_available=False, nodes=[unknown])))
            failed = self.profile_metrics(0)
            self.assertEqual(failed["ros2.observer.fresh", None], 1)
            self.assertEqual(failed["ros2.observer.graph_available", None], 0)
            self.assertNotIn(("ros2.node.instances", "/lab/planner"), failed)
            self.assertNotIn(("ros2.node.presence", "/lab/driver"), failed)
            self.assertAlmostEqual(failed["ros2.node.last_seen", "/lab/planner"], prior / 1e9, delta=1e-6)

            stamp = time.time_ns()
            node = dict(name="/lab/planner", state="visible", instances=1, last_seen_unix_ns=stamp)
            peer.sendall(Sender._line(profile_poll(stamp, nodes=[node], logs_enabled=False, log_min_severity=0)))
            recovered = self.profile_metrics(2)
            self.assertEqual(recovered["ros2.node.instances", "/lab/planner"], 1)
            self.assertEqual(recovered["ros2.observer.graph_available", None], 1)
            self.assertEqual(recovered["ros2.observer.logs_enabled", None], 0)
            self.assertEqual(recovered["ros2.observer.log_min_severity", None], 0)
            self.assertAlmostEqual(recovered["ros2.node.last_seen", "/lab/planner"], stamp / 1e9, delta=1e-6)
            self.assertEqual(self.status()["nodes"], [node])

    def test_replay_rejects_each_invalid_frame(self):
        for frame in [*INVALID, b"{bad json}\n", b"\n", VALID.rstrip(b"\n")]:
            with self.subTest(frame=frame[:80]):
                self.replay(frame, valid=False)

    def test_authentication_and_live_recovery(self):
        self.live()
        with socket.create_connection(self.address, timeout=3) as peer:
            peer.sendall(self.env["ROSKVA_TOKEN"].encode() + b"\n")
            self.assertEqual(peer.makefile("rb").readline(), b"OK\n")
            peer.sendall(b"".join(INVALID) + b"{bad json}\n" + VALID)
            peer.shutdown(socket.SHUT_WR)
            self.assertEqual(peer.recv(1), b"")
        wait_for(self.receiver, "/v1/logs", "wheel Δ", timeout=5)
        self.wait_for_invalid_count(len(INVALID) + 1)

    def test_frame_limit_in_utf8_bytes_excludes_lf(self):
        message = next(e for e in map(json.loads, VALID.splitlines()) if e["type"] == "log")
        message["body"] += "a" * (32769 - len(Sender._line(message)))
        exact = Sender._line(message)
        self.assertEqual(len(exact), 32769)
        self.replay(exact)
        self.assertEqual(self.records("logs"), [message["body"]])
        oversized = exact[:-1] + b" \n"
        self.replay(oversized, valid=False)
        self.live()
        for frame in (oversized, exact[:-1]):
            with socket.create_connection(self.address, timeout=3) as peer:
                peer.sendall(self.env["ROSKVA_TOKEN"].encode() + b"\n")
                self.assertEqual(peer.makefile("rb").readline(), b"OK\n")
                peer.sendall(frame)
                peer.shutdown(socket.SHUT_WR)
                self.assertEqual(peer.recv(1), b"")
        self.wait_for_invalid_count(2)

    def test_observer_and_python_invocation(self):
        self.live()
        node = SimpleNamespace(get_name=lambda: "observer", get_namespace=lambda: "/",
                               get_node_names_and_namespaces=lambda: [("wheel", "/")],
                               get_topic_names_and_types=lambda: [])
        graph, _ = graph_snapshot(node)
        log = SimpleNamespace(msg="clock", name="wheel", level=20, file="wheel.py", function="tick",
                              line=1, stamp=SimpleNamespace(sec=-1, nanosec=0))
        info = SimpleNamespace(REQUEST_SENT=1, RESPONSE_RECEIVED=2, event_type=1,
                               client_gid=b"ab", sequence_number=-1, stamp=SimpleNamespace(sec=1, nanosec=0))
        with patch.dict(os.environ, self.env, clear=True):
            sender = Sender()
        try:
            for event in (graph, TopicStream("/wheel").observation(), log_record(log, "unknown"),
                          service_record("/step", info, "unix", 0)):
                self.assertTrue(sender.emit(event))
            info.event_type = 2
            info.stamp.nanosec = 123
            self.assertTrue(sender.emit(service_record("/step", info, "unix", 0)))
            with patch.object(executors, "await_or_execute", executors.await_or_execute), \
                    patch.object(executors.Executor, "_take_timer", executors.Executor._take_timer):
                executors.rclpy_provider.install(executors, sender)
                entity = executors.Entity()
                entity.callback = lambda _message: 42
                self.assertEqual(asyncio.run(executors.Executor()._take_subscription(entity)()), 42)
        finally:
            sender.close(timeout=2)
        wait_for(self.receiver, "/v1/traces", "ros2.callback.invoke", timeout=5)
        wait_for(self.receiver, "/v1/logs", "clock", timeout=5)
        wait_for(self.receiver, "/v1/metrics", "producer_connected", timeout=5)
        metrics = self.records("metrics")
        self.assertEqual(value(metrics, "ros2.graph.nodes"), 1)
        self.assertEqual(value(metrics, "ros2.topic.observed.messages"), 1)
        self.assertEqual(self.records("logs"), ["clock"])
        spans = {s["name"]: s for s in self.records("spans")}
        self.assertEqual(spans["/step"]["end"] - spans["/step"]["start"], 123)
        attrs = spans["ros2.callback.invoke"]["attrs"]
        self.assertEqual((attrs["ros2.runtime"], attrs["ros2.kind"]), ("rclpy", "subscription"))

    @unittest.skipUnless(os.name == "posix" and shutil.which("c++"), "requires C++17 on Unix")
    def test_native_dispatch(self):
        with tempfile.TemporaryDirectory() as temp:
            driver = Path(temp) / "recorder"
            subprocess.run(["c++", "-std=c++17", "-pthread", ROOT / "native/tests/recorder_driver.cpp",
                            ROOT / "adapters/rclcpp/callback_recorder.cpp", "-ldl", "-o", driver], check=True)
            self.live()
            subprocess.run([driver], stdin=subprocess.DEVNULL, env=self.env, check=True, timeout=5)
        wait_for(self.receiver, "/v1/traces", "/wheel/step", timeout=5)
        spans = self.records("spans")
        self.assertEqual([s["name"] for s in spans], ["ros2.executor.dispatch"] * 3)
        attrs = [s["attrs"] for s in spans]
        self.assertTrue(all(row["ros2.runtime"] == "rclcpp" for row in attrs))
        self.assertEqual([row["ros2.invocation"] for row in attrs], ["1", "2", "3"])
        self.assertEqual(attrs[-1]["ros2.outcome"], "error")
