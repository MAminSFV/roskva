# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
import importlib.util
import io
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


path = Path(__file__).resolve().parents[1] / "launch_profile.py"
module_spec = importlib.util.spec_from_file_location("launch_profile", path)
launcher = importlib.util.module_from_spec(module_spec)
module_spec.loader.exec_module(launcher)


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.token = secrets.token_hex(8)
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        rmw = patch.dict(os.environ, {"RMW_IMPLEMENTATION": "test_rmw"})
        rmw.start()
        self.addCleanup(rmw.stop)
        root = Path(t.name)
        self.container = root / "component_container"
        self.stock = root / "ordinary" / "rclcpp"
        self.provider = root / "private" / "rclcpp"
        self.stock.parent.mkdir()
        self.provider.parent.mkdir()
        self.stock.write_bytes(b"stock lib")
        self.container.write_bytes(b"stock exe")
        self.provider.write_bytes(b"test provider")
        self.profile = root / "profile.json"
        self.profile.write_text(json.dumps({
            "schema": 1, "runtime": {"host": launcher.host_profile(), "rmw": "test_rmw", "activation": "roskva-env-v1",
            "container": launcher.digest(self.container), "stock": launcher.digest(self.stock),
            "provider": launcher.digest(self.provider)}, "verified": {"executor": ["single-threaded"]}}))
        self.args = ["run", "--profile", str(self.profile), "--container", str(self.container),
                     "--stock-runtime", str(self.stock), "--provider", str(self.provider)]

    def test_mismatch_strict_never_executes(self):
        self.provider.write_bytes(b"changed")
        with patch.object(os, "execve") as execute, patch.object(launcher.subprocess, "call") as call:
            self.assertEqual(launcher.main([*self.args, "--strict"]), 78)
            execute.assert_not_called()
            call.assert_not_called()

    def test_incompatible_activation_rejected_before_loading_either_provider(self):
        profile = json.loads(self.profile.read_text())
        for schema in (1, 2):
            profile["schema"] = schema
            if schema == 2:
                profile["runtime"]["glibc_preload_sha256"] = "0" * 64
            for activation in (None, "unknown-v2"):
                if activation is None:
                    del profile["runtime"]["activation"]
                else:
                    profile["runtime"]["activation"] = activation
                self.profile.write_text(json.dumps(profile))
                with self.subTest(schema=schema, activation=activation), \
                        self.assertRaisesRegex(ValueError, "activation"):
                    launcher.select_launch(self.profile, self.container, self.stock, self.provider, [],
                                           environment={"ROSKVA_TOKEN": self.token})

    def test_once_after_ambiguous_start(self):
        for token in ("", self.token):
            with self.subTest(enabled=bool(token)), patch.dict(os.environ, {"ROSKVA_TOKEN": token}), \
                 patch.object(os, "execve", side_effect=OSError("ambiguous startup")) as execute, \
                 patch.object(launcher.subprocess, "call", side_effect=OSError("ambiguous startup")) as call:
                with self.assertRaisesRegex(OSError, "ambiguous"):
                    launcher.main(self.args)
                self.assertEqual(execute.call_count + call.call_count, 1)

    def test_profile_selection(self):
        with patch.dict(os.environ, {"ROSKVA_TOKEN": self.token}):
            env = launcher.select_environment(self.profile, self.container, self.stock,
                                              self.provider, ["--executor-type", "single-threaded"])
            key = {"Windows": "PATH", "Linux": "LD_LIBRARY_PATH", "Darwin": "DYLD_LIBRARY_PATH"}[
                launcher.platform.system()]
            self.assertEqual(env[key].split(os.pathsep)[0], str(self.provider.parent.resolve()))

    def test_deadline_needs_explicit_evidence_and_falls_back_to_dispatch(self):
        budget = "ROSKVA_TIMER_DEADLINE_NS"
        with patch.dict(os.environ, {"ROSKVA_TOKEN": self.token, budget: "10000000"}), \
                patch.object(sys, "stderr", new_callable=io.StringIO) as diagnostic, \
                patch.object(os, "execve") as execute, patch.object(launcher.subprocess, "call") as call:
            self.assertEqual(launcher.main([*self.args, "--strict"]), 78)
            execute.assert_not_called()
            call.assert_not_called()
            self.assertIn("no verified timer deadline support", diagnostic.getvalue())
            launcher.main(self.args)
            env = execute.call_args.args[2] if os.name == "posix" else call.call_args.kwargs["env"]
            self.assertNotIn(budget, env)
            self.assertEqual(env["ROSKVA_TOKEN"], self.token)
            self.assertIn("Keeping dispatch capture without native deadline checks", diagnostic.getvalue())
            self.assertEqual(os.environ[budget], "10000000")
            data = json.loads(self.profile.read_text())
            data["verified"]["timer_deadline"] = True
            self.profile.write_text(json.dumps(data))
            env = launcher.select_environment(self.profile, self.container, self.stock, self.provider, [])
            self.assertEqual(env[budget], "10000000")

    def test_prefix_check_rejects_old_deadline_profile_before_ros_launch(self):
        root = self.profile.parent
        markers = root / "share/ament_index/resource_index/packages"
        markers.mkdir(parents=True)
        for package in ("rclcpp", "rclcpp_components"):
            (markers / package).touch()
        directory = root / "lib/rclcpp_components"
        directory.mkdir(parents=True)
        (directory / "component_container").write_bytes(self.container.read_bytes())
        (root / "lib/librclcpp.so").write_bytes(self.stock.read_bytes())
        companion = root / "bundle"
        (companion / "lib").mkdir(parents=True)
        (companion / "lib/librclcpp.so").write_bytes(self.provider.read_bytes())
        prefix = path.parents[1] / "launch/launch_prefix.py"
        env = dict(os.environ, ROSKVA_TOKEN=self.token, AMENT_PREFIX_PATH=str(root))
        cmd = [sys.executable, "-B", prefix, "--check-companion", companion, "--timer-deadline-ms", "10"]
        for flag, strict, code in ((None, True, 78), (None, False, 0), ("true", True, 78), (True, True, 0)):
            data = json.loads(self.profile.read_text())
            if flag is not None:
                data["verified"]["timer_deadline"] = flag
            (companion / "profile.json").write_text(json.dumps(data))
            with self.subTest(flag=flag, strict=strict):
                result = subprocess.run(cmd + (["--strict"] if strict else []), env=env,
                                        capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertEqual("no verified timer deadline support" in result.stderr, flag is not True)

    def test_glibc_interpreter_for_supported_linux_architectures(self):
        with patch.object(launcher.platform, "system", return_value="Linux"):
            for machine, path in (("x86_64", "/lib64/ld-linux-x86-64.so.2"),
                                  ("aarch64", "/lib/ld-linux-aarch64.so.1")):
                with self.subTest(machine=machine), patch.object(launcher.platform, "machine", return_value=machine):
                    self.assertEqual(str(launcher.glibc_interpreter()), path)
            with patch.object(launcher.platform, "machine", return_value="armv7l"), self.assertRaises(ValueError):
                launcher.glibc_interpreter()

    def test_preload_is_pinned_and_scoped_to_one_command(self):
        profile = json.loads(self.profile.read_text())
        interpreter = self.stock.parent / "ld.so"
        interpreter.write_bytes(b"loader")
        profile["runtime"]["glibc_preload_sha256"] = launcher.digest(interpreter)
        profile["schema"] = 2
        self.profile.write_text(json.dumps(profile))
        with patch.object(launcher, "glibc_interpreter", return_value=interpreter), \
                patch.dict(os.environ, {"ROSKVA_TOKEN": self.token}):
            command, env = launcher.select_launch(self.profile, self.container, self.stock, self.provider, [])
            self.assertEqual(command, [str(interpreter), "--preload", str(self.provider.resolve()), str(self.container.resolve())])
            self.assertEqual(env, dict(os.environ))
            interpreter.write_bytes(b"different loader")
            with self.assertRaisesRegex(ValueError, "interpreter fingerprint"):
                launcher.select_launch(self.profile, self.container, self.stock, self.provider, [])


if __name__ == "__main__":
    unittest.main()
