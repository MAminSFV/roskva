# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Portable positive and negative controls for the live M4 dashboard gate."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from qualification.lgtm import profile_dashboard as gate
from qualification.lgtm.dashboard_promql import DASHBOARD


SCOPE = "lab.1"
INSTANCE = "observer"
IDENTITY = dict(ros2_scope=SCOPE, robot_id=gate.ROBOT, instance=INSTANCE)
TIMES = dict(visible=1000, pending=1002, missing=1004, unknown=1006, recovered=1008, stale=1014)


def planner():
    return dict(IDENTITY, ros2_node=gate.PLANNER)


def timeline():
    states = [2, 2, 3, 3, 4, 4, 0, 0, 2, 2, 2, 2, 2, 2, 5, 5]
    return dict(metric=planner(), values=[[1000 + i, str(v)] for i, v in enumerate(states)])


class DashboardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dashboard = json.loads(DASHBOARD.read_text())

    def setUp(self):
        self.entries = []
        self.queries = gate.Queries(SimpleNamespace(grafana="http://grafana"), self.dashboard,
                                    INSTANCE, self.entries)

    def test_timeline_needs_every_phase_and_the_silent_deadline(self):
        gate.check_timeline([timeline()], SCOPE, INSTANCE, TIMES)
        for index in (0, 2, 4, 6, 8, 13, 14, 15):
            with self.subTest(index=index), self.assertRaises(AssertionError):
                row = timeline()
                row["values"][index][1] = "1"
                gate.check_timeline([row], SCOPE, INSTANCE, TIMES)
        truncated = timeline()
        truncated["values"].pop()
        for rows in ([], [truncated], [timeline(), timeline()]):
            with self.assertRaises(AssertionError):
                gate.check_timeline(rows, SCOPE, INSTANCE, TIMES)

    def test_first_log_decisions_need_a_real_baseline_and_exact_unclassified_subset(self):
        for phase in ("visible", "pending"):
            self.assertFalse(any(frame["type"] == "health" for frame in gate.frames(phase, TIMES, False)))
        rows = [dict(metric=dict(IDENTITY, reason="profile_log_" + key), value=[1008, value])
                for key, value in (("accepted", "3.2"), ("filtered", "2.4"), ("unclassified", "0"))]
        gate.check_decisions(rows, SCOPE, INSTANCE)
        for index, value in enumerate(("0", "0", "1")):
            with self.assertRaises(AssertionError):
                gate.check_decisions(rows[:index] + rows[index+1:], SCOPE, INSTANCE)
            with patch.dict(rows[index], value=[1008, value]), self.assertRaises(AssertionError):
                gate.check_decisions(rows, SCOPE, INSTANCE)

    def test_wrong_observer_or_sibling_namespace_cannot_supply_the_history(self):
        for name, value in (("ros2_scope", "labX1"), ("ros2_node", gate.SIBLING),
                            ("instance", "other"), ("robot_id", "other")):
            with self.subTest(name=name), self.assertRaises(AssertionError):
                row = timeline()
                row["metric"][name] = value
                gate.check_timeline([row], SCOPE, INSTANCE, TIMES)

    @patch.object(gate, "read_json")
    def test_instant_query_uses_provisioned_target_and_exact_incident_time(self, get):
        rows = [dict(metric=planner(), value=[1005, "1000000"])]
        get.return_value = dict(status="success", data=dict(resultType="vector", result=rows))
        self.queries.instant(21, 1005, SCOPE, {gate.PLANNER: 1000000}, "ros2_node", "C",
                             namespace="/robot1", node=gate.PLANNER)
        host, url, params = get.call_args.args
        self.assertEqual(host, "http://grafana")
        self.assertEqual(url, gate.PROXY + "mimir/api/v1/query")
        self.assertEqual(params["time"], 1005)
        self.assertIn("ros2_node_last_seen", params["query"])
        self.assertIn(r"lab\\.1", params["query"])
        self.assertNotIn("${", params["query"])
        self.assertEqual(self.entries[0]["rows"], rows)
        with self.assertRaises(AssertionError):
            self.queries.instant(21, 1005, SCOPE, {gate.PLANNER: 1000}, "ros2_node", "C")

    @patch.object(gate, "read_json")
    def test_unknown_must_hide_last_count_even_when_zero(self, get):
        rows = []
        get.return_value = dict(status="success", data=dict(resultType="vector", result=rows))
        self.queries.instant(21, 1007, SCOPE, {}, "ros2_node", "B")
        rows.append(dict(metric=planner(), value=[1007, "0"]))
        with self.assertRaises(AssertionError):
            self.queries.instant(21, 1007, SCOPE, {}, "ros2_node", "B")

    @patch.object(gate, "read_json")
    def test_failed_log_query_cannot_pass_as_no_matches(self, get):
        for status, kind in (("error", "streams"), ("success", "vector")):
            get.return_value = dict(status=status, data=dict(resultType=kind, result=[]))
            with self.assertRaises(AssertionError):
                self.queries.query(7, dict(scope=SCOPE, logger=gate.LOGGER, severity="FATAL"),
                                   dict(start=1003 * gate.NS, end=1005 * gate.NS))
        self.assertEqual(get.call_args.args[1], gate.PROXY + "loki/loki/api/v1/query_range")

    @patch.object(gate, "read_json")
    def test_no_matches_requires_explicit_zero_in_the_same_log_window(self, get):
        empty = dict(status="success", data=dict(resultType="streams", result=[]))
        for count in ("0", "1", None):
            rows = [dict(metric={}, value=[1005, count])] if count else []
            get.side_effect = [empty, dict(status="success", data=dict(resultType="vector", result=rows))]
            if count == "0":
                self.queries.logs(SCOPE, 1004, [], logger=gate.LOGGER, severity="FATAL")
            else:
                with self.assertRaises(AssertionError):
                    self.queries.logs(SCOPE, 1004, [], logger=gate.LOGGER, severity="FATAL")
        lines, total = get.call_args_list[-2:]
        self.assertEqual(total.args[1], gate.PROXY + "loki/loki/api/v1/query")
        self.assertEqual(total.args[2]["time"], lines.args[2]["end"])
        self.assertEqual(lines.args[2]["end"] - lines.args[2]["start"], 2 * gate.NS)
        self.assertIn("[2s]", total.args[2]["query"])
        for call in (lines, total):
            self.assertIn(r"robot1\\.nav\\.planner", call.args[2]["query"])
            self.assertIn("FATAL", call.args[2]["query"])

    def test_logs_need_the_corresponding_time_scope_logger_severity_and_message(self):
        expected = [(gate.LOGGER, "WARN", "warning")]
        labels = dict(ros2_scope=SCOPE, ros2_logger=gate.LOGGER, severity_text="WARN")
        rows = [dict(stream=labels, values=[[str(1004 * gate.NS), "WARN robot1.nav.planner warning"]])]
        gate.check_logs(rows, SCOPE, 1004, expected)
        for actual, stamp, wanted in (([], 1004, expected), (rows, 1004, []),
                                      (rows, 1005, expected), (rows * 2, 1004, expected),
                                      (rows, 1004, [(gate.LOGGER, "WARN", "other")])):
            with self.assertRaises(AssertionError):
                gate.check_logs(actual, SCOPE, stamp, wanted)
        for key, value in (("ros2_scope", "labX1"), ("ros2_logger", gate.OTHER), ("severity_text", "ERROR")):
            with patch.dict(labels, {key: value}), self.assertRaises(AssertionError):
                gate.check_logs(rows, SCOPE, 1004, expected)

    def test_success_and_failure_evidence_use_the_same_output(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "report.json"
            argv = ["gate", "--agent", __file__, "--out", str(path)]
            for failure in (None, AssertionError("missing presence")):
                with patch("sys.argv", argv), patch.object(gate, "run", side_effect=failure), patch("builtins.print"):
                    if failure:
                        with self.assertRaises(AssertionError):
                            gate.main()
                    else:
                        gate.main()
                evidence = json.loads(path.read_text())
                self.assertEqual(evidence["observations"]["passed"], failure is None)
                self.assertEqual("error" in evidence["observations"], bool(failure))
                self.assertEqual(len(evidence["agent_sha256"]), 64)


if __name__ == "__main__":
    unittest.main()
