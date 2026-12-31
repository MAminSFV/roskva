# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
import contextlib
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from roskva_cli import diagnostics, launch, supervision
from roskva_cli.environment import LOCAL_COLLECTOR
from roskva_cli.main import main

SESSION = "ab" * 16


def status_result(scope="local", session=SESSION, **origins):
    local = {name: LOCAL_COLLECTOR for name in ("logs", "metrics", "traces")}
    return Mock(returncode=0, stdout=json.dumps({
        "session_id": session, "resource": {"ros2.scope": scope}, "export_origins": {**local, **origins}}))


class OperatorTests(unittest.TestCase):
    def test_observer_and_tracer_have_independent_help(self):
        for command, option in (("observe", "--topic"), ("run", "--timer-deadline-ms"),
                                ("nav2", "--domain"), ("doctor", "--nav2"),
                                ("preview", "--seconds"), ("observe", "--no-logs")):
            result = subprocess.run([sys.executable, ROOT / "roskva", command, "--help"],
                                    cwd=ROOT.parent, capture_output=True, check=True, text=True)
            self.assertIn(option, result.stdout)

    def test_preview_does_not_start_agent_or_forward_credentials(self):
        with patch.dict(os.environ, {"OTEL_EXPORTER_OTLP_HEADERS": "private", "ROS_DOMAIN_ID": "24",
                                     "ROSKVA_TOKEN": "private"}, clear=True), \
                patch("subprocess.call", return_value=0) as call:
            self.assertEqual(main(["preview", "--seconds", "1"]), 0)
        call.assert_called_once()
        self.assertIn("observer.preview", call.call_args.args[0])
        self.assertEqual(call.call_args.kwargs["env"], {"ROS_DOMAIN_ID": "24"})

    def test_export_check_sends_only_synthetic_events_and_keeps_secrets_out_of_output(self):
        env = {"ROSKVA_SCOPE": "private", "ROSKVA_ROBOT": "private",
               "ROSKVA_INSTANCE": "private", "ROSKVA_SAMPLE_RATE": "0",
               "OTEL_EXPORTER_OTLP_HEADERS": "private", "OTEL_EXPORTER_OTLP_ENDPOINT": "https://private"}
        with patch.dict(os.environ, env, clear=True), patch("subprocess.run") as run, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            run.return_value.returncode = 0
            self.assertEqual(main(["test-export"]), 0)
            self.assertNotIn("private", out.getvalue())
        self.assertEqual(run.call_args.args[0][-1], "replay")
        options = run.call_args.kwargs
        self.assertNotIn("private", options["input"])
        self.assertEqual([json.loads(row)["type"] for row in options["input"].splitlines()],
                         ["graph", "log", "callback"])
        self.assertEqual(options["env"]["ROSKVA_SCOPE"], "roskva-check")
        self.assertNotIn("ROSKVA_ROBOT", options["env"])
        self.assertNotIn("ROSKVA_INSTANCE", options["env"])
        self.assertEqual(options["env"]["OTEL_EXPORTER_OTLP_HEADERS"], "private")
        self.assertNotIn("ROSKVA_SAMPLE_RATE", options["env"])

    def test_local_observation_does_not_use_company_endpoint_or_headers(self):
        settings = {"OTEL_EXPORTER_OTLP_HEADERS": "private", "OTEL_EXPORTER_OTLP_ENDPOINT": "https://private",
                    "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT": "https://private/metrics",
                    "ROSKVA_SCOPE": "pilot", "HTTPS_PROXY": "https://private",
                    "ROSKVA_SESSION_ID": "inherited-value"}
        agent, observer = Mock(), Mock()
        agent.poll.return_value = None
        observer.poll.return_value = observer.returncode = 0
        with patch.dict(os.environ, settings, clear=True), \
                patch("subprocess.Popen", side_effect=[agent, observer]) as popen, \
                patch("secrets.token_hex", return_value=SESSION), \
                patch("subprocess.run", return_value=status_result(scope="pilot")) as status, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(["observe", "--local", "--no-logs"]), 0)
        first, second = popen.call_args_list
        env = first.kwargs["env"]
        self.assertEqual(env["OTEL_EXPORTER_OTLP_ENDPOINT"], "http://127.0.0.1:4318")
        self.assertNotIn("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT", env)
        self.assertNotIn("OTEL_EXPORTER_OTLP_HEADERS", env)
        self.assertEqual(env["ROSKVA_SESSION_ID"], SESSION)
        self.assertNotIn("ROSKVA_SESSION_ID", second.kwargs["env"])
        self.assertNotIn("ROSKVA_SESSION_ID", status.call_args.kwargs["env"])
        self.assertIn("127.0.0.1", env["NO_PROXY"])
        self.assertEqual(second.args[0][-1], "--no-logs")
        self.assertIn("var-scope=pilot", out.getvalue())

    def test_dashboard_reports_success_only_after_grafana_verification(self):
        with patch("shutil.which", return_value="/usr/bin/docker"), \
                patch("subprocess.run") as run, contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            run.side_effect = [Mock(returncode=i) for i in (0, 0, 1)]
            self.assertEqual(main(["dashboard", "up"]), 1)
            self.assertNotIn("var-scope", out.getvalue())
            self.assertIn("dashboard check", err.getvalue())
            command = run.call_args_list[1].args[0]
            self.assertEqual(command[:4], ["docker", "compose", "-p", "roskva-pilot"])
            self.assertIn(ROOT / "deployment/pins.json", command)
            self.assertEqual(command[-2:], ["up", "-d"])
            self.assertIn("--agent", run.call_args.args[0])
            run.reset_mock()
            run.side_effect = [Mock(returncode=0)]
            self.assertEqual(main(["dashboard", "check"]), 0)
            run.assert_called_once()
            self.assertIn("var-scope=lgtm-smoke", out.getvalue())

    def test_gateway_settings_only_reach_agent_and_both_children_stop(self):
        agent, observer = Mock(), Mock()
        agent.poll.return_value = None
        observer.poll.side_effect = [1, None]
        observer.returncode = 1
        with patch.dict(os.environ, {"OTEL_EXPORTER_OTLP_HEADERS": "private"}, clear=True), \
                patch("subprocess.Popen", side_effect=[agent, observer]) as popen, \
                patch("secrets.token_hex", return_value=SESSION), \
                patch("subprocess.run", return_value=status_result()), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["observe", "--topic", "/plan"]), 1)
        first, second = popen.call_args_list
        self.assertEqual(first.kwargs["env"]["ROSKVA_TOKEN"], second.kwargs["env"]["ROSKVA_TOKEN"])
        self.assertNotIn("OTEL_EXPORTER_OTLP_HEADERS", second.kwargs["env"])
        self.assertEqual(first.kwargs["env"]["OTEL_EXPORTER_OTLP_HEADERS"], "private")
        self.assertEqual(second.args[0][-2:], ["--topic", "/plan"])
        agent.terminate.assert_called_once()
        observer.terminate.assert_called_once()

    def test_failed_agent_cannot_attach_observer_to_another_session(self):
        with patch("subprocess.Popen", return_value=Mock(poll=lambda: 1)) as popen:
            with self.assertRaisesRegex(RuntimeError, "agent failed"):
                main(["observe"])
        popen.assert_called_once()

    def test_authenticated_status_must_belong_to_our_server_scope_and_local_routes(self):
        for status in (status_result(session="0" * 32), status_result(scope="remote"),
                       status_result(logs="https://remote"), status_result(traces="https://remote"),
                       status_result(metrics="https://remote"), Mock(returncode=0, stdout=b"{}"),
                       Mock(returncode=0, stdout=b"not json")):
            agent = Mock(poll=Mock(return_value=None))
            with self.subTest(status=status.stdout), patch.dict(os.environ, {}, clear=True), \
                    patch("subprocess.Popen", return_value=agent) as popen, \
                    patch("secrets.token_hex", return_value=SESSION), \
                    patch("subprocess.run", return_value=status), self.assertRaisesRegex(RuntimeError, "agent"):
                main(["observe", "--local"])
            popen.assert_called_once()
            agent.terminate.assert_called_once()

    def test_profile_observer_requires_compatible_authenticated_agent(self):
        for version in [None, "1", True, 2]:
            status = status_result()
            report = json.loads(status.stdout)
            if version is not None:
                report["profile_protocol"] = version
            status.stdout = json.dumps(report)
            agent = Mock(poll=Mock(return_value=None))
            with self.subTest(version=version), patch.dict(os.environ, {}, clear=True), \
                    patch("subprocess.Popen", return_value=agent) as popen, \
                    patch("secrets.token_hex", return_value=SESSION), \
                    patch("subprocess.run", return_value=status), self.assertRaisesRegex(RuntimeError, "incompatible"):
                launch.supervise([], profile=b"version: 1")
            popen.assert_called_once()
            agent.terminate.assert_called_once()

    def test_managed_scope_must_fit_in_local_status(self):
        with patch.dict(os.environ, {"ROSKVA_SCOPE": "µ" * 129}), \
                patch("subprocess.Popen") as popen, self.assertRaisesRegex(RuntimeError, "256"):
            main(["observe"])
        popen.assert_not_called()

    def test_failed_restart_is_cleaned_up_and_retried_after_backoff(self):
        first, failed, recovered = Mock(), Mock(), Mock()
        first.poll.return_value = 1
        failed.poll.return_value = recovered.poll.return_value = None
        attempts = iter((first, failed, recovered))

        def spawn(resources):
            child = next(attempts)
            resources.callback(supervision.stop, child)
            if child is failed:
                raise RuntimeError("wrong session")
            return child

        with contextlib.ExitStack() as stack, patch("time.monotonic", return_value=0) as now, \
                contextlib.redirect_stderr(io.StringIO()) as diagnostics:
            agent = supervision.TelemetryChild(stack, "agent", spawn)
            self.assertFalse(agent.maintain())
            now.return_value = 0.5
            self.assertFalse(agent.maintain())
            failed.terminate.assert_called_once()
            self.assertIn("wrong session", diagnostics.getvalue())
            now.return_value = 1.4
            self.assertFalse(agent.maintain())
            now.return_value = 1.5
            self.assertTrue(agent.maintain())
            self.assertIs(agent.child, recovered)
        recovered.terminate.assert_called_once()
        failed.terminate.assert_called_once()

    def test_invalid_deadlines_rejected_before_workload(self):
        for value in ("0", "-1", "NaN", "0.0000001", "9999999999999"):
            result = subprocess.run([sys.executable, ROOT / "roskva", "run", "--timer-deadline-ms",
                                     value, "--strict", "unused.py"], capture_output=True)
            self.assertEqual(result.returncode, 2)

    def test_closest_profile_reports_fields_and_never_relaxes_matching(self):
        paths = list((ROOT / "launch/profiles").glob("*.json"))
        actual = json.loads(paths[0].read_text())
        self.assertEqual(diagnostics.fingerprint(actual, paths), (paths[0].name, []))
        actual["extension_sha256"] = "changed"
        self.assertEqual(diagnostics.fingerprint(actual, paths), (paths[0].name, ["extension_sha256"]))

    def test_managed_launch_forwards_options_without_reparsing_ros_arguments(self):
        import shlex
        arguments = ["my_robot", "bringup.launch.py", "name:=two words", "--ros-args"]
        with patch.object(launch, "doctor", return_value=0) as doctor, \
                patch.object(launch, "supervise", return_value=7) as supervise:
            result = main(["run", "--strict", "--no-logs", "--topic", "/plan", "--timer-deadline-ms",
                           "10", "--", "ros2", "launch", *arguments])
            self.assertEqual(result, 7)
            doctor.assert_called_once_with(launch=True, strict=True, companion=None,
                                           check_agent=True, timer_deadline_ms="10")
            call = supervise.call_args
            self.assertEqual(call.args, (["--topic", "/plan", "--no-logs"],))
            command = call.kwargs["launch_command"]
            self.assertEqual(command[:3], ["ros2", "launch", "--launch-prefix"])
            self.assertEqual(command[4:], arguments)
            self.assertEqual(shlex.split(command[3]), [
                sys.executable, str(ROOT / "launch/launch_prefix.py"),
                "--timer-deadline-ms", "10", "--strict", "--"])

    def test_companion_preflight_receives_strict_and_deadline(self):
        with patch.dict(os.environ, {"ROS_DISTRO": "lyrical"}, clear=True), \
                patch("subprocess.check_output", return_value="rmw_test"), \
                patch("subprocess.run", side_effect=[Mock(stdout='{"rclpy":"test"}'),
                                                      Mock(returncode=0)]) as run, \
                patch.object(diagnostics, "fingerprint", return_value=("test", [])), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(diagnostics.doctor(strict=True, companion=Path("private"),
                                                timer_deadline_ms="5"), 0)
        self.assertEqual(run.call_args.args[0][-5:],
                         ["--check-companion", Path("private"), "--strict", "--timer-deadline-ms", "5"])

    def test_rejected_launch_never_starts_the_application(self):
        with patch.object(launch, "doctor", return_value=1), patch.object(launch, "supervise") as supervise:
            self.assertEqual(main(["run", "--strict", "--", "ros2", "launch", "demo"]), 78)
            with contextlib.redirect_stderr(io.StringIO()):
                for flags in (["--launch-prefix=other"], ["launch-prefix:=other"]):
                    with self.assertRaises(SystemExit):
                        main(["run", "--", "ros2", "launch", *flags])
            supervise.assert_not_called()

    def test_launch_prefix_keeps_foreign_runtimes_and_interpreter_options(self):
        import tempfile
        prefix = runpy.run_path(str(ROOT / "launch/launch_prefix.py"))
        target = prefix["python_target"]
        with tempfile.TemporaryDirectory() as directory:
            child = Path(directory, "my app")
            child.write_text("#!/usr/bin/python3\n")
            child.chmod(0o755)
            args = [str(child), "--ros-args", "-r", "x:=y"]
            self.assertEqual(target(args), ("/usr/bin/python3", [], args))
            for header in (b"#!/bin/bash\n", b"#!/usr/bin/python3 -I\n", b"\x7fELF"):
                child.write_bytes(header)
                self.assertIsNone(target(args))
            child.chmod(0o644)
            child.write_text("#!/usr/bin/python3\n")
            self.assertIsNone(target(args))
            python = Path(directory, "python3")
            python.symlink_to(sys.executable)
            self.assertEqual(target([str(python), *args]), (str(python), [], args))
            self.assertEqual(target([str(python), "-m", "app", "one two"]),
                             (str(python), ["--module"], ["app", "one two"]))
            self.assertIsNone(target([str(python), "-I", *args]))
