# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Portable positive and negative controls for the installed Nav2 rehearsal."""
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from qualification.lgtm import profile_dashboard
from qualification.lgtm.dashboard_promql import DASHBOARD
from qualification.rehearsal import nav2


SCOPE = "nav2-0123abcd"
TRANSCRIPT = f"""ROS lyrical · rmw_fastrtps_cpp · domain 91 · Python 3.14.0 (/usr/bin/python3)
Observation scope {SCOPE}
observed plans 3
start delay samples 16
release-to-finish samples 16
deadline checks 16
late completions 2
late callback 4 (additional) take=21000000 entry=21000001 finish=21000002 span_finish=21000003 ns
late callback 16 (injected) take=30000000 entry=30000001 finish=30000002 span_finish=30000003 ns
Verified 16 timer spans, maximum boundary difference 250000 ns
Nav2 pilot passed · http://grafana:3000/d/ros2-observation?var-scope={SCOPE}
"""


def answer(rows, kind="vector"):
    return dict(status="success", data=dict(resultType=kind, result=rows))


def timer(value, **changes):
    labels = dict(ros2_scope=SCOPE, ros2_kind="timer", ros2_runtime="rclpy",
                  ros2_boundary="ros2.callback.invoke", instance="agent")
    return dict(metric={**labels, **changes}, value=[105, str(value)])


def info(stamp=103, message="Nav2 pilot path verified with 60 poses", **changes):
    labels = dict(ros2_scope=SCOPE, ros2_logger=nav2.LOGGER, severity_text="INFO")
    return dict(stream={**labels, **changes}, values=[[str(stamp * nav2.NS), f"INFO  {nav2.LOGGER}  {message}"]])


class Nav2Tests(unittest.TestCase):
    def panels(self, logs=None, health=None, checks=None, late=None):
        responses = [answer([info()] if logs is None else logs, "streams"),
                     answer(health or []),
                     answer([timer(16)] if checks is None else checks),
                     answer([timer(0.125)] if late is None else late)]
        queries = nav2.Queries(SimpleNamespace(grafana=nav2.GRAFANA), json.loads(DASHBOARD.read_bytes()), None, [])
        with patch.object(profile_dashboard, "read_json", side_effect=responses):
            result = nav2.check_panels(queries, nav2.pilot_output(TRANSCRIPT, 91), 100 * nav2.NS, 105 * nav2.NS)
        return result, queries.evidence

    def test_unmodified_pilot_keeps_original_limits_and_additional_late_completions(self):
        result = nav2.pilot_output(TRANSCRIPT, 91)
        self.assertEqual(result, dict(scope=SCOPE, plans=3, timer_spans=16, deadline_checks=16,
                                      late_completions=2, injected_late=True, max_boundary_error_ns=250_000))
        for old, new in (("plans 3", "plans 2"), ("250000 ns", "250001 ns"),
                         ("take=30000000", "take=20000000"), ("domain 91", "domain 92"),
                         ("late completions 2", "late completions 0"), ("start delay samples 16", "start delay samples 17"),
                         ("deadline checks 16", "deadline checks 15"), ("(injected)", "(additional)"),
                         (f"var-scope={SCOPE}", "var-scope=wrong"), ("pilot passed", "pilot failed")):
            with self.subTest(old=old), self.assertRaises(AssertionError):
                nav2.pilot_output(TRANSCRIPT.replace(old, new), 91)
        with self.assertRaises(AssertionError):
            nav2.pilot_output(TRANSCRIPT * 2, 91)

    def test_dashboard_checks_use_scoped_installed_expressions(self):
        result, evidence = self.panels()
        self.assertEqual(result, dict(info_logs=1, timer_panels=[13, 14], instance="agent"))
        self.assertEqual([entry["panel"] for entry in evidence], [7, 18, 13, 14])
        for entry in evidence:
            self.assertIn(SCOPE, entry["params"]["query"])
        log = evidence[0]["params"]
        self.assertEqual((log["start"], log["end"]), (100 * nav2.NS, 105 * nav2.NS))
        self.assertIn('severity_text=~"INFO"', log["query"])
        self.assertIn('ros2_logger=~"roskva_nav2_client"', log["query"])

    def test_wrong_scope_time_logger_severity_or_message_fails(self):
        for rows in ([], [info(99)], [info(106)], [info(ros2_scope="other")],
                     [info(ros2_logger="another")], [info(severity_text="WARN")],
                     [info(message="Nav2 pilot path verified with 0 poses")]):
            with self.subTest(rows=rows), self.assertRaises(AssertionError):
                self.panels(logs=rows)

    def test_profile_evidence_or_mismatched_timer_panels_fail(self):
        for override in (dict(health=[timer(2)]), dict(checks=[]), dict(late=[timer(0)]),
                         dict(checks=[timer(16), timer(16)]), dict(checks=[timer(17)]),
                         dict(late=[timer(0.125, instance="other")]), dict(checks=[timer(16, ros2_scope="wrong")]),
                         dict(checks=[timer(16, ros2_boundary="ros2.executor.dispatch")])):
            with self.subTest(override=override), self.assertRaises(AssertionError):
                self.panels(**override)

    @patch.dict(os.environ, {"ROSKVA_SCOPE": "shared", "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": "outside",
                             "OTEL_EXPORTER_OTLP_HEADERS": "secret", "ROSKVA_GRAFANA_PUBLIC_URL": "other"})
    @patch("builtins.print")
    @patch.object(nav2.subprocess, "Popen")
    def test_installed_invocation_and_nonzero_exit(self, popen, unused):
        proc = popen.return_value.__enter__.return_value
        proc.communicate.return_value = TRANSCRIPT, None
        proc.returncode = 0
        nav2.run_pilot("/runtime/roskva", 91)
        self.assertEqual(popen.call_args.args[0], ["/runtime/roskva", "nav2", "--domain", "91",
                                                   "--grafana", "http://grafana:3000"])
        env = popen.call_args.kwargs["env"]
        self.assertEqual(env["OTEL_EXPORTER_OTLP_ENDPOINT"], "http://collector:4318")
        self.assertEqual(env["RMW_IMPLEMENTATION"], "rmw_fastrtps_cpp")
        self.assertEqual(env["ROS_AUTOMATIC_DISCOVERY_RANGE"], "LOCALHOST")
        for key in ("ROSKVA_SCOPE", "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT", "OTEL_EXPORTER_OTLP_HEADERS",
                    "ROSKVA_GRAFANA_PUBLIC_URL"):
            self.assertNotIn(key, env)
        proc.returncode = 1
        with self.assertRaises(subprocess.CalledProcessError):
            nav2.run_pilot("/runtime/roskva", 91)

    def test_failed_run_retains_evidence_and_cannot_overwrite_previous_attempt(self):
        with TemporaryDirectory() as work:
            out = Path(work) / "nav2.json"
            argv = ["nav2", "--roskva", __file__, "--out", str(out)]
            with patch("sys.argv", argv), patch.object(nav2, "witness", side_effect=RuntimeError("pilot failed")):
                with self.assertRaises(RuntimeError):
                    nav2.main()
                with self.assertRaises(FileExistsError):
                    nav2.main()
            receipt = json.loads(out.read_text())
            self.assertIs(receipt["passed"], False)
            self.assertIn("pilot failed", receipt["error"])
