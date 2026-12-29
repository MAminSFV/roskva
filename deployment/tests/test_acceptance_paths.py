# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Check the same file boundaries as the Linux acceptance jobs, without invoking Docker."""
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[2]
USERLAND = ROOT / "qualification/userland/lyrical-amd64"


class AcceptancePaths(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name).resolve()

    def test_native_acceptance_builds_both_sides_in_release_mode(self):
        for name in ("qualification/docker/build.sh", "native/ci-linux.sh"):
            with self.subTest(script=name):
                builds = [shlex.split(line) for line in (ROOT / name).read_text().splitlines()
                          if line.lstrip().startswith("colcon build ")]
                self.assertEqual(len(builds), 2)
                for build in builds:
                    flags = build[build.index("--cmake-args") + 1:]
                    self.assertEqual([f for f in flags if f.startswith("-DCMAKE_BUILD_TYPE=")],
                                     ["-DCMAKE_BUILD_TYPE=Release"])

    def test_standalone_workflow_commands_load_from_the_signal_zip(self):
        subprocess.run([sys.executable, "-B", ROOT / "verification/package.py", "--signal-tests",
                        "--output", self.work], cwd=self.work, check=True, stdout=subprocess.DEVNULL)
        with ZipFile(self.work / "roskva-clock-scope-tests.zip") as kit:
            kit.extractall(self.work)
        workflow = (ROOT / ".github/workflows/verify.yml").read_text()
        scripts = re.findall(r"python (\S+/(?:clock/qualify|security/scopes)\.py) ", workflow)
        self.assertEqual(len(scripts), 2)
        for script in scripts:
            with self.subTest(script=script):
                self.assertTrue((self.work / script).is_file())
                subprocess.run([sys.executable, "-E", "-B", script, "--help"], cwd=self.work,
                               check=True, stdout=subprocess.DEVNULL)

    def docker_arguments(self, script, *args, cwd=ROOT):
        # Stop on the first Docker call, before the job could pull images or start a service.
        fake = self.work / "docker"
        fake.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\nexit 73\n')
        fake.chmod(0o755)
        env = {"PATH": str(self.work) + os.pathsep + os.defpath, "IMAGE": "fixture",
               "RUNNER_TEMP": str(self.work)}
        result = subprocess.run(["bash", USERLAND / script, *args], cwd=cwd, env=env, text=True,
                                capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 73, result.stderr)
        return result.stdout.splitlines()

    def test_userland_bind_mount_contains_its_entry_point_and_fixtures(self):
        args = self.docker_arguments("run.sh", "clock")
        mount, = [Path(a.removesuffix(":/tests:ro")).resolve() for a in args if a.endswith(":/tests:ro")]
        entry, = [a.removeprefix("/tests/") for a in args if a.startswith("/tests/")]
        for name in (entry, "ros_userland.py", "ros_userland_auto_profile.py", "ros_userland_sigterm.py",
                     "ros_userland_shutdown_location.py", "clock/qualify.py", "security/scopes.py"):
            with self.subTest(name=name):
                self.assertTrue((mount / name).resolve(strict=True).is_relative_to(mount))

    def test_dropin_bounds_descriptors_before_executing_the_sealed_archive(self):
        inputs = self.work / "inputs"
        inputs.mkdir()
        (inputs / "roskva-linux-aarch64.zip").touch()
        args = self.docker_arguments(ROOT / "qualification/docker/run.sh", "cold", inputs, self.work,
                                     cwd=self.work)
        self.assertEqual(args[-2:], ["--", "cold"])
        # docker_arguments prints one line per argument including embedded newlines.
        script = "\n".join(args[args.index("-ec") + 1:-2])
        self.assertIn('exec bash /opt/product/verification/docker/operator.sh "$1"', script)
        guard = script.split("unzip -q")[0]
        # Simulate daemons whose hard limit exceeds what the test host can set.
        simulate = """
        soft=$1
        hard=$2
        ulimit() {
            case $1 in
                -Sn) if (( $# == 1 )); then echo "$soft"; else soft=$2; fi ;;
                -Hn) if (( $# == 1 )); then echo "$hard"; else
                    [[ $soft != unlimited ]] && (( soft <= $2 )) || return 1
                    hard=$2
                fi ;;
                *) return 1 ;;
            esac
        }
        """
        for soft, hard, expected in [(1073741816, 1073741816, "1048576 1048576"),
                                     (1024, 1073741816, "1024 1048576"),
                                     ("unlimited", "unlimited", "1048576 1048576")]:
            with self.subTest(soft=soft, hard=hard):
                result = subprocess.check_output(["bash", "-euc", simulate + guard + '\necho "$soft $hard"',
                                                  "--", str(soft), str(hard)], text=True)
                self.assertEqual(result.strip(), expected)

    def test_inherited_lower_descriptor_limits_are_preserved(self):
        # Exercise real shell limits in a child only. Raising the hard limit
        # after lowering it would also fail on an unprivileged runner.
        command = """
        ulimit -Sn 128
        ulimit -Hn 256
        source "$1"
        ulimit -Sn
        ulimit -Hn
        """
        output = subprocess.check_output(["bash", "-euc", command, "--",
                                          ROOT / "deployment/ros_container_limits.sh"], text=True)
        self.assertEqual(output.splitlines(), ["128", "256"])

    def test_lgtm_trial_stages_standalone_tools_and_pins(self):
        checkout = self.work / "checkout"
        for name in ("qualification/lgtm", "deployment", "results/rollback/product", "verification"):
            (checkout / name).mkdir(parents=True)
        (checkout / "verification/lgtm").symlink_to("../qualification/lgtm")
        shutil.copytree(ROOT / "qualification/lgtm", checkout / "qualification/lgtm",
                        symlinks=True, dirs_exist_ok=True)
        shutil.copy(ROOT / "deployment/pins.json", checkout / "deployment")
        (self.work / "archives").mkdir()
        (self.work / "archives/roskva-linux-x86_64.zip").touch()
        args = self.docker_arguments("lgtm.sh", cwd=checkout)
        self.assertEqual(args[-1], "pull")
        pins = self.work / "direct-lgtm" / args[-2]
        self.assertEqual(pins.read_bytes(), (ROOT / "deployment/pins.json").read_bytes())
        for name in ("run_direct.sh", "robostack_python.sh", "direct_callback.py", "scoped_gate.py",
                     "client_rtt.py", "pins.json"):
            path = pins.with_name(name)
            self.assertTrue(path.resolve(strict=True).is_relative_to(pins.parent))
        self.assertTrue(os.access(pins.with_name("robostack_python.sh"), os.X_OK))

    def test_secure_callback_tools_imports_stay_inside_mount(self):
        for name in ("callbacks.sh", "installed.sh"):
            with self.subTest(name=name):
                shell = (ROOT / "qualification/middleware/robostack-security" / name).read_text()
                directory, = re.findall(r'"\$tools/([^"]+):/tools:ro"', shell)
                mount = ROOT / directory
                for module in ("ros_userland.py", "check_ros_userland.py"):
                    self.assertTrue((mount / module).resolve(strict=True).is_relative_to(mount))
