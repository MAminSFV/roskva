# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Rehearse real ZIP validation and mock the Linux container boundary."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from deployment import runtime
from qualification.rehearsal import run as rehearsal


REVISION = "a" * 40
IMAGE = "grafana/grafana@sha256:" + "b" * 64


class RehearsalTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.out = self.root / "evidence"
        self.folder = self.root / "stage"
        binary = self.root / runtime.AGENT
        binary.write_bytes(b"agent")
        (self.root / runtime.profile_library("linux")).write_bytes(b"library")
        metadata = dict(runtime.metadata("linux", "amd64"), revision=REVISION)
        self.manifest = runtime.stage(self.folder, binary, metadata)
        version = metadata["version"]
        self.deb = self.root / f"{runtime.PACKAGE}_{runtime.debian_version(version)}_amd64.deb"
        self.deb.write_bytes(b"deb")
        self.archive = self.root / f"roskva-runtime-{version}-linux-amd64.zip"
        self.sums = self.root / "SHA256SUMS"
        self.pack()

    def pack(self, **changes):
        manifest = {**self.manifest, **changes}
        (self.folder / "manifest.json").write_text(json.dumps(manifest))
        runtime.archive(self.folder, self.archive, manifest, 0)
        self.sums.write_text("".join(f"{runtime.digest(path)}  {path.name}\n"
                                     for path in (self.archive, self.deb)))

    def check(self):
        with tempfile.TemporaryDirectory() as work:
            return rehearsal.checked_artifacts(self.root, "amd64", REVISION, Path(work))

    def test_checksums_are_required_and_unambiguous(self):
        original = self.sums.read_text()
        for invalid in ("", original.splitlines()[0], original * 2, "invalid\n" + original):
            with self.subTest(sums=invalid), self.assertRaisesRegex(ValueError, "checksum"):
                self.sums.write_text(invalid)
                self.check()
        self.sums.write_text(original)
        for package in (self.deb, self.archive):
            contents = package.read_bytes()
            with self.subTest(name=package.name), self.assertRaisesRegex(ValueError, "checksum mismatch"):
                package.write_bytes(b"replacement")
                self.check()
            package.write_bytes(contents)

    def test_rejects_symlink_even_when_digest_matches(self):
        other = self.deb.rename(self.root / "another.deb")
        self.deb.symlink_to(other)
        with self.assertRaisesRegex(ValueError, "ordinary package"):
            self.check()

    def test_updated_manifest_cannot_mask_a_different_offline_guide(self):
        guide = self.folder / "GETTING_STARTED.html"
        guide.write_bytes(b"obsolete")
        self.pack(sha256={**self.manifest["sha256"], guide.name: runtime.digest(guide)})
        with self.assertRaisesRegex(ValueError, "offline guide"):
            self.check()

    def test_transferred_artifacts_must_still_match_the_exact_native_run(self):
        self.invoke(lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0))
        receipt = self.out / "run.json"
        original = receipt.read_bytes()
        argv = ["rehearsal", str(self.root), str(self.out), "--revision", REVISION, "--verify-transfer", "amd64"]
        with patch("sys.argv", argv), patch("subprocess.run", side_effect=AssertionError("unexpected Docker run")):
            rehearsal.main()
            self.assertEqual(receipt.read_bytes(), original)
            for key in ("agent_sha256", "library_sha256", "zip_sha256", "fixtures_sha256", "dashboard_sha256"):
                report = json.loads(original)
                report["candidate"][key] = "0" * 64
                receipt.write_text(json.dumps(report))
                with self.subTest(key=key), self.assertRaisesRegex(ValueError, key):
                    rehearsal.main()
            receipt.write_bytes(original)
            self.deb.write_bytes(b"different package")
            self.pack()
            with self.assertRaisesRegex(ValueError, "deb_sha256"):
                rehearsal.main()

    def test_matching_checksums_do_not_excuse_wrong_identity_or_source(self):
        for field, value in (("revision", "local-workspace"), ("arch", "arm64"), ("ros_distro", "jazzy"),
                             ("cargo_lock_sha256", "0" * 64), ("version", "0.0.0")):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "mismatch"):
                self.pack(**{field: value})
                self.check()
        changed = self.folder / "roskva"
        changed.write_bytes(b"different CLI")
        self.pack(sha256=dict(self.manifest["sha256"], roskva=runtime.digest(changed)))
        with self.assertRaisesRegex(ValueError, "disagrees with checkout"):
            self.check()

    @patch("subprocess.check_output")
    def test_rejects_foreign_image_and_unpinned_dashboard(self, inspect):
        inspect.return_value = json.dumps([dict(Architecture="arm64", Os="linux", Id="fixture")])
        with self.assertRaisesRegex(ValueError, "native Linux"):
            rehearsal.image_id("fixture", "amd64")
        inspect.return_value = json.dumps(dict(services=dict(grafana=dict(image="grafana:latest"))))
        with self.assertRaisesRegex(ValueError, "unpinned"):
            rehearsal.compose_config(self.root, "project", False)

    def invoke(self, run):
        def inspect(command):
            if command[1] == "image":
                return json.dumps([dict(Architecture="amd64", Os="linux", Id="fixture")])
            self.assertEqual(command[-3:], ["config", "--format", "json"])
            return json.dumps(dict(services=dict(grafana=dict(image=IMAGE, ports=["3000:3000"]))))

        argv = ["rehearsal", str(self.root), str(self.out), "--revision", REVISION, "--mirror"]
        with (patch("sys.argv", argv), patch("builtins.print"), patch("platform.system", return_value="Linux"),
              patch.object(runtime, "architecture", return_value="amd64"),
              patch("subprocess.check_output", side_effect=inspect), patch("subprocess.run", side_effect=run)):
            rehearsal.main()

    def test_isolated_project_trials_and_immutable_evidence(self):
        trials, projects = [], []

        def docker(command, **kwargs):
            if command[1] == "compose":
                project = command[command.index("-p") + 1]
                projects.append(project)
                config = json.loads(command[command.index("-f") + 1].read_text())
                self.assertEqual(config["networks"], {"default": {"name": project + "_default", "internal": True}})
                self.assertEqual(config["services"]["grafana"], {"image": "mirror.gcr.io/" + IMAGE})
            else:
                trials.append(command[-1])
                network = "none" if command[-1] in ("install", "security") else projects[0] + "_default"
                self.assertEqual(command[command.index("--network") + 1], network)
                mounts = [command[i + 1] for i, arg in enumerate(command) if arg == "-v"]
                self.assertEqual([m for m in mounts if not m.endswith(":ro")],
                                 [f"{self.out.resolve() / command[-1]}:/evidence"])
                self.assertEqual(any(m.endswith(":/inputs/agent.deb:ro") for m in mounts), command[-1] == "install")
            return subprocess.CompletedProcess(command, 0)

        self.invoke(docker)
        self.assertEqual(trials, ["backend", "install", "rmw_fastrtps_cpp", "rmw_cyclonedds_cpp",
                                  "rmw_zenoh_cpp", "security", "nav2"])
        self.assertEqual(projects, [projects[0], projects[0]])
        report = json.loads((self.out / "run.json").read_text())
        self.assertIs(report["completed"], True)
        self.assertEqual(report["candidate"]["agent_sha256"], self.manifest["sha256"][runtime.AGENT])
        self.assertEqual(report["candidate"]["deb_sha256"], runtime.digest(self.deb))
        with self.assertRaises(FileExistsError):
            self.invoke(docker)
        self.assertEqual(json.loads((self.out / "run.json").read_text()), report)

    def test_failed_startup_still_tears_down_its_own_stack(self):
        commands = []

        def docker(command, **kwargs):
            commands.append(command)
            if command[-2:] == ["up", "-d"]:
                raise subprocess.CalledProcessError(1, command)

        with self.assertRaises(subprocess.CalledProcessError):
            self.invoke(docker)
        self.assertEqual(commands[1], [*commands[0][:-2], "down", "-v"])
        self.assertIs(json.loads((self.out / "run.json").read_text())["completed"], False)

    def test_timeout_and_failed_trial_keep_independent_results_and_fail_run(self):
        commands = []

        def docker(command, **kwargs):
            commands.append(command)
            if command[-1] == "install":
                raise subprocess.TimeoutExpired(command, kwargs["timeout"])
            return subprocess.CompletedProcess(command, 7 if command[-1] == "security" else 0)

        with self.assertRaisesRegex(RuntimeError, "install, security"):
            self.invoke(docker)
        install = next(c for c in commands if c[-1] == "install")
        self.assertIn(["docker", "rm", "-f", install[install.index("--name") + 1]], commands)
        self.assertEqual(commands[-1][-2:], ["down", "-v"])
        report = json.loads((self.out / "run.json").read_text())
        self.assertIs(report["completed"], False)
        self.assertEqual(report["steps"]["install"]["exit"], 124)
        self.assertEqual(report["steps"]["security"]["exit"], 7)
        self.assertEqual(report["steps"]["nav2"]["exit"], 0)
