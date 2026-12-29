# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
import unittest
import io
import json
from types import SimpleNamespace as Obj
from unittest.mock import patch

from observer.__main__ import Observer, parse_options, resolve_selections
from observer.core import TopicStream, log_record, selections, service_record


class ObservationContract(unittest.TestCase):
    def test_service_match_count_reports_transitions_and_unknown(self):
        observer = object.__new__(Observer)
        observer.service_matches = {}
        with patch("sys.stderr", new_callable=io.StringIO) as log:
            for count in (0, 1, 1, 0):
                observer.report_service_matches("/add", Obj(get_publisher_count=lambda: count))
            def unsupported():
                raise NotImplementedError
            observer.report_service_matches("/add", Obj(get_publisher_count=unsupported))
        rows = [json.loads(line) for line in log.getvalue().splitlines()]
        self.assertEqual([r["matched_publishers"] for r in rows], [0, 1, 0, None])
        self.assertTrue(all(r["service"] == "/add" and r["observed_unix_ns"] > 0 for r in rows))

    def test_partial_writer_coverage_and_adjacent_gaps(self):
        stream = TopicStream("/ticks")
        self.assertEqual(stream.snapshot(2, 1), {"type": "topic", "topic": "/ticks", "count": 0,
                                                "coverage": "partial", "visible": 2, "matched": 1})
        self.assertNotIn("gap_ns", stream.observation(101))
        self.assertEqual(stream.observation(124)["gap_ns"], 23)
        self.assertEqual(stream.snapshot(None, 1)["coverage"], "unknown")
        self.assertEqual(stream.snapshot(0, 0)["coverage"], "unavailable")
        self.assertEqual(stream.snapshot(2, 2)["coverage"], "full")
        self.assertEqual(stream.snapshot(1, 2)["coverage"], "unknown")

    def test_local_topic_reports_publish_transitions_and_throttle_stable_counts(self):
        stream = TopicStream("/ticks")
        stream.snapshot(1, 1)
        self.assertEqual(stream.local_report(1, 1, 100)["received"], 0)
        stream.observation(1)
        self.assertIsNone(stream.local_report(1, 1, 101))
        stream.snapshot(2, 1)
        self.assertEqual(stream.local_report(2, 1, 102),
                         {"event": "topic_coverage", "topic": "/ticks", "coverage": "partial",
                          "visible": 2, "matched": 1, "received": 1})
        stream.observation(2)
        self.assertIsNone(stream.local_report(2, 1, 106))
        self.assertEqual(stream.local_report(2, 1, 107)["received"], 2)
        self.assertIsNone(stream.local_report(2, 1, 200))

    def test_client_only_events_no_payload(self):
        info = Obj(REQUEST_SENT=0, RESPONSE_RECEIVED=3, event_type=3, stamp=Obj(sec=2, nanosec=3),
                   client_gid=bytes([1] * 16), sequence_number=42, contents="sentinel")
        self.assertEqual(service_record("/add", info, "unknown", 5),
                         {"type": "service", "service": "/add", "phase": "response", "gid": "01" * 16,
                          "sequence": 42, "stamp_ns": 2000000003, "clock": "unknown", "epoch": 5})
        info.event_type = 2
        self.assertIsNone(service_record("/add", info, "unix", 5))

    @patch("observer.core.time.time_ns", return_value=123456789)
    def test_log_mapping_preserves_original_and_observed_stamps(self, _now):
        msg = Obj(msg="warning", name="wheel", level=30, stamp=Obj(sec=0, nanosec=940),
                  file="wheel.py", function="tick", line=3)
        self.assertEqual(log_record(msg, "unknown"),
                         {"type": "log", "observed_unix_ns": 123456789,
                          "body": "warning", "logger": "wheel", "severity": 30,
                          "stamp_ns": 940, "clock": "unknown", "file": "wheel.py",
                          "function": "tick", "line": 3})

    def test_allowlist_and_typing(self):
        opts = parse_options(["--topic", "/a", "--service", "/add=example_interfaces/srv/AddTwoInts",
                              "--unix-service", "/add"])
        self.assertEqual(opts.topic, {"/a": None})
        self.assertEqual(opts.service, {"/add": "example_interfaces/srv/AddTwoInts"})
        for invalid in (["/a", "/a"], ["/a=std_msgs/srv/Int64"], ["relative"]):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                selections(invalid, "msg")

    def test_logs_can_be_excluded_without_changing_default_observation(self):
        self.assertFalse(parse_options([]).no_logs)
        self.assertTrue(parse_options(["--no-logs", "--topic", "/scan"]).no_logs)
        with patch("sys.stderr", new_callable=io.StringIO), self.assertRaises(SystemExit):
            parse_options(["--no-logs", "--unix-logs"])

    def test_clock_provenance_requires_an_explicit_stream_declaration(self):
        unspecified = parse_options(["--service", "/clock"])
        self.assertEqual(unspecified.service_clocks, {})
        self.assertEqual(unspecified.log_clock, "unknown")
        explicit = parse_options(["--simulated-logs", "--service", "/wheel", "--simulated-service", "/wheel"])
        self.assertEqual(explicit.service_clocks, {"/wheel": "simulated"})
        self.assertEqual(explicit.log_clock, "simulated")
        for invalid in (["--unix-logs", "--simulated-logs"], ["--simulated-service", "/missing"],
                        ["--service", "/wheel", "--unix-service", "/wheel", "--simulated-service", "/wheel"]):
            with self.subTest(invalid=invalid), patch("sys.stderr", new_callable=io.StringIO), self.assertRaises(SystemExit):
                parse_options(invalid)

    def test_graph_count_filters_self_across_all_topics(self):
        def endpoint(name):
            return Obj(node_name=name, node_namespace="/", topic_type="std_msgs/msg/Int64")
        observer = object.__new__(Observer)
        observer.remaps = {}
        observer.streams = {"/ticks": TopicStream("/ticks")}
        observer.node = Obj(get_name=lambda: "observer", get_namespace=lambda: "/",
                            resolve_topic_name=lambda name: name,
                            get_node_names_and_namespaces=lambda: [("observer", "/"), ("wheel", "/")],
                            get_topic_names_and_types=lambda: [("/ticks", []), ("/parameter_events", [])],
                            get_publishers_info_by_topic=lambda name: [endpoint("wheel")] if
                            name == "/ticks" else [endpoint("observer")],
                            get_subscriptions_info_by_topic=lambda name: [endpoint("observer")])
        graph, writers = observer.visible_graph()
        self.assertEqual(writers, {"/ticks": ["std_msgs/msg/Int64"]})
        self.assertEqual(graph, {"type": "graph", "nodes": 1, "publishers": 1, "subscriptions": 0})

    def test_remapped_discovery_coverage_and_attribution_use_the_bound_graph_name(self):
        from unittest.mock import Mock
        import sys
        captures = []
        mapping = {"/scan": "/robot/scan", "/robot/scan": "/wrong",
                   "/trigger/_service_event": "/robot/trigger/_service_event"}
        bind = Mock(return_value=Obj(get_publisher_count=lambda: 1))
        writer = Obj(node_name="robot", node_namespace="/", topic_type="std_msgs/msg/Int64")
        node = Obj(
            resolve_topic_name=lambda n: mapping.get(n, n),
            resolve_service_name=lambda n: "/robot" + n,
            create_subscription=bind, create_timer=Mock(), context=Obj(get_domain_id=lambda: 0),
            get_name=lambda: "observer", get_namespace=lambda: "/",
            get_node_names_and_namespaces=lambda: [("observer", "/"), ("robot", "/")],
            get_topic_names_and_types=lambda: [("/robot/scan", [])],
            get_publishers_info_by_topic=lambda n: [writer, writer] if n == "/scan" else [],
            get_subscriptions_info_by_topic=lambda n: [],
            get_service_names_and_types=lambda: [("/robot/add", ["demo/srv/Add"]),
                                                 ("/robot/trigger", ["demo/srv/Trigger"])])
        options = parse_options(["--no-logs", "--topic", "/scan", "--service", "/add", "--unix-service", "/add",
                                 "--service", "/trigger"])
        modules = {"rcl_interfaces.msg": Mock(), "rclpy.clock": Mock(), "rclpy.qos": Mock(),
                   "rclpy.utilities": Obj(get_rmw_implementation_identifier=lambda: "test"),
                   "rosidl_runtime_py.utilities": Obj(
                       get_message=lambda name: name, get_service=lambda name: Obj(Event=name))}
        with patch.dict(sys.modules, modules), patch.dict("os.environ", {}, clear=True), patch("builtins.print"):
            observer = Observer(node, Obj(emit=captures.append), options)
        self.assertEqual([call.args[:2] for call in bind.call_args_list], [
            ("std_msgs/msg/Int64", "/scan"), ("demo/srv/Add", "/robot/add/_service_event"),
            ("demo/srv/Trigger", "/trigger/_service_event")])
        bind.call_args_list[0].args[2](b"sample")
        self.assertEqual([row for row in captures if row["type"] == "topic"], [
            {"type": "topic", "topic": "/robot/scan", "visible": 2, "matched": 1,
             "coverage": "partial", "count": 0},
            {"type": "topic", "topic": "/robot/scan", "coverage": "partial", "count": 1}])
        self.assertEqual(observer.options.service_clocks, {"/robot/add": "unix"})
        observer.node.get_topic_names_and_types = lambda: [("/scan", []), ("/robot/scan", [])]
        graph, writers = observer.visible_graph()
        self.assertIsNone(graph)
        self.assertEqual(writers, {"/robot/scan": ["std_msgs/msg/Int64"] * 2})

    def test_remapped_aliases_cannot_create_duplicate_readers(self):
        node = Obj(resolve_topic_name=lambda n: n.replace("/alias", "/original"),
                   resolve_service_name=lambda n: n)
        for flag in ("--topic", "--service"):
            with self.subTest(flag=flag), self.assertRaisesRegex(ValueError, "same reader"):
                resolve_selections(node, parse_options([flag, "/alias", flag, "/original"]))

    def test_failed_reader_does_not_export_a_named_topic_series(self):
        observer = object.__new__(Observer)
        observer.options = parse_options(["--topic", "/restricted=std_msgs/msg/String"])
        observer.streams = {"/restricted": TopicStream("/restricted")}
        observer.state, observer.active = {}, {}
        observer.denied = set()
        observer.security_enforced = True
        captures = []
        observer.sender = Obj(emit=captures.append)
        with patch.object(observer, "visible_graph", return_value=({"type": "graph"}, {})), \
                patch.object(observer, "bind", side_effect=RuntimeError("access denied")), \
                patch("builtins.print") as printer:
            observer.refresh()
        self.assertFalse(any(item.get("topic") == "/restricted" for item in captures))
        self.assertIn({"type": "health", "reason": "topic_unavailable", "count": 1}, captures)
        self.assertNotIn("/restricted", str(printer.call_args_list))

    def test_unbound_name_only_selections_are_anonymous_until_secured_readers_exist(self):
        observer = object.__new__(Observer)
        observer.security_enforced = True
        observer.options = parse_options(["--topic", "/selected_topic", "--service", "/selected_service"])
        observer.streams = {"/selected_topic": TopicStream("/selected_topic")}
        observer.node = Obj(get_service_names_and_types=lambda: [])
        observer.state, observer.active, observer.denied = {}, {}, set()
        captures = []
        observer.sender = Obj(emit=captures.append)
        with patch.object(observer, "visible_graph", return_value=({"type": "graph"}, {})), \
                patch.object(observer, "bind", return_value=None), patch("builtins.print") as printer:
            observer.refresh()
        for name in ("/selected_topic", "/selected_service"):
            self.assertNotIn(name, str(printer.call_args_list))
            self.assertNotIn(name, str(captures))
        self.assertEqual({e["reason"] for e in captures if e["type"] == "health"},
                         {"graph_available", "service_graph_available", "topic_type_unavailable", "service_type_unavailable"})


if __name__ == "__main__":
    unittest.main()
