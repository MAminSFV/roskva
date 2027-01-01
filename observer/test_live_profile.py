# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Live observer with real Rust admission and synthetic ROS endpoints."""
import contextlib
import io
import os
from pathlib import Path
import sys
from types import SimpleNamespace as Obj
import unittest
from unittest.mock import Mock, patch

from adapters.observer.__main__ import Observer, ReaderRemovalError, parse_options
from adapters.observer.profile import ProfileSession, library_path
from roskva_cli.profiles import ProfileError

TARGET = Path(os.environ.get("CARGO_TARGET_DIR", Path(__file__).resolve().parents[1] / "target"))
LIB = TARGET / "debug/deps" / library_path().name
TYPE = "std_msgs/msg/String"
RULES = b"""version: 1
namespaces: {include: [/robot1]}
nodes: {include: ["/robot1/**"]}
topics: {include: [/robot1/fixed, "/robot1/*"], exclude: [/robot1/private]}
logs:
  enabled: true
  min_severity: WARN
  loggers: {include: ["nav.**"], exclude: ["nav.secret.**"]}
"""


class Graph:
    def __init__(self):
        self.pubs = {}
        self.readers = {}
        self.remaps = {}
        self.context = Obj(get_domain_id=lambda: 43)
        self.create_timer = Mock()
        self.get_name = lambda: "observer"
        self.get_namespace = lambda: "/"
        self.get_node_names_and_namespaces = lambda: [("observer", "/"), ("driver", "/robot1")]

    def resolve_topic_name(self, name):
        return self.remaps.get(name, name)

    def get_topic_names_and_types(self):
        return [(name, []) for name in self.pubs.keys() | self.readers.keys()]

    def get_publishers_info_by_topic(self, topic):
        return [Obj(node_name="driver", node_namespace="/robot1", topic_type=ty) for ty in self.pubs.get(topic, [])]

    def get_subscriptions_info_by_topic(self, topic):
        return [Obj(node_name="observer", node_namespace="/")] if topic in self.readers else []

    def create_subscription(self, interface, topic, callback, qos, **kwargs):
        if topic in self.readers:
            raise AssertionError("duplicate reader")
        reader = Obj(callback=callback, get_publisher_count=lambda: 1, topic=topic,
                     interface=interface, qos=qos)
        self.readers[topic] = reader
        return reader

    def destroy_subscription(self, reader):
        return self.readers.pop(reader.topic) is reader


class LiveProfileTests(unittest.TestCase):
    def setUp(self):
        self.node = Graph()
        self.frames = []
        self.stderr = self.enterContext(contextlib.redirect_stderr(io.StringIO()))
        self.enterContext(patch("adapters.observer.profile.library_path", return_value=LIB))
        self.enterContext(patch("time.sleep"))
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.enterContext(patch.dict(sys.modules, {
            "rcl_interfaces.msg": Mock(), "rclpy.clock": Mock(), "rclpy.qos": Mock(),
            "rclpy.utilities": Obj(get_rmw_implementation_identifier=lambda: "test"),
            "rosidl_runtime_py.utilities": Obj(get_message=lambda name: name, get_service=lambda name: Obj(Event=name))
        }))

    def observe(self, *args, rules=RULES):
        options = parse_options(args)
        session = self.enterContext(contextlib.closing(ProfileSession(rules, options.interval)))
        return Observer(self.node, Obj(emit=self.frames.append), options, profile=session)

    def latest_poll(self):
        return next(frame for frame in reversed(self.frames) if frame["type"] == "profile_poll")

    def test_one_atomic_profile_frame_per_poll_with_selected_nodes_only(self):
        graph = [("planner", "/robot1"), ("planner", "/robot1"), ("planner", "/robot10"),
                 ("private", "/robot1"), ("observer", "/")]
        self.node.get_node_names_and_namespaces = lambda: graph
        rules = RULES.replace(b'include: ["/robot1/**"]',
                              b'include: ["/robot1/**", "/robot1/lidar"], exclude: ["/robot1/private"]')
        ob = self.observe("--interval", "0.25", "--no-logs", rules=rules)
        self.assertEqual(self.node.readers, {})
        first = self.latest_poll()
        self.assertTrue(first["graph_available"])
        self.assertFalse(first["logs_enabled"])
        self.assertEqual((first["interval_ns"], first["log_min_severity"]), (250_000_000, 0))
        self.assertEqual(first["nodes"], [
            dict(name="/robot1/lidar", state="waiting", instances=0, last_seen_unix_ns=None),
            dict(name="/robot1/planner", state="visible", instances=2,
                 last_seen_unix_ns=first["observed_unix_ns"])])
        graph[:2] = [("substitute", "/ignored")] * 2
        ob.refresh()
        self.assertEqual(self.latest_poll()["nodes"][1]["state"], "pending")
        with patch.object(self.node, "get_topic_names_and_types", side_effect=RuntimeError("secret")):
            ob.refresh()
        failed = self.latest_poll()
        self.assertFalse(failed["graph_available"])
        self.assertTrue(all(n["state"] == "unknown" and n["instances"] is None for n in failed["nodes"]))
        for expected in ("pending", "missing"):
            ob.refresh()
            planner = self.latest_poll()["nodes"][1]
            self.assertEqual(planner["state"], expected)
            self.assertEqual(planner["last_seen_unix_ns"], first["observed_unix_ns"])
        graph[0] = ("planner", "/robot1")
        ob.refresh()
        self.assertEqual(self.latest_poll()["nodes"][1]["instances"], 1)
        self.assertEqual(self.latest_poll()["nodes"][1]["state"], "visible")
        self.assertEqual([f["nodes"] for f in self.frames if f["type"] == "graph"], [4] * 5)
        self.assertEqual(sum(f["type"] == "profile_poll" for f in self.frames), 6)
        for secret in ["substitute", "private", "secret", "/robot10", "nav.**"]:
            self.assertNotIn(secret, repr(self.frames) + self.stderr.getvalue())

    def test_profile_reports_actual_log_reader_and_late_node_budget(self):
        ob = self.observe()
        self.assertTrue(self.latest_poll()["logs_enabled"])
        self.assertEqual(self.latest_poll()["log_min_severity"], 30)
        self.node.get_node_names_and_namespaces = lambda: [(f"late{n}", "/robot1") for n in range(66)]
        ob.refresh()
        self.assertEqual(self.latest_poll()["deferred_nodes"], 3)  # retain the absent driver
        self.assertEqual(len(self.latest_poll()["nodes"]), 64)
        self.assertIn("profile_deferred", self.stderr.getvalue())
        self.assertEqual(set(self.node.readers), {"/rosout"})

    def test_denied_log_reader_is_reported_as_disabled(self):
        env = {"ROS_SECURITY_ENABLE": "true", "ROS_SECURITY_STRATEGY": "Enforce"}
        with patch.dict(os.environ, env), patch("adapters.observer.secure_readers.reader_denials",
                                               return_value=({"/rosout"}, "verified_reader_denials")):
            self.observe()
        self.assertNotIn("/rosout", self.node.readers)
        self.assertFalse(self.latest_poll()["logs_enabled"])
        self.assertEqual(self.latest_poll()["log_min_severity"], 0)

    def test_dynamic_membership_recovers_without_payload_or_stale_gap(self):
        node = self.node
        ob = self.observe("--no-logs", "--topic-qos", "reliable")
        self.assertEqual(node.readers, {})
        name = "/robot1/scan"
        node.pubs = {name: [TYPE, TYPE], "/robot1/fixed": [TYPE],
                     "/robot1/private": [TYPE], "/robot10/scan": [TYPE]}
        ob.refresh()
        self.assertEqual(set(node.readers), {name, "/robot1/fixed"})
        self.assertEqual(ob.streams[name].status, "partial")
        old = node.readers[name].callback
        old(b"secret")
        old(b"secret")
        self.assertIn("gap_ns", self.frames[-1])
        self.assertGreater(self.frames[-1]["receipt_unix_ns"], 0)
        node.pubs.clear()
        ob.refresh()
        with patch.object(node, "get_node_names_and_namespaces", side_effect=RuntimeError()):
            ob.refresh()
        self.assertIn(name, node.readers)
        ob.refresh()
        self.assertEqual(set(node.readers), {"/robot1/fixed"})
        node.pubs[name] = [TYPE]
        ob.refresh()
        before = len(self.frames)
        old(b"stale")
        self.assertEqual(len(self.frames), before)
        node.readers[name].callback(b"secret")
        self.assertNotIn("gap_ns", self.frames[-1])
        for value in ["secret", "private", "/robot10"]:
            self.assertNotIn(value, repr(self.frames) + self.stderr.getvalue())

    def test_type_conflict_change_and_unsupported_interface(self):
        name = "/robot1/scan"
        self.node.pubs[name] = [TYPE]
        ob = self.observe()
        self.node.pubs[name].append("std_msgs/msg/Int32")
        ob.refresh()
        self.assertNotIn(name, self.node.readers)
        self.node.pubs[name] = ["std_msgs/msg/Int32"]
        ob.refresh()
        self.assertEqual(self.node.readers[name].interface, "std_msgs/msg/Int32")
        self.node.pubs[name] = ["unexpected"]
        ob.refresh()
        self.assertNotIn(name, self.node.readers)
        self.assertIn("profile_deferred", self.stderr.getvalue())

    def test_rejected_snapshots_do_not_advance_absence_or_discard_readers(self):
        name = "/robot1/scan"
        self.node.pubs[name] = [TYPE]
        ob = self.observe()
        original = self.node.readers[name]
        self.node.pubs = {"relative": [TYPE]}
        ob.refresh()
        ob.refresh()
        self.assertEqual(ob.state["graph"], "graph_unavailable")
        self.node.pubs.clear()
        ob.refresh()
        self.assertIs(self.node.readers[name], original)
        ob.refresh()
        self.assertNotIn(name, self.node.readers)

    def test_failed_retirement_stops_instead_of_binding_a_second_reader(self):
        name = "/robot1/scan"
        self.node.pubs[name] = [TYPE]
        ob = self.observe()
        self.node.pubs[name] = ["std_msgs/msg/Int32"]
        with patch.object(self.node, "destroy_subscription", return_value=False):
            with self.assertRaises(ReaderRemovalError):
                ob.refresh()
        self.assertEqual(self.node.readers[name].interface, TYPE)

    def test_deferred_wildcards_are_retried_and_readers_cannot_exceed_budget(self):
        ob = self.observe("--no-logs")
        self.node.pubs = {f"/robot1/t{n:02}": [TYPE] for n in range(16)}
        ob.refresh()
        # One slot is reserved by the waiting literal /robot1/fixed.
        self.assertEqual(len(self.node.readers), 15)
        del self.node.pubs["/robot1/t00"]
        ob.refresh()
        self.assertNotIn("/robot1/t15", self.node.readers)
        ob.refresh()
        self.assertEqual(len(self.node.readers), 15)
        self.assertIn("/robot1/t15", self.node.readers)

    def test_initial_overflow_prevents_even_rosout(self):
        self.node.pubs = {f"/robot1/t{n}": [TYPE] for n in range(17)}
        with self.assertRaises(ProfileError):
            self.observe()
        self.assertFalse(self.node.readers)

    def test_log_gate_precedes_any_access_to_rejected_body(self):
        ob = self.observe("--simulated-logs")
        send = self.node.readers["/rosout"].callback
        # Rejected objects deliberately have no body or source attributes.
        for name, level in [("nav.secret.raw", 50), ("nav", 20), ("nav", 31), ("nav\0", 40),
                            ("other", 50), ("nav", 30 + 2**32)]:
            send(Obj(name=name, level=level))
        send(Obj(name="nav.core", level=30, msg="kept", file="control.py", function="timer", line=5,
                 stamp=Obj(sec=7, nanosec=123)))
        ob.refresh()
        logs = [row for row in self.frames if row["type"] == "log"]
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["body"], "kept")
        self.assertEqual(logs[0]["clock"], "simulated")
        self.assertEqual(logs[0]["stamp_ns"], 7000000123)
        self.assertEqual(logs[0]["file"], "control.py")
        self.assertNotIn("secret", repr(self.frames) + self.stderr.getvalue())
        self.assertEqual({row["reason"]: row["count"] for row in self.frames
                          if row.get("reason", "").startswith("profile_log_")}, {
                              "profile_log_accepted": 1, "profile_log_filtered": 6, "profile_log_unclassified": 3})

    def test_profile_defaults_and_no_logs_override(self):
        for args, rules in [((), b"version: 1"), (("--no-logs",), RULES)]:
            self.observe(*args, rules=rules)
            self.assertNotIn("/rosout", self.node.readers)

    def test_dynamic_sros_denial_and_remapped_literal_are_anonymous(self):
        self.node.remaps["/robot1/fixed"] = "/other"
        env = {"ROS_SECURITY_ENABLE": "true", "ROS_SECURITY_STRATEGY": "Enforce"}
        with patch.dict(os.environ, env), patch("adapters.observer.secure_readers.reader_denials",
                                               return_value=({"/robot1/locked"}, "verified_reader_denials")):
            ob = self.observe("--no-logs")
            self.node.pubs["/robot1/locked"] = [TYPE]
            ob.refresh()
        self.assertFalse(self.node.readers)
        self.assertIn("policy_denied", self.stderr.getvalue())
        for name in ["/robot1/fixed", "/robot1/locked", "/other"]:
            self.assertNotIn(name, self.stderr.getvalue() + repr(self.frames))

    def test_unavailable_policy_never_enables_a_log_reader(self):
        with patch("adapters.observer.profile.library_path", return_value=LIB.with_name("missing")):
            with self.assertRaises(ProfileError):
                self.observe()
        self.node.remaps["/rosout"] = "/robot1/private"
        with self.assertRaises(ValueError):
            self.observe()
        self.assertFalse(self.node.readers)
