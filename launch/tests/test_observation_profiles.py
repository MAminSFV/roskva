# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Check the local preview boundary independently of the Rust selection rules."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace as Obj
import unittest
from unittest.mock import Mock, patch

from adapters.observer import preview
from roskva_cli import profiles
from roskva_cli.main import main


class ProfileCLI(unittest.TestCase):
    def test_profile_validation_uses_only_offline_agent_command(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                "OTEL_EXPORTER_OTLP_HEADERS": "private", "ROSKVA_TOKEN": "secret"}, clear=True):
            path = Path(tmp, "profile.yaml")
            path.write_bytes(b"version: 1")
            with patch("subprocess.run", return_value=Obj(returncode=0, stdout=b'{"warnings":[]}')) as run, \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(["config", "validate", str(path)]), 0)
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0][1:], ["profile", "validate"])
            self.assertEqual(run.call_args.kwargs["input"], b"version: 1")
            self.assertEqual(run.call_args.kwargs["env"], {})
            self.assertIn("Valid", out.getvalue())

    def test_profile_path_resolved_before_preview_changes_directory(self):
        with patch("subprocess.call", return_value=0) as call:
            self.assertEqual(main(["preview", "--config", "my profile.yml"]), 0)
        self.assertIn(str(Path.cwd() / "my profile.yml"), call.call_args.args[0])

    def test_live_profile_errors_fail_before_supervision(self):
        with tempfile.TemporaryDirectory() as tmp, patch("roskva_cli.main.supervise") as start:
            path = Path(tmp, "profile.yaml")
            path.write_text("version: 2")
            with patch("subprocess.run", return_value=Obj(returncode=1, stderr=b"unknown version")), \
                    self.assertRaisesRegex(profiles.ProfileError, "unknown version"):
                main(["observe", "--config", str(path)])
            path.write_text("version: 1")
            with patch("roskva_cli.profiles._engine", return_value={"logs": {"enabled": False}}), \
                    patch("adapters.observer.profile.library_path", return_value=path.with_name("missing")), \
                    self.assertRaisesRegex(profiles.ProfileError, "library unavailable"):
                main(["observe", "--config", str(path)])
            start.assert_not_called()

    def test_live_snapshot_keeps_validated_bytes_and_existing_observer_flags(self):
        with tempfile.TemporaryDirectory() as tmp, patch("roskva_cli.main.supervise") as start, \
                patch("adapters.observer.profile.ProfileSession") as native, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            path = Path(tmp, "profile.yaml")
            data = b"version: 1\nlogs: {enabled: true, min_severity: WARN, loggers: {include: ['**']}}"
            path.write_bytes(data)

            def validate(action, payload):
                self.assertEqual((action, payload), ("validate", data))
                path.write_bytes(b"version: 1")
                return {"logs": {"enabled": True}}

            flags = ["--no-logs", "--service", "/add", "--unix-service", "/add",
                     "--topic-qos", "reliable", "--interval", "0.5"]
            with patch("roskva_cli.profiles._engine", side_effect=validate):
                main(["observe", "--config", str(path), "--local", *flags])
            native.assert_called_once_with(data)
            start.assert_called_once_with(flags, local=True, profile=data)
            self.assertIn("ROS logs · disabled", output.getvalue())

    def test_conflicting_flags_fail_before_startup(self):
        with patch("subprocess.Popen") as child, contextlib.redirect_stderr(io.StringIO()):
            for args in (["preview", "--list", "--config", "a"], ["preview", "--config", "a", "--config", "b"],
                         ["observe", "--local", "--config", "a", "--topic", "/foo"],
                         ["observe", "--config=a", "--config=b"], ["observe", "--topic=/x", "--config=a"],
                         ["run", "--config", "a", "--", "ros2", "launch", "demo"]):
                with self.subTest(args=args), self.assertRaises(SystemExit) as failure:
                    main(args)
                self.assertEqual(failure.exception.code, 2)
            child.assert_not_called()

    def test_unreadable_or_large_profile_fails_locally(self):
        with tempfile.TemporaryDirectory() as tmp, patch("subprocess.Popen") as child:
            path = Path(tmp, "profile.yaml")
            for content in (None, b"x" * 65537, b"\xff"):
                if content is not None:
                    path.write_bytes(content)
                with self.assertRaises(profiles.ProfileError):
                    profiles.prepare_report(path)
            path.unlink()
            os.mkfifo(path)
            with self.assertRaises(profiles.ProfileError):
                profiles.prepare_report(path)
            child.assert_not_called()

    def test_profile_snapshot_survives_file_replacement(self):
        plan = {"warnings": ["type conflict"], "nodes": {"/node": 2, "/pending": 0},
                "limits": {"nodes": 64, "topics": 16},
                "topics": {"/topic": ["a/msg/B", "a/msg/C"], "/waiting": []},
                "logs": {"enabled": True, "min_severity": "WARN",
                         "loggers": {"include": ["nav.**"], "exclude": ["nav.debug"]}}}
        success = Obj(returncode=0, stdout=json.dumps(plan).encode())
        graph = {"nodes": ["/node", "/node"], "topics": {"/topic": ["a/msg/B", "a/msg/C"]}}
        with tempfile.TemporaryDirectory() as tmp, patch("subprocess.run", return_value=success) as run, \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            path = Path(tmp, "profile.yaml")
            path.write_bytes(b"version: 1")
            report = profiles.prepare_report(path)
            path.write_bytes(b"version: 2")
            report(graph)
        self.assertEqual([c.args[0][1:] for c in run.call_args_list],
                         [["profile", "validate"], ["profile", "preview"]])
        self.assertEqual(json.loads(run.call_args.kwargs["input"]), {"yaml": "version: 1", "graph": graph})
        for item in ("/node · 2 visible", "/pending · waiting", "/waiting · waiting for publisher",
                     "2/64 names", "2/16 names", "a/msg/B", "a/msg/C", "WARN and above",
                     "nav.**", "nav.debug", "/rosout", "before filtering", "node ownership",
                     "body", "source location", "timestamp"):
            self.assertIn(item, out.getvalue())
        self.assertIn("type conflict", err.getvalue())

    def test_exact_profile_byte_limit_and_oversize_preview(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch("subprocess.run", return_value=Obj(returncode=0, stdout=b'{"warnings":[]}')) as run:
            path = Path(tmp, "profile.yaml")
            path.write_bytes(b"version: 1".ljust(65536))
            report = profiles.prepare_report(path)
            with self.assertRaisesRegex(profiles.ProfileError, "4 MiB"):
                report({"nodes": ["/" + "a" * 1023] * 4096, "topics": {}})
            run.assert_called_once()

    def test_untrusted_discovery_strings_use_printable_text(self):
        graph = {"nodes": ["/safe", "/\x1b[31m", "/safe"], "topics": {"/sensor": ["msg\r\nbody"]}}
        with contextlib.redirect_stdout(io.StringIO()) as out:
            profiles.list_inventory(graph)
        self.assertIn("/safe · 2 visible", out.getvalue())
        self.assertNotIn("\x1b", out.getvalue())
        self.assertNotIn("msg\r\nbody", out.getvalue())

    def test_agent_errors_and_invalid_responses_fail_closed(self):
        for outcome in (Obj(returncode=1, stderr=b"invalid profile\x1b[2J"),
                        Obj(returncode=0, stdout=b"?"), Obj(returncode=0, stdout=b"{}"),
                        subprocess.TimeoutExpired("agent", 1)):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as tmp, \
                    patch("subprocess.run", side_effect=[outcome]), self.assertRaises(profiles.ProfileError) as error:
                path = Path(tmp, "profile.yaml")
                path.write_text("version: 1")
                profiles.prepare_report(path)
            self.assertNotIn("\x1b", str(error.exception))

    def test_stale_agent_suggests_rebuild(self):
        old = Obj(returncode=1, stderr=b"roskva-agent: roskva-agent serve | replay | status\n")
        with tempfile.TemporaryDirectory() as tmp, patch("subprocess.run", return_value=old):
            path = Path(tmp, "profile.yaml")
            path.write_text("version: 1")
            with self.assertRaisesRegex(profiles.ProfileError, "just build"):
                profiles.prepare_report(path)

    def test_discovery_reports_names_and_publisher_types_without_creating_readers(self):
        own = Obj(node_name="preview", node_namespace="/", topic_type="self/msg/T")
        peer = Obj(node_name="sensor", node_namespace="/robot", topic_type="peer/msg/T")
        node = Obj(get_name=lambda: "preview", get_namespace=lambda: "/",
                   context=Obj(get_domain_id=lambda: 42),
                   get_node_names_and_namespaces=lambda: [("preview", "/"), ("sensor", "/robot"),
                                                          ("sensor", "/robot"), ("root", "/")],
                   get_topic_names_and_types=lambda: [("/topic", []), ("/empty", []), ("/parameter_events", [])],
                   get_publishers_info_by_topic=lambda name: [own, peer, peer] if name == "/topic" else [own],
                   get_subscriptions_info_by_topic=lambda name: [] if name == "/parameter_events" else [peer],
                   destroy_node=Mock())
        factory = Mock(return_value=node)
        modules = {"rclpy": Obj(init=lambda args: contextlib.nullcontext()), "rclpy.node": Obj(Node=factory),
                   "rclpy.utilities": Obj(get_rmw_implementation_identifier=lambda: "test")}
        capture = Mock()
        with patch.dict(sys.modules, modules), patch("time.sleep"), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(preview.main(1, capture), 0)
        self.assertIn("Nodes 3 · Publishers 2 · Subscriptions 2", out.getvalue())
        capture.assert_called_once_with({"nodes": ["/robot/sensor", "/robot/sensor", "/root"],
                                         "topics": {"/topic": ["peer/msg/T"] * 2, "/empty": []}})
        self.assertEqual(factory.call_args.kwargs, {"enable_rosout": False, "start_parameter_services": False})
        node.destroy_node.assert_called_once()
