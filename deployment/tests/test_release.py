# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tarfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import inventory
import release
import runtime


class PackagingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.agent = self.directory / "fixture"
        self.agent.write_bytes(b"test executable")
        self.library = self.directory / inventory.profile_library()
        self.library.write_bytes(b"test profile library")
        self.folder = self.directory / "payload"
        self.manifest = runtime.stage(self.folder, self.agent, {"version": runtime.version()})

    def test_operator_files_and_modes(self):
        output = self.directory / "one.zip"
        runtime.archive(self.folder, output, self.manifest, 1700000000)
        with ZipFile(output) as archive:
            files = archive.namelist()
            for name in ("LICENSE", "NOTICE", "THIRD_PARTY_NOTICES.txt"):
                self.assertEqual(archive.read(name), (runtime.ROOT / name).read_bytes())
            self.assertIn("GETTING_STARTED.md", files)
            self.assertIn("GETTING_STARTED.html", files)
            self.assertIn("observer/preview.py", files)
            self.assertIn("adapters/observer/profile.py", files)
            self.assertEqual(archive.read(self.library.name), self.library.read_bytes())
            self.assertIn("dashboard/check.py", files)
            for name in inventory.DASHBOARD:
                self.assertEqual(archive.read("dashboard/" + name),
                                 (runtime.ROOT / "deployment" / name).read_bytes())
            self.assertFalse(any(name.startswith("examples/grafana/") for name in files))
            self.assertIn(b"Node presence", archive.read("GETTING_STARTED.html"))
            pins = json.loads(archive.read("dashboard/pins.json"))["services"]
            self.assertEqual(set(pins), {"collector", "grafana", "loki", "mimir", "tempo"})
            self.assertTrue(all("@sha256:" in row["image"] for row in pins.values()))
            self.assertIn("shared_io/export_probe.py", files)
            self.assertIn("launch/launch_prefix.py", files)
            self.assertIn("native/launch_profile.py", files)
            self.assertIn("examples/nav2/planner.yaml", files)
            self.assertTrue(any(name.startswith("launch/profiles/") for name in files))
            self.assertFalse(any(name.startswith(("verification/", "qualification/", ".github/", "src/", "deployment/"))
                                 or "/tests/" in name for name in files))
            executable = {f.filename for f in archive.infolist() if f.external_attr >> 16 & 0o111}
            self.assertEqual(executable, {"roskva", "roskva-agent"})
            self.assertEqual(json.loads(archive.read("manifest.json")), self.manifest)

    @unittest.skipUnless(shutil.which("just"), "requires just")
    def test_native_reproducible_linker_flag_stays_on_macos(self):
        for tool, output in (("uname", "$HOST_OS"), ("cargo", "$*")):
            script = self.directory / tool
            script.write_text(f'#!/bin/sh\necho "{output}"\n')
            script.chmod(0o755)
        for host, target, expected in (("Darwin", "", True), ("Linux", "", False),
                                       ("Darwin", "aarch64-unknown-linux-gnu", False)):
            with self.subTest(host=host, target=target):
                env = {**os.environ, "HOST_OS": host, "CARGO_BUILD_TARGET": target,
                       "PATH": str(self.directory) + os.pathsep + os.environ["PATH"]}
                command = subprocess.check_output(["just", "build"], cwd=runtime.ROOT, stderr=subprocess.PIPE,
                                                  env=env, text=True).split()
                self.assertIn("--locked", command)
                self.assertIn("--release", command)
                self.assertEqual("link-arg=-Wl,-reproducible,-oso_prefix,." in command, expected)
                self.assertEqual(command[0], "rustc" if expected else "build")
                if expected:
                    self.assertIn("--lib", command)
                    self.assertIn("--bin", command)
                    self.assertEqual(command.count("link-arg=-Wl,-reproducible,-oso_prefix,."), 2)

    def test_nav2_build_context_contains_the_runtime_sources(self):
        # Consume the real tar stream without running a container or reaching a registry.
        docker = self.directory / "docker"
        docker.write_text('#!/bin/sh\nif [ "$1" = build ]; then cat > "$CONTEXT"; fi\n')
        docker.chmod(0o755)
        archive = self.directory / "context.tar"
        env = {"PATH": str(self.directory) + os.pathsep + os.defpath, "CONTEXT": str(archive)}
        subprocess.run(["bash", runtime.ROOT / "examples/nav2/demo.sh"], env=env, check=True,
                       cwd=self.directory, timeout=15)
        with tarfile.open(archive) as context:
            members = set(context.getnames())
            for source in inventory.RUNTIME_PATHS.values():
                self.assertIn(source, members)
            self.assertIn("deployment/inventory.py", members)
            self.assertIn("deployment/ros_container_limits.sh", members)
            self.assertIn("examples/nav2/Dockerfile", members)
            self.assertFalse(any(n.startswith(("verification/", "qualification/", "results/")) for n in members))

    def test_docker_staging_can_package_from_the_staged_tree(self):
        source = self.directory / "source"
        target = self.directory / "cargo"
        (target / "release").mkdir(parents=True)
        (target / "release" / runtime.AGENT).write_bytes(b"fixture")
        (target / "release" / "libroskva_profile.so").write_bytes(b"linux profile")
        packager = "verification/package.py"
        subprocess.run([sys.executable, runtime.ROOT / packager, "--stage-source", "--output", source], check=True)
        self.assertFalse((source / "verification/evidence").exists())
        self.assertFalse((source / "docs/history").exists())
        self.assertFalse((source / "verification/status.md").exists())
        self.assertTrue((source / "docs/readiness.md").is_file())
        self.assertTrue(os.access(source / "roskva", os.X_OK))
        candidate = "launch/profiles/ci-candidate.json"
        (source / candidate).write_bytes((source / inventory.PROFILES[0]).read_bytes())
        with self.assertRaisesRegex(ValueError, "profiles"):
            inventory.runtime_sources(source)
        unwanted = ("deployment/.env", "observer/local.pem", "native/keystore/key.py", "launch/host.json",
                    "qualification/outage/package_candidate.py", "native/tests/dispatch_negative_control.py",
                    "docs/history/campaigns.json", "docs/history/report.md", "docs/internal.md",
                    "verification/status.md", "verification/evidence/private.py", "qualification/results/capture.md",
                    "qualification/evidence/private.py", "qualification/dist/payload.py",
                    "qualification/lean/.lake/packages/unrelated/Private.lean")
        for name in unwanted:
            (source / name).parent.mkdir(parents=True, exist_ok=True)
            (source / name).write_text("local")
        subprocess.run([sys.executable, packager, "--native-target", "x86_64-unknown-linux-gnu",
                        "--output", self.directory], cwd=source, check=True,
                       env={**os.environ, "CARGO_TARGET_DIR": str(target)})
        with ZipFile(self.directory / "roskva-linux-x86_64.zip") as archive:
            self.assertEqual(archive.read("libroskva_profile.so"), b"linux profile")
            self.assertTrue(set(unwanted).isdisjoint(archive.namelist()))
            self.assertIn(candidate, archive.namelist())
            for name in ("README.md", "callbacks.md", "timing.md", "timing/target_campaign.py",
                         "lgtm/pins.json", "clock/qualify.py", "export_smoke.py"):
                self.assertEqual(archive.read("qualification/" + name), archive.read("verification/" + name))
            self.assertTrue(archive.getinfo("roskva").external_attr >> 16 & 0o111)
            for name in ("GETTING_STARTED.md", "roskva", "native/client_service_provider/CMakeLists.txt",
                         "deployment/inventory.py", "deployment/pins.json", "deployment/ros_container_limits.sh",
                         "protocol/v1.ndjson",
                         "rust-toolchain.toml", "justfile", "CONTRIBUTING.md", ".github/workflows/verify.yml",
                         ".github/workflows/ci.yml", "tests/coverage.sh", "tests/coverage-requirements.txt",
                         "tests/lint_sources.py", "tests/smoke.sh"):
                self.assertEqual(archive.read(name), (runtime.ROOT / name).read_bytes())

    def test_qualification_and_signal_archives_ignore_staging_times(self):
        target = self.directory / "cargo"
        (target / "release").mkdir(parents=True)
        binary = target / "release" / runtime.AGENT
        binary.write_bytes(b"fixture")
        binary.with_name("libroskva_profile.so").write_bytes(b"linux profile")
        binary.chmod(0o755)
        env = {**os.environ, "CARGO_TARGET_DIR": str(target), "SOURCE_DATE_EPOCH": "1700000000"}
        builds = []
        for index in (1, 2):
            root = self.directory / f"source-{index}"
            inventory.copy_sources(root, inventory.qualification_sources(runtime.ROOT))
            for path in (binary, root / "roskva", root / inventory.SIGNAL_TESTS["README.md"]):
                os.utime(path, (index * 900000000,) * 2)
                # Fresh checkouts and git archive can use different group write masks.
                executable = path in (binary, root / "roskva")
                path.chmod((0o755 if executable else 0o644) | (0o020 if index == 2 else 0))
            out = self.directory / f"build-{index}"
            for args in (["--signal-tests"], ["--native-target", "x86_64-unknown-linux-gnu"]):
                subprocess.run([sys.executable, "-B", "verification/package.py", "--output", out, *args],
                               cwd=root, check=True, env=env, stdout=subprocess.DEVNULL)
            builds.append({path.name: runtime.digest(path) for path in out.glob("*.zip")})
            self.assertEqual(len(builds[-1]), 2)
            for name in builds[-1]:
                with ZipFile(out / name) as archive:
                    for member in ("LICENSE", "NOTICE"):
                        self.assertEqual(archive.read(member), (runtime.ROOT / member).read_bytes())
                    self.assertEqual({item.date_time for item in archive.infolist()}, {(2023, 11, 14, 22, 13, 20)})
                    for item in archive.infolist():
                        self.assertIn(item.external_attr >> 16 & 0o777, (0o644, 0o755), item.filename)
                    self.assertEqual(archive.getinfo("README.md").external_attr >> 16 & 0o777, 0o644)
                    if runtime.AGENT in archive.namelist():
                        for member in (runtime.AGENT, "roskva", "native/ci-linux.sh"):
                            self.assertEqual(archive.getinfo(member).external_attr >> 16 & 0o777, 0o755)
        self.assertEqual(builds[0], builds[1])

    def test_release_source_alone_stages_identical_runtime(self):
        root = self.directory / "release-src"
        files = {name: runtime.ROOT / name for name in release.INPUTS if name != "src"}
        inventory.copy_sources(root, files)
        subprocess.run([sys.executable, "-B", "-c",
                        "from pathlib import Path; from deployment.runtime import stage; "
                        "import sys; stage(Path('installed'), Path(sys.argv[1]), {})", self.agent],
                       cwd=root, env={}, check=True)
        hashes = json.loads((root / "installed/manifest.json").read_bytes())["sha256"]
        self.assertEqual(hashes, self.manifest["sha256"])
        self.assertEqual(set(hashes), {*inventory.RUNTIME_PATHS, runtime.AGENT, self.library.name, "GETTING_STARTED.html"})
        (root / "launch/profiles/local.json").write_text("{}")
        with self.assertRaisesRegex(ValueError, "profiles"):
            inventory.runtime_sources(root)

    def test_missing_helper_and_symlink_rejected(self):
        root = self.directory / "source"
        inventory.copy_sources(root, inventory.qualification_sources(runtime.ROOT))
        helper = root / "shared_io/export_probe.py"
        helper.unlink()
        for select in (inventory.runtime_sources, inventory.qualification_sources):
            with self.assertRaisesRegex(ValueError, "export_probe.py"):
                select(root)
        helper.symlink_to(self.agent)
        with self.assertRaisesRegex(ValueError, "export_probe.py"):
            inventory.runtime_sources(root)

    def test_signal_kit_stays_independent(self):
        subprocess.run([sys.executable, "-B", runtime.ROOT / "verification/package.py", "--signal-tests",
                        "--output", self.directory], cwd=self.directory, check=True)
        archive = self.directory / "roskva-clock-scope-tests.zip"
        with ZipFile(archive) as kit:
            self.assertEqual(set(kit.namelist()), {
                "verification/clock/qualify.py", "verification/clock/gate.py", "verification/clock/scenario.py",
                "verification/security/scopes.py", "verification/security/robots.py", "README.md", "LICENSE", "NOTICE", "manifest.json",
            })
            inventory.verify_archive(archive, json.loads(kit.read("manifest.json")))

    def test_kit_checksums_cover_packages_and_guide(self):
        import hashlib
        deb = self.directory / "fixture.deb"
        deb.write_bytes(b"test")
        portable = self.directory / "fixture.zip"
        portable.write_bytes(b"portable")
        target = self.directory / "kit.zip"
        runtime.work_kit(target, [deb, portable], 1700000000)
        with ZipFile(target) as kit:
            for name in inventory.LICENSE_FILES:
                self.assertEqual(kit.read(name), (runtime.ROOT / name).read_bytes())
            self.assertEqual(kit.read("fixture.deb"), deb.read_bytes())
            self.assertEqual(kit.read("fixture.zip"), portable.read_bytes())
            self.assertIn("roskva preview", kit.read("GETTING_STARTED.md").decode())
            self.assertEqual(kit.read("GETTING_STARTED.html"), (self.folder / "GETTING_STARTED.html").read_bytes())
            self.assertFalse(any(name.endswith(".py") for name in kit.namelist()))
            hashes = "".join(f"{hashlib.sha256(kit.read(name)).hexdigest()}  {name}\n"
                             for name in sorted(kit.namelist()) if name != "SHA256SUMS")
            self.assertEqual(kit.read("SHA256SUMS").decode(), hashes)

    def test_zip_ignores_source_times_and_permissions(self):
        first, second = self.directory / "1.zip", self.directory / "2.zip"
        runtime.archive(self.folder, first, self.manifest, 1700000000)
        path = self.folder / "roskva"
        os.utime(path, (1, 1))
        path.chmod(0o600)
        runtime.archive(self.folder, second, self.manifest, 1700000000)
        self.assertEqual(first.read_bytes(), second.read_bytes())

    def test_payload_change_or_extra_member_rejected(self):
        output = self.directory / "one.zip"
        runtime.archive(self.folder, output, self.manifest, 1700000000)
        with ZipFile(output, "a") as archive:
            archive.writestr("extra", "unexpected")
        with self.assertRaisesRegex(ValueError, "contents"):
            runtime.verify_archive(output, self.manifest)
        (self.folder / "roskva").write_text("changed")
        with self.assertRaisesRegex(ValueError, "digest"):
            runtime.archive(self.folder, output, self.manifest, 1700000000)

    def test_architecture_mismatch_never_executes_binary(self):
        with patch("subprocess.check_output") as run, self.assertRaisesRegex(ValueError, "native"):
            runtime.validate_binary(self.agent, "linux", "amd64")
        run.assert_not_called()

    def test_profile_library_required_and_covered_by_archive_checks(self):
        self.library.unlink()
        expected = f"expected ordinary file for {self.library.name}"
        with self.assertRaisesRegex(ValueError, expected):
            runtime.stage(self.directory / "incomplete", self.agent, {})
        self.library.symlink_to(self.agent.name)
        with self.assertRaisesRegex(ValueError, expected):
            runtime.stage(self.directory / "linked", self.agent, {})
        (self.folder / self.library.name).write_bytes(b"altered library")
        with self.assertRaisesRegex(ValueError, "digest"):
            runtime.archive(self.folder, self.directory / "tampered.zip", self.manifest, 1700000000)

    def test_mismatched_profile_abi_fails_before_native_packaging(self):
        self.agent.write_bytes(b"\x7fELF\x02\x01" + bytes(12) + b"\x3e\x00")
        library = self.agent.with_name("libroskva_profile.so")
        library.write_bytes(b"linux profile")
        with patch("subprocess.check_output", side_effect=[runtime.version(), "roskva-agent serve"]), \
                patch("subprocess.run", side_effect=subprocess.CalledProcessError(1, "profile ABI")) as loader, \
                self.assertRaises(subprocess.CalledProcessError):
            runtime.validate_binary(self.agent, "linux", "amd64")
        self.assertEqual(loader.call_args.args[0][-1], library.resolve())

    def test_only_complete_matching_native_packages_pass_comparison(self):
        first, second = self.directory / "first", self.directory / "second"
        version = runtime.version()
        kit = f"roskva-work-kit-{version}-linux-arm64.zip"
        for folder in (first, second):
            folder.mkdir()
            (folder / f"roskva-runtime-{version}-linux-arm64.zip").write_bytes(b"same")
            (folder / f"{runtime.PACKAGE}_{runtime.debian_version(version)}_arm64.deb").write_bytes(b"same")
        with self.assertRaisesRegex(ValueError, "incomplete"):
            release.compare(first, second, "arm64")
        for folder in (first, second):
            (folder / kit).write_bytes(b"same")
        release.compare(first, second, "arm64")
        with self.assertRaisesRegex(ValueError, "unexpected"):
            release.compare(first, second, "amd64")
        (second / kit).write_bytes(b"different")
        with self.assertRaisesRegex(ValueError, "differ"):
            release.compare(first, second, "arm64")

    def test_smoke_installs_deb_offline_without_building_a_distribution_image(self):
        products = self.directory / "products"
        products.mkdir()
        runtime.archive(self.folder, products / "roskva-runtime-test.zip", self.manifest, 1700000000)
        deb = products / "agent.deb"
        deb.write_bytes(b"test")
        with patch.object(release, "run") as run:
            release.smoke(self.directory, products, "arm64")
        self.assertEqual(len(run.call_args_list), 2)
        for invocation in run.call_args_list:
            self.assertEqual(invocation.args[:5], ("docker", "run", "--rm", "--network", "none"))
            self.assertIn(release.IMAGES["ros"], invocation.args)
            self.assertIn("qualification/profile_abi.py", invocation.args[-1])
        install = run.call_args_list[-1].args
        self.assertIn(f"{deb}:/tmp/agent.deb:ro", install)
        # The first CLI execution can generate bytecode inside the installed tree.
        self.assertLess(install[-1].index("diff -r"), install[-1].index("roskva --version"))
        self.assertIn(runtime.debian_version(runtime.version()), install[-1])
        for check in ("dpkg -i /tmp/agent.deb", "diff -r /runtime /usr/lib/roskva",
                      "doctor --strict --launch", "export_smoke.py", "dpkg -r ros-lyrical-roskva-agent"):
            self.assertIn(check, install[-1])

    def test_dirty_tree_and_wrong_tags_block_release(self):
        with patch.object(release, "read", return_value="?? extra"), self.assertRaisesRegex(SystemExit, "clean"):
            release.preflight()
        with patch.dict(os.environ, {"GITHUB_REF_TYPE": "tag", "GITHUB_REF_NAME": "v99", "GITHUB_SHA": "abc"}), \
                patch.object(release, "read", side_effect=["", "abc"]), self.assertRaisesRegex(SystemExit, "tag"):
            release.preflight()
